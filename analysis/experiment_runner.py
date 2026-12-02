#!/usr/bin/env python3
"""Module 4 Experiment Runner: Bare-metal Debian 13 (Trixie) orchestration runner.

Provides OS-safety-gated execution helpers for native and KVM/QEMU experiments
defined in `env/lab.toml`, while exposing deterministic offline utilities tested on any host:
  - `seal-run`           : Seal a capture directory in `data/raw/local_runs/` with SHA-256 `manifest.json`.
  - `sync-guests`        : Copy `squip_probe.c`, `victim_workload.c`, & `ptp_sync.c` into VMs and compile.
  - `run-calibration`    : Execute N=1..30 ALU1 calibration and invoke `calibrate-summary`.
  - `run-experiment`     : Execute paired victim/observer runs (`N=18` watermark) with `ptp_kvm` clock sync,
                           non-deadlocking `SIGSTOP`/`SIGCONT` pre-tagging, `trace-cmd start/stop/extract/report -t`,
                           window `--guard-frac`, and statistical audit.
  - `run-perf-policies`  : Run ftrace-free 4-policy `sudo perf stat -x ,` benchmarks with continuous co-runner.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import json
import lzma
import os
import pathlib
import pwd
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from typing import Optional

EXIT_PASS = 0
EXIT_VIOLATION = 1
EXIT_INCONCLUSIVE = 2

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent

MANIFEST_JSON = "manifest.json"
CALIBRATION_SUMMARY_JSON = "calibration_summary.json"
OVERLAP_REPORT_JSON = "overlap_report.json"
EVAL_JSON = "eval.json"

CORESCHED_SCOPE_THREAD_GROUP = "thread-group"
FLAG_VICTIM = "--victim"
FLAG_OBSERVER = "--observer"
FLAG_SCOPE = "--scope"
FLAG_CLASS1_ITERS = "--class1-iters"
TRACE_CMD_BIN = "trace-cmd"
TIMER_AUTO = "auto"
TIMER_RDPRU = "rdpru"
TIMER_RDTSC = "rdtsc"


def load_lab_toml(config_path: pathlib.Path = REPO_ROOT / "env" / "lab.toml") -> dict:
    with config_path.open("rb") as fh:
        return tomllib.load(fh)


def parse_os_release(etc_root: pathlib.Path = pathlib.Path("/etc")) -> dict[str, str]:
    os_rel = etc_root / "os-release"
    if not os_rel.is_file():
        return {}
    out: dict[str, str] = {}
    for line in os_rel.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def ensure_debian_trixie_host(etc_root: pathlib.Path = pathlib.Path("/etc")) -> tuple[bool, str]:
    """Fail-closed OS safety gate refusing live hardware/VM runs outside Debian Trixie."""
    info = parse_os_release(etc_root)
    os_id = info.get("ID", "unknown")
    codename = info.get("VERSION_CODENAME", "unknown")
    if os_id != "debian" or codename != "trixie":
        return (
            False,
            f"Refusing live execution on non-target host (ID={os_id}, codename={codename}; requires debian/trixie).",
        )
    return True, f"Verified target host debian/{codename}"


def parse_cpu_list(spec: str) -> set[int]:
    cpus: set[int] = set()
    for part in spec.replace(" ", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a_str, b_str = part.split("-", 1)
            a, b = int(a_str), int(b_str)
            if b < a:
                raise ValueError(f"Invalid CPU range '{part}'")
            cpus.update(range(a, b + 1))
        else:
            cpus.add(int(part))
    return cpus


def read_self_cpus_allowed(proc_root: pathlib.Path = pathlib.Path("/proc")) -> Optional[set[int]]:
    status_path = proc_root / "self" / "status"
    if not status_path.is_file():
        return None
    for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("Cpus_allowed_list:"):
            spec = line.split(":", 1)[1].strip()
            return parse_cpu_list(spec) if spec else set()
    return None


def resolve_ssh_key_path(raw_path: str) -> pathlib.Path:
    """Resolve `~/` under original SUDO_USER home when invoked via sudo."""
    if raw_path.startswith("~/") and os.geteuid() == 0 and os.environ.get("SUDO_USER"):
        try:
            home = pathlib.Path(pwd.getpwnam(os.environ["SUDO_USER"]).pw_dir)
            return home / raw_path[2:]
        except KeyError:
            pass
    return pathlib.Path(raw_path).expanduser()


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def seal_run_dir(run_dir: pathlib.Path, metadata: Optional[dict] = None) -> dict:
    """Seal all captured artefacts in `run_dir` with SHA-256 checksums, skipping `*.dat` binaries."""
    if not run_dir.is_dir():
        raise FileNotFoundError(f"Run directory not found: {run_dir}")

    files: dict[str, str] = {}
    excluded: list[str] = []
    for p in sorted(run_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(run_dir).as_posix()
        if rel == MANIFEST_JSON:
            continue
        if p.suffix == ".dat":
            excluded.append(rel)
            continue
        files[rel] = sha256_file(p)

    manifest = {
        "schema_version": 1,
        "run_id": run_dir.name,
        "sealed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "metadata": metadata or {},
        "excluded_binaries": excluded,
        "files": files,
    }
    (run_dir / MANIFEST_JSON).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def parse_perf_stat_stderr(stderr_text: str, wall_duration_ms: float = 0.0) -> dict[str, float]:
    """Parse `perf stat -x ,` CSV output into structured numeric counters."""
    metrics: dict[str, float] = {
        "duration_ms": round(wall_duration_ms, 4),
        "task_clock_ms": 0.0,
        "context_switches": 0.0,
        "cpu_migrations": 0.0,
        "cycles": 0.0,
        "instructions": 0.0,
    }
    saw_duration_time = False
    for raw_line in stderr_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        raw_val, unit, event = parts[0], parts[1].lower(), parts[2].lower()
        if raw_val in {"", "<not counted>", "<not supported>"}:
            continue
        try:
            val = float(raw_val)
        except ValueError:
            continue

        if "duration_time" in event:
            if unit == "ns" or (unit == "" and val > 10_000.0):
                dur_ms = val / 1_000_000.0
            elif unit in {"s", "sec", "seconds"}:
                dur_ms = val * 1_000.0
            else:
                dur_ms = val
            metrics["duration_ms"] = round(dur_ms, 4)
            saw_duration_time = True
        elif "task-clock" in event:
            metrics["task_clock_ms"] = val
            if not saw_duration_time and metrics["duration_ms"] <= 0.0:
                metrics["duration_ms"] = val
        elif "context-switches" in event:
            metrics["context_switches"] = val
        elif "cpu-migrations" in event:
            metrics["cpu_migrations"] = val
        elif "cycles" in event:
            metrics["cycles"] = val
        elif "instructions" in event:
            metrics["instructions"] = val

    return metrics


def build_ssh_base_cmd(ssh_key_path: str, ssh_user: str, port: int) -> list[str]:
    expanded_key = str(resolve_ssh_key_path(ssh_key_path))
    return [
        "ssh",
        "-i",
        expanded_key,
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ConnectTimeout=5",
        "-p",
        str(port),
        f"{ssh_user}@127.0.0.1",
    ]


def build_scp_upload_cmd(
    ssh_key_path: str, ssh_user: str, port: int, sources: list[pathlib.Path], remote_dir: str
) -> list[str]:
    expanded_key = str(resolve_ssh_key_path(ssh_key_path))
    return [
        "scp",
        "-i",
        expanded_key,
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ConnectTimeout=5",
        "-P",
        str(port),
        *[str(s) for s in sources],
        f"{ssh_user}@127.0.0.1:{remote_dir}",
    ]


def build_scp_download_cmd(
    ssh_key_path: str, ssh_user: str, port: int, remote_path: str, local_dst: pathlib.Path
) -> list[str]:
    expanded_key = str(resolve_ssh_key_path(ssh_key_path))
    return [
        "scp",
        "-i",
        expanded_key,
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ConnectTimeout=5",
        "-P",
        str(port),
        f"{ssh_user}@127.0.0.1:{remote_path}",
        str(local_dst),
    ]


def build_trace_start_cmd(cpu_mask_hex: str) -> list[str]:
    return [
        "sudo",
        "trace-cmd",
        "start",
        "-b",
        "16384",
        "-C",
        "x86-tsc",
        "-M",
        cpu_mask_hex,
        "-e",
        "sched:sched_switch",
    ]


def build_trace_extract_cmd(trace_dat: pathlib.Path) -> list[str]:
    return ["sudo", "trace-cmd", "extract", "-o", str(trace_dat)]


def build_trace_report_cmd(trace_dat: pathlib.Path) -> list[str]:
    return ["sudo", "trace-cmd", "report", "-t", str(trace_dat)]


def build_clock_sync_cmd(
    ssh_key_path: str,
    ssh_user: str,
    port: int,
    utc_iso_or_epoch: str,
) -> list[str]:
    return [*build_ssh_base_cmd(ssh_key_path, ssh_user, port), f"date -u -s {utc_iso_or_epoch} >/dev/null"]


def spawn_paused(cmd: list[str], capture_stderr: bool = False) -> subprocess.Popen:
    """Spawn child stopped via `sh -c 'kill -STOP $$; exec "$@"'` after execve closes errpipe."""
    stderr_target = subprocess.PIPE if capture_stderr else None
    proc = subprocess.Popen(
        ["sh", "-c", 'kill -STOP $$; exec "$@"', "_", *cmd],
        stderr=stderr_target,
        text=capture_stderr,
    )
    _, status = os.waitpid(proc.pid, os.WUNTRACED)
    if not os.WIFSTOPPED(status):
        raise RuntimeError(f"Child PID {proc.pid} exited before SIGSTOP (status={status})")
    return proc


def resume_process(pid: int) -> None:
    os.kill(pid, signal.SIGCONT)


def _run_checked(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        cmd_str = " ".join(cmd)
        msg = f"Command failed (exit={res.returncode}): {cmd_str}"
        if detail:
            msg = f"{msg} -> {detail}"
        raise RuntimeError(msg)
    return res


def _read_pidfile(pid_path: pathlib.Path) -> int:
    if not pid_path.is_file():
        raise FileNotFoundError(f"PID file not found: {pid_path}")
    return int(pid_path.read_text(encoding="utf-8").strip())


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False


def _guest_vcpu_tids(
    qemu_pid: int, proc_root: pathlib.Path = pathlib.Path("/proc")
) -> list[str]:
    """Return sorted host TIDs strictly matching `CPU <N>/KVM` (matches coresched_ctl.c)."""
    task_dir = proc_root / str(qemu_pid) / "task"
    if not task_dir.is_dir():
        return []
    tid_pairs: list[tuple[int, str]] = []
    for entry in task_dir.iterdir():
        try:
            tid_num = int(entry.name)
            comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except (OSError, ValueError):
            continue
        if re.fullmatch(r"CPU \d+/KVM", comm):
            tid_pairs.append((tid_num, entry.name))
    tid_pairs.sort(key=lambda item: item[0])
    return [name for _, name in tid_pairs]


def _require_debian_gate() -> bool:
    ok, msg = ensure_debian_trixie_host()
    if not ok:
        print(f"ERROR: {msg}", file=sys.stderr)
        return False
    return True


def _check_native_slice_cpus(cfg: dict, required_cpus: set[int]) -> bool:
    """Ensure current shell is allowed on target native CPUs (escape confined user.slice)."""
    allowed = read_self_cpus_allowed()
    if allowed is None or required_cpus.issubset(allowed):
        return True
    slice_name = cfg["cpu"]["experimental_slice"]
    uid = os.geteuid()
    gid = os.getgid()
    cli_str = " ".join(sys.argv)
    print(
        f"ERROR: Current cgroup Cpus_allowed_list lacks required CPUs {sorted(required_cpus)} "
        f"(likely confined by `make preflight` to {cfg['cpu']['housekeeping_cpus']}).\n"
        f"Re-run inside the unconfined experimental slice:\n"
        f"  sudo systemd-run --quiet --scope --slice={slice_name} --same-dir -- "
        f"setpriv --reuid={uid} --regid={gid} --init-groups --reset-env -- {sys.executable} {cli_str}",
        file=sys.stderr,
    )
    return False


def _read_core_forceidle_sum_ms(
    tids: list[str],
    proc_root: pathlib.Path = pathlib.Path("/proc"),
) -> Optional[float]:
    """Sum `core_forceidle_sum` (ms) across TIDs from /proc/<tid>/sched when exposed by kernel."""
    total = 0.0
    found = False
    for tid in tids:
        sched_path = proc_root / str(tid) / "sched"
        if not sched_path.is_file():
            continue
        try:
            text = sched_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            if line.lstrip().startswith("core_forceidle_sum"):
                _, _, rhs = line.partition(":")
                try:
                    total += float(rhs.strip().split()[0])
                    found = True
                except (IndexError, ValueError):
                    pass
                break
    return round(total, 6) if found else None


def _parse_calibrated_class0_iters(stdout_text: str) -> int:
    m = re.search(r"calibrated_class0_iters=(\d+)", stdout_text)
    if not m:
        raise RuntimeError(f"Missing calibrated_class0_iters in output: {stdout_text!r}")
    val = int(m.group(1))
    if val < 1:
        raise RuntimeError(f"Invalid calibrated_class0_iters={val}")
    return val


def _calibrate_victim_class0_iters(
    cmd_prefix: list[str],
    victim_bin: str,
    class1_iters: int,
    cpu_id: int,
) -> int:
    """Run quiet-core `victim_workload --calibrate-only` before starting the observer."""
    if cmd_prefix:
        remote_cmd = f"{victim_bin} --calibrate-only --class1-iters {class1_iters} --cpu {cpu_id}"
        res = _run_checked([*cmd_prefix, remote_cmd])
    else:
        res = _run_checked(
            [victim_bin, "--calibrate-only", "--class1-iters", str(class1_iters), "--cpu", str(cpu_id)]
        )
    return _parse_calibrated_class0_iters(res.stdout)


def sync_guest_clocks(cfg: dict, allow_ssh_fallback: bool = False) -> dict[str, object]:
    """Synchronise both KVM guests via `ptp_kvm` (/dev/ptp0 -> CLOCK_REALTIME); fail closed unless fallback allowed."""
    vm_cfg = cfg["vm"]
    ssh_user = vm_cfg["ssh_user"]
    ssh_key = vm_cfg["ssh_key_path"]
    v_port = int(vm_cfg["guests"]["victim_vm"]["ssh_port"])
    o_port = int(vm_cfg["guests"]["observer_vm"]["ssh_port"])

    v_ssh = build_ssh_base_cmd(ssh_key, ssh_user, v_port)
    o_ssh = build_ssh_base_cmd(ssh_key, ssh_user, o_port)

    sync_mode = "ptp_kvm"
    ptp_err = ""
    for role, ssh_base in (("victim_vm", v_ssh), ("observer_vm", o_ssh)):
        res = subprocess.run(
            [
                *ssh_base,
                'PATH=/usr/sbin:/sbin:$PATH modprobe ptp_kvm || true; '
                'i=0; while [ ! -c /dev/ptp0 ] && [ "$i" -lt 20 ]; do sleep 0.05; i=$((i+1)); done; '
                '/root/squip_bench/ptp_sync',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            ptp_err = f"{role}: {(res.stderr or res.stdout).strip() or f'exit={res.returncode}'}"
            if not allow_ssh_fallback:
                raise RuntimeError(
                    f"ptp_kvm clock sync failed ({ptp_err}); pass --allow-ssh-clock-fallback to override."
                )
            sync_mode = "ssh_epoch_fallback"
            break

    if sync_mode == "ssh_epoch_fallback":
        for port in (v_port, o_port):
            _run_checked(build_clock_sync_cmd(ssh_key, ssh_user, port, f"@{time.time():.6f}"))

    def _remote_epoch_ns(ssh_base: list[str]) -> Optional[int]:
        r = subprocess.run([*ssh_base, "date +%s%N"], capture_output=True, text=True, check=False)
        try:
            return int(r.stdout.strip()) if r.returncode == 0 else None
        except ValueError:
            return None

    vt = _remote_epoch_ns(v_ssh)
    ot = _remote_epoch_ns(o_ssh)
    skew_ms = round(abs(ot - vt) / 1_000_000.0, 3) if (vt is not None and ot is not None) else None
    return {"sync_mode": sync_mode, "measured_skew_plus_rtt_ms": skew_ms}


def cmd_sync_guests(cfg: dict) -> int:
    if not _require_debian_gate():
        return EXIT_INCONCLUSIVE
    vm_cfg = cfg["vm"]
    ssh_user = vm_cfg["ssh_user"]
    ssh_key = vm_cfg["ssh_key_path"]
    srcs = [
        REPO_ROOT / "src" / "squip_probe.c",
        REPO_ROOT / "src" / "victim_workload.c",
        REPO_ROOT / "src" / "ptp_sync.c",
    ]

    for role in ("victim_vm", "observer_vm"):
        port = int(vm_cfg["guests"][role]["ssh_port"])
        ssh_cmd = build_ssh_base_cmd(ssh_key, ssh_user, port)
        _run_checked([*ssh_cmd, "mkdir -p /root/squip_bench"])
        _run_checked(build_scp_upload_cmd(ssh_key, ssh_user, port, srcs, "/root/squip_bench/"))
        _run_checked(
            [
                *ssh_cmd,
                "gcc -std=gnu11 -O2 -Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror /root/squip_bench/squip_probe.c -o /root/squip_bench/squip_probe && "
                "gcc -std=gnu11 -O2 -Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror /root/squip_bench/victim_workload.c -o /root/squip_bench/victim_workload && "
                "gcc -std=gnu11 -O2 -Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror /root/squip_bench/ptp_sync.c -o /root/squip_bench/ptp_sync",
            ]
        )
        chk = subprocess.run([*ssh_cmd, "/root/squip_bench/squip_probe --check-rdpru"], capture_output=True, text=True, check=False)
        status_txt = (chk.stdout or chk.stderr).strip()
        resolved = "rdpru" if chk.returncode == 0 else "rdtsc (KVM masks RDPRU via INTERCEPT_RDPRU)"
        ptp_chk = subprocess.run(
            [
                *ssh_cmd,
                'PATH=/usr/sbin:/sbin:$PATH modprobe ptp_kvm 2>&1 || true; '
                '[ -c /dev/ptp0 ] && echo "ptp_kvm=ready" || echo "ptp_kvm=unavailable"',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        ptp_status = " ".join((ptp_chk.stdout or ptp_chk.stderr or "").strip().splitlines()) or "ptp_kvm=unknown"
        print(f"{role}: {status_txt} -> --timer auto will use {resolved} ({ptp_status})")
    print("Synced and compiled probe, victim, and ptp_sync tools inside both KVM guests.")
    return EXIT_PASS


def _run_single_calibration(
    cfg: dict,
    args: argparse.Namespace,
    run_id: str,
    emit_plot: bool,
    extra_meta: Optional[dict] = None,
) -> int:
    if not _require_debian_gate():
        return EXIT_INCONCLUSIVE
    cpu_id = int(args.cpu if args.cpu is not None else cfg["cpu"]["victim_primary"])
    if not _check_native_slice_cpus(cfg, {cpu_id}):
        return EXIT_INCONCLUSIVE

    run_dir = REPO_ROOT / "data" / "raw" / "local_runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    cal_csv = run_dir / "calibration_n1_30.csv"
    probe_bin = REPO_ROOT / "bin" / "squip_probe"
    if not probe_bin.exists():
        print("ERROR: Missing bin/squip_probe; run `make` first.", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    _run_checked(
        [
            str(probe_bin),
            "--mode",
            "calibrate",
            "--n-min",
            "1",
            "--n-max",
            "30",
            "--timer",
            args.timer,
            "--samples",
            str(args.samples),
            "--cpu",
            str(cpu_id),
            "--out",
            str(cal_csv),
        ]
    )
    meta = {
        "experiment": "B1_alu1_calibration",
        "cpu": cpu_id,
        "timer": args.timer,
        "samples_per_n": args.samples,
    }
    if extra_meta:
        meta.update(extra_meta)
    seal_run_dir(run_dir, meta)

    out_dir = REPO_ROOT / "data" / "processed" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    cal_json = out_dir / CALIBRATION_SUMMARY_JSON
    cmd = [
        sys.executable,
        str(REPO_ROOT / "analysis" / "contention_analyzer.py"),
        "calibrate-summary",
        "--calibrate-csv",
        str(cal_csv),
        "--out-json",
        str(cal_json),
        "--out-csv",
        str(out_dir / "calibration_summary.csv"),
    ]
    if emit_plot:
        cmd.extend(["--plot", str(REPO_ROOT / "figures" / "alu1_knee.pdf")])
    rc = subprocess.run(cmd, check=False).returncode
    if cal_json.is_file():
        cal_data = json.loads(cal_json.read_text(encoding="utf-8"))
        print(
            f"Summary: run_id={run_id} | exit={rc} | "
            f"detected_knee_n_muls={cal_data.get('detected_knee_n_muls')} | "
            f"expected_zen3_knee_match={cal_data.get('expected_zen3_knee_match')}"
        )
    return rc


def _validate_repeat_args(args: argparse.Namespace) -> bool:
    if args.repeats < 1:
        print(f"ERROR: --repeats must be >= 1 (got {args.repeats}).", file=sys.stderr)
        return False
    if args.cooldown_sec < 0.0:
        print(f"ERROR: --cooldown-sec must be >= 0 (got {args.cooldown_sec}).", file=sys.stderr)
        return False
    return True


def _run_calibration_repeats(cfg: dict, args: argparse.Namespace) -> tuple[int, list[pathlib.Path]]:
    cal_jsons: list[pathlib.Path] = []
    for rep in range(1, args.repeats + 1):
        child_id = f"{args.run_id}_r{rep:02d}"
        rc = _run_single_calibration(
            cfg,
            args,
            child_id,
            emit_plot=False,
            extra_meta={
                "parent_run_id": args.run_id,
                "repeat_index": rep,
                "repeats_total": args.repeats,
            },
        )
        cal_json = REPO_ROOT / "data" / "processed" / child_id / CALIBRATION_SUMMARY_JSON
        if rc != EXIT_PASS or not cal_json.is_file():
            return (rc if rc != EXIT_PASS else EXIT_INCONCLUSIVE), []
        cal_jsons.append(cal_json)
        if rep < args.repeats and args.cooldown_sec > 0.0:
            time.sleep(args.cooldown_sec)
    return EXIT_PASS, cal_jsons


def cmd_run_calibration(cfg: dict, args: argparse.Namespace) -> int:
    if not _validate_repeat_args(args):
        return EXIT_INCONCLUSIVE
    if args.repeats == 1:
        return _run_single_calibration(cfg, args, args.run_id, emit_plot=bool(args.plot))
    if not _require_debian_gate():
        return EXIT_INCONCLUSIVE
    cpu_id = int(args.cpu if args.cpu is not None else cfg["cpu"]["victim_primary"])
    if not _check_native_slice_cpus(cfg, {cpu_id}):
        return EXIT_INCONCLUSIVE

    rep_rc, cal_jsons = _run_calibration_repeats(cfg, args)
    if rep_rc != EXIT_PASS:
        return rep_rc

    out_dir = REPO_ROOT / "data" / "processed" / args.run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    cons_json = out_dir / CALIBRATION_SUMMARY_JSON
    agg_cmd = [
        sys.executable,
        str(REPO_ROOT / "analysis" / "contention_analyzer.py"),
        "aggregate-calibrations",
        *[arg for p in cal_jsons for arg in ("--cal-json", str(p))],
        "--out-json",
        str(cons_json),
        "--out-csv",
        str(out_dir / "calibration_summary.csv"),
    ]
    if args.plot:
        agg_cmd.extend(["--plot", str(REPO_ROOT / "figures" / "alu1_knee.pdf")])
    agg_rc = subprocess.run(agg_cmd, check=False).returncode
    if cons_json.is_file():
        cal_data = json.loads(cons_json.read_text(encoding="utf-8"))
        agree = (cal_data.get("consensus") or {}).get("agreement_label", "n/a")
        print(
            f"Summary: run_id={args.run_id} | exit={agg_rc} | repeats={agree} | "
            f"detected_knee_n_muls={cal_data.get('detected_knee_n_muls')} | "
            f"expected_zen3_knee_match={cal_data.get('expected_zen3_knee_match')}"
        )
    return agg_rc


def format_experiment_summary(
    run_id: str,
    eval_data: Optional[dict],
    overlap_data: Optional[dict] = None,
    manifest_meta: Optional[dict] = None,
    rc: int = EXIT_PASS,
) -> str:
    """Format a concise 1-line experiment verdict and diagnostic summary."""
    timer = (manifest_meta or {}).get("resolved_timer") or (manifest_meta or {}).get("timer") or "n/a"
    verdict = (eval_data or {}).get("verdict", "NO_EVAL")
    wd = (eval_data or {}).get("welch_dudect") or {}
    max_t = wd.get("max_abs_welch_t")
    vet = ((eval_data or {}).get("alignment_diagnostics") or {}).get("victim_equal_time_check") or {}
    vet_t = vet.get("max_abs_welch_t")
    parts = [f"run_id={run_id}", f"exit={rc}", f"verdict={verdict}", f"timer={timer}"]
    cons_blk = (eval_data or {}).get("consensus")
    if isinstance(cons_blk, dict) and cons_blk.get("agreement_label"):
        parts.append(f"repeats={cons_blk['agreement_label']}")
    if max_t is not None:
        parts.append(f"max|t|={max_t}")
    if vet_t is not None:
        parts.append(f"victim_eq|t|={vet_t}")
    if overlap_data:
        ov_verdict = overlap_data.get("verdict")
        ov_pct = (overlap_data.get("overlap") or {}).get("concurrent_overlap_pct")
        cd = (overlap_data.get("case_d") or {}).get("total_transitions")
        if ov_verdict:
            parts.append(f"trace={ov_verdict}")
        if ov_pct is not None:
            parts.append(f"overlap_pct={ov_pct}")
        if cd is not None:
            parts.append(f"case_d={cd}")
    if manifest_meta:
        v_fi = manifest_meta.get("victim_core_forceidle_delta_ms")
        o_fi = manifest_meta.get("observer_core_forceidle_delta_ms")
        if v_fi is not None or o_fi is not None:
            parts.append(f"forceidle_ms=({v_fi},{o_fi})")
    return "Summary: " + " | ".join(parts)


def _chown_if_needed(path: pathlib.Path) -> None:
    if os.geteuid() != 0 and path.exists():
        subprocess.run(["sudo", "chown", f"{os.getuid()}:{os.getgid()}", str(path)], check=False)


class _TraceSession:
    """Manage host `trace-cmd` recording and report extraction for a single run."""

    def __init__(self, enabled: bool, mask_hex: str, trace_dat: pathlib.Path, trace_txt: pathlib.Path) -> None:
        self.enabled = enabled
        self.mask_hex = mask_hex
        self.trace_dat = trace_dat
        self.trace_txt = trace_txt
        self.started = False
        self.stopped = False

    def start(self) -> None:
        if self.enabled and not self.started:
            subprocess.run(
                ["sudo", TRACE_CMD_BIN, "reset"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _run_checked(build_trace_start_cmd(self.mask_hex))
            self.started = True

    def stop(self) -> None:
        if self.started and not self.stopped:
            subprocess.run(["sudo", TRACE_CMD_BIN, "stop"], check=False)
            self.stopped = True

    def finalize(self) -> None:
        if not self.started:
            return
        self.stop()
        ex_res = subprocess.run(build_trace_extract_cmd(self.trace_dat), check=False, capture_output=True, text=True)
        if ex_res.returncode != 0:
            detail = (ex_res.stderr or ex_res.stdout or "").strip()
            print(f"ERROR: trace-cmd extract failed (exit={ex_res.returncode}): {detail}", file=sys.stderr)
        elif self.trace_dat.exists():
            _chown_if_needed(self.trace_dat)
            rep = subprocess.run(build_trace_report_cmd(self.trace_dat), capture_output=True, text=True, check=False)
            if rep.returncode == 0 and rep.stdout.strip():
                self.trace_txt.write_text(rep.stdout, encoding="utf-8")
            else:
                detail = (rep.stderr or rep.stdout or "").strip()
                print(
                    f"ERROR: trace-cmd report produced unusable output (exit={rep.returncode}): {detail}",
                    file=sys.stderr,
                )
        subprocess.run(["sudo", TRACE_CMD_BIN, "reset"], check=False)


def _validate_single_experiment_preconditions(
    cfg: dict,
    args: argparse.Namespace,
) -> Optional[tuple[int, int]]:
    if not _require_debian_gate():
        return None
    if args.regime == "native" and args.policy == "scope_thread":
        print(
            "ERROR: --policy scope_thread requires multi-threaded KVM/QEMU guests (native probe/victim are single-threaded).",
            file=sys.stderr,
        )
        return None
    cpu_cfg = cfg["cpu"]
    victim_cpu = int(cpu_cfg["victim_primary"])
    observer_cpu = int(cpu_cfg["observer_presets"][args.topology])
    if args.regime == "native" and not _check_native_slice_cpus(cfg, {victim_cpu, observer_cpu}):
        return None
    return victim_cpu, observer_cpu


def _normalize_timer_choice(timer: str) -> str:
    if timer == TIMER_AUTO:
        return TIMER_AUTO
    if timer == TIMER_RDPRU:
        return TIMER_RDPRU
    if timer == TIMER_RDTSC:
        return TIMER_RDTSC
    raise ValueError(f"Unsupported timer mode: {timer!r}")


def _resolve_native_timer(o_bin: str, requested_timer: str) -> str:
    safe_timer = _normalize_timer_choice(requested_timer)
    if safe_timer != TIMER_AUTO:
        return safe_timer
    chk = subprocess.run([o_bin, "--check-rdpru"], capture_output=True, text=True, check=False)
    return TIMER_RDPRU if chk.returncode == 0 else TIMER_RDTSC


def _apply_native_coresched_policy(
    policy: str,
    victim_pids_str: str,
    observer_pids_str: str,
    audit_json: pathlib.Path,
) -> int:
    if policy == "unisolated":
        return 0
    ctl_mode = "share" if policy == "same_cookie" else "isolate"
    ctl_rc = subprocess.run(
        [
            "sudo",
            str(REPO_ROOT / "bin" / "coresched_ctl"),
            ctl_mode,
            FLAG_VICTIM,
            victim_pids_str,
            FLAG_OBSERVER,
            observer_pids_str,
            FLAG_SCOPE,
            CORESCHED_SCOPE_THREAD_GROUP,
            "--out",
            str(audit_json),
        ],
        check=False,
    ).returncode
    _chown_if_needed(audit_json)
    return ctl_rc


def _run_native_timed_pair(
    v_proc: subprocess.Popen,
    o_proc: subprocess.Popen,
    trace_session: _TraceSession,
) -> tuple[int, float]:
    resume_process(o_proc.pid)
    time.sleep(0.05)
    trace_session.start()
    t_vic0 = time.monotonic()
    try:
        resume_process(v_proc.pid)
        v_rc = v_proc.wait()
    finally:
        victim_wall_ms = round((time.monotonic() - t_vic0) * 1000.0, 3)
        trace_session.stop()
    return v_rc, victim_wall_ms


def _execute_native_experiment(
    args: argparse.Namespace,
    victim_cpu: int,
    observer_cpu: int,
    class1_iters: int,
    lbl_csv: pathlib.Path,
    obs_raw: pathlib.Path,
    audit_json: pathlib.Path,
    trace_session: _TraceSession,
) -> tuple[int, dict[str, object]]:
    v_bin = str(REPO_ROOT / "bin" / "victim_workload")
    o_bin = str(REPO_ROOT / "bin" / "squip_probe")
    resolved_timer = _resolve_native_timer(o_bin, args.timer)
    calibrated_class0_iters = _calibrate_victim_class0_iters([], v_bin, class1_iters, victim_cpu)
    v_proc = spawn_paused(
        [
            v_bin,
            "--trials",
            str(args.trials),
            FLAG_CLASS1_ITERS,
            str(class1_iters),
            "--class0-iters",
            str(calibrated_class0_iters),
            "--clock",
            "monotonic_raw",
            "--cpu",
            str(victim_cpu),
            "--out",
            str(lbl_csv),
        ]
    )
    o_proc = spawn_paused(
        [
            o_bin,
            "--mode",
            "observe",
            "--n",
            str(args.n_muls),
            "--timer",
            args.timer,
            "--clock",
            "monotonic_raw",
            "--samples",
            "0",
            "--cpu",
            str(observer_cpu),
            "--out",
            str(obs_raw),
        ]
    )
    victim_pids_str = str(v_proc.pid)
    observer_pids_str = str(o_proc.pid)
    victim_tid_list = [victim_pids_str]
    observer_tid_list = [observer_pids_str]
    ctl_rc = _apply_native_coresched_policy(args.policy, victim_pids_str, observer_pids_str, audit_json)
    if ctl_rc != 0:
        v_proc.kill()
        o_proc.kill()
        v_proc.wait()
        o_proc.wait()
        return ctl_rc, {}

    v_forceidle_before = _read_core_forceidle_sum_ms(victim_tid_list)
    o_forceidle_before = _read_core_forceidle_sum_ms(observer_tid_list)
    v_rc, victim_wall_ms = _run_native_timed_pair(v_proc, o_proc, trace_session)
    v_forceidle_after = _read_core_forceidle_sum_ms(victim_tid_list)
    o_forceidle_after = _read_core_forceidle_sum_ms(observer_tid_list)
    o_proc.send_signal(signal.SIGTERM)
    o_rc = o_proc.wait(timeout=10)
    if v_rc != 0 or o_rc != 0:
        print(f"ERROR: Native processes exited v={v_rc}, o={o_rc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE, {}
    return EXIT_PASS, {
        "victim_pids_str": victim_pids_str,
        "observer_pids_str": observer_pids_str,
        "clock_sync_meta": {"sync_mode": "native_monotonic_raw"},
        "resolved_timer": resolved_timer,
        "calibrated_class0_iters": calibrated_class0_iters,
        "victim_wall_ms": victim_wall_ms,
        "v_forceidle_before": v_forceidle_before,
        "o_forceidle_before": o_forceidle_before,
        "v_forceidle_after": v_forceidle_after,
        "o_forceidle_after": o_forceidle_after,
    }


def _resolve_kvm_guest_vcpus(
    cfg: dict,
    smp: int,
) -> Optional[tuple[int, int, list[str], list[str]]]:
    vm_cfg = cfg["vm"]
    v_pid = _read_pidfile(REPO_ROOT / vm_cfg["guests"]["victim_vm"]["pidfile"])
    o_pid = _read_pidfile(REPO_ROOT / vm_cfg["guests"]["observer_vm"]["pidfile"])
    if not _pid_alive(v_pid) or not _pid_alive(o_pid):
        print(f"ERROR: Stale QEMU pidfile (victim={v_pid}, observer={o_pid} not alive).", file=sys.stderr)
        return None

    v_vcpus = _guest_vcpu_tids(v_pid)
    o_vcpus = _guest_vcpu_tids(o_pid)
    if len(v_vcpus) != smp or len(o_vcpus) != smp:
        print(
            f"ERROR: Expected {smp} CPU <N>/KVM threads per guest; got victim={len(v_vcpus)}, observer={len(o_vcpus)}.",
            file=sys.stderr,
        )
        return None
    return v_pid, o_pid, v_vcpus, o_vcpus


def _apply_kvm_coresched_policy(
    policy: str,
    v_pid: int,
    o_pid: int,
    audit_json: pathlib.Path,
) -> int:
    if policy == "unisolated":
        return 0
    scope_flag = "thread" if policy == "scope_thread" else CORESCHED_SCOPE_THREAD_GROUP
    ctl_mode = "share" if policy == "same_cookie" else "isolate"
    ctl_rc = subprocess.run(
        [
            "sudo",
            str(REPO_ROOT / "bin" / "coresched_ctl"),
            ctl_mode,
            FLAG_VICTIM,
            str(v_pid),
            FLAG_OBSERVER,
            str(o_pid),
            FLAG_SCOPE,
            scope_flag,
            "--require-vcpu",
            "--out",
            str(audit_json),
        ],
        check=False,
    ).returncode
    _chown_if_needed(audit_json)
    if policy == "scope_thread":
        if ctl_rc != EXIT_VIOLATION:
            print(
                f"ERROR: Expected H1 isolation violation (exit 1) under --scope thread, got exit {ctl_rc}.",
                file=sys.stderr,
            )
            return EXIT_INCONCLUSIVE
        return 0
    return ctl_rc


def _resolve_kvm_timer(o_ssh: list[str], requested_timer: str) -> str:
    safe_timer = _normalize_timer_choice(requested_timer)
    if safe_timer != TIMER_AUTO:
        return safe_timer
    chk_kvm = subprocess.run(
        [*o_ssh, "/root/squip_bench/squip_probe --check-rdpru"],
        capture_output=True,
        text=True,
        check=False,
    )
    return TIMER_RDPRU if chk_kvm.returncode == 0 else TIMER_RDTSC


def _start_kvm_observer(o_ssh: list[str], n_muls: int, timer: str) -> Optional[subprocess.Popen]:
    safe_timer = _normalize_timer_choice(timer)
    safe_n_muls = int(n_muls)
    if safe_n_muls < 1:
        raise ValueError(f"n_muls must be >= 1 (got {safe_n_muls})")
    _run_checked(
        [
            *o_ssh,
            "if [ -f /root/squip_bench/obs.pid ]; then "
            "kill -TERM $(cat /root/squip_bench/obs.pid) 2>/dev/null || true; "
            "fi; rm -f /root/squip_bench/obs.pid /root/squip_bench/observer_raw.csv",
        ]
    )
    o_remote_cmd = (
        "sh -c 'echo $$ > /root/squip_bench/obs.pid; "
        f"exec /root/squip_bench/squip_probe --mode observe --n {safe_n_muls} "
        f"--timer {safe_timer} --clock realtime --samples 0 --cpu 0 "
        "--out /root/squip_bench/observer_raw.csv'"
    )
    o_proc = subprocess.Popen([*o_ssh, o_remote_cmd])
    for _ in range(100):
        if o_proc.poll() is not None:
            break
        chk_pid = subprocess.run([*o_ssh, "test -s /root/squip_bench/obs.pid"], capture_output=True, check=False)
        if chk_pid.returncode == 0:
            return o_proc
        time.sleep(0.1)
    if o_proc.poll() is None:
        o_proc.kill()
        o_proc.wait()
    print("ERROR: Observer squip_probe failed to write /root/squip_bench/obs.pid within 10s.", file=sys.stderr)
    return None


def _stop_kvm_observer(o_ssh: list[str], o_proc: subprocess.Popen) -> int:
    stop_cmd = [
        *o_ssh,
        "if [ -f /root/squip_bench/obs.pid ]; then kill -TERM $(cat /root/squip_bench/obs.pid) 2>/dev/null || true; rm -f /root/squip_bench/obs.pid; fi",
    ]
    stop_res = subprocess.run(stop_cmd, check=False)
    if stop_res.returncode != 0:
        time.sleep(0.5)
        subprocess.run(stop_cmd, check=False)
    try:
        return o_proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        o_proc.kill()
        return o_proc.wait()


def _run_kvm_timed_pair(
    v_ssh: list[str],
    o_ssh: list[str],
    o_proc: subprocess.Popen,
    trials: int,
    class1_iters: int,
    calibrated_class0_iters: int,
    trace_session: _TraceSession,
) -> tuple[int, int, float]:
    victim_wall_ms = 0.0
    v_rc = -1
    try:
        trace_session.start()
        t_vic0 = time.monotonic()
        try:
            v_proc = subprocess.Popen(
                [
                    *v_ssh,
                    f"/root/squip_bench/victim_workload --trials {trials} "
                    f"--class1-iters {class1_iters} --class0-iters {calibrated_class0_iters} "
                    "--clock realtime --cpu 0 --out /root/squip_bench/victim_labels.csv",
                ]
            )
            v_rc = v_proc.wait()
        finally:
            victim_wall_ms = round((time.monotonic() - t_vic0) * 1000.0, 3)
            trace_session.stop()
    finally:
        o_rc = _stop_kvm_observer(o_ssh, o_proc)
    return v_rc, o_rc, victim_wall_ms


def _execute_kvm_experiment(
    cfg: dict,
    args: argparse.Namespace,
    class1_iters: int,
    lbl_csv: pathlib.Path,
    obs_raw: pathlib.Path,
    audit_json: pathlib.Path,
    trace_session: _TraceSession,
) -> tuple[int, dict[str, object]]:
    resolved_guests = _resolve_kvm_guest_vcpus(cfg, args.smp)
    if resolved_guests is None:
        return EXIT_INCONCLUSIVE, {}
    v_pid, o_pid, v_vcpus, o_vcpus = resolved_guests

    ctl_rc = _apply_kvm_coresched_policy(args.policy, v_pid, o_pid, audit_json)
    if ctl_rc != 0:
        return ctl_rc, {}

    try:
        clock_sync_meta = sync_guest_clocks(cfg, allow_ssh_fallback=bool(args.allow_ssh_clock_fallback))
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE, {}

    vm_cfg = cfg["vm"]
    ssh_user = vm_cfg["ssh_user"]
    ssh_key = vm_cfg["ssh_key_path"]
    v_port = int(vm_cfg["guests"]["victim_vm"]["ssh_port"])
    o_port = int(vm_cfg["guests"]["observer_vm"]["ssh_port"])
    v_ssh = build_ssh_base_cmd(ssh_key, ssh_user, v_port)
    o_ssh = build_ssh_base_cmd(ssh_key, ssh_user, o_port)

    resolved_timer = _resolve_kvm_timer(o_ssh, args.timer)
    calibrated_class0_iters = _calibrate_victim_class0_iters(v_ssh, "/root/squip_bench/victim_workload", class1_iters, 0)
    o_proc = _start_kvm_observer(o_ssh, args.n_muls, args.timer)
    if o_proc is None:
        return EXIT_INCONCLUSIVE, {}

    v_forceidle_before = _read_core_forceidle_sum_ms(v_vcpus)
    o_forceidle_before = _read_core_forceidle_sum_ms(o_vcpus)
    v_rc, o_rc, victim_wall_ms = _run_kvm_timed_pair(
        v_ssh, o_ssh, o_proc, args.trials, class1_iters, calibrated_class0_iters, trace_session
    )
    v_forceidle_after = _read_core_forceidle_sum_ms(v_vcpus)
    o_forceidle_after = _read_core_forceidle_sum_ms(o_vcpus)
    if v_rc != 0 or o_rc != 0:
        print(f"ERROR: Guest workload/probe exited v={v_rc}, o={o_rc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE, {}

    _run_checked(build_scp_download_cmd(ssh_key, ssh_user, v_port, "/root/squip_bench/victim_labels.csv", lbl_csv))
    _run_checked(build_scp_download_cmd(ssh_key, ssh_user, o_port, "/root/squip_bench/observer_raw.csv", obs_raw))
    return EXIT_PASS, {
        "victim_pids_str": ",".join(v_vcpus),
        "observer_pids_str": ",".join(o_vcpus),
        "clock_sync_meta": clock_sync_meta,
        "resolved_timer": resolved_timer,
        "calibrated_class0_iters": calibrated_class0_iters,
        "victim_wall_ms": victim_wall_ms,
        "v_forceidle_before": v_forceidle_before,
        "o_forceidle_before": o_forceidle_before,
        "v_forceidle_after": v_forceidle_after,
        "o_forceidle_after": o_forceidle_after,
    }


def _compress_observer_raw_if_requested(obs_raw: pathlib.Path, compress: bool) -> pathlib.Path:
    if not compress or not obs_raw.is_file():
        return obs_raw
    obs_xz = obs_raw.with_suffix(".csv.xz")
    with obs_raw.open("rb") as src_fh, lzma.open(obs_xz, "wb") as dst_fh:
        shutil.copyfileobj(src_fh, dst_fh)
    obs_raw.unlink()
    return obs_xz


def _forceidle_delta(before: Optional[float], after: Optional[float]) -> Optional[float]:
    if before is None or after is None:
        return None
    return round(after - before, 6)


def _run_trace_overlap_stage(
    cfg: dict,
    args: argparse.Namespace,
    run_id: str,
    proc_dir: pathlib.Path,
    trace_txt: pathlib.Path,
    victim_cpu: int,
    observer_cpu: int,
    victim_pids_str: str,
    observer_pids_str: str,
    emit_plot: bool,
    manifest_meta: dict,
) -> tuple[int, Optional[dict]]:
    if not args.with_trace:
        return EXIT_PASS, None
    if not trace_txt.is_file() or not victim_pids_str or not observer_pids_str:
        print("ERROR: --with-trace requested but trace_report.txt or TIDs missing.", file=sys.stderr)
        return EXIT_INCONCLUSIVE, None

    overlap_json_path = proc_dir / OVERLAP_REPORT_JSON
    tr_cmd = [
        sys.executable,
        str(REPO_ROOT / "analysis" / "trace_overlap_verifier.py"),
        "--trace",
        str(trace_txt),
        "--victim-cpu",
        str(victim_cpu),
        "--observer-cpu",
        str(observer_cpu),
        "--victim-pids",
        victim_pids_str,
        "--observer-pids",
        observer_pids_str,
        "--env-audit",
        str(REPO_ROOT / cfg["paths"]["environment_audit"]),
        "--intervals-csv",
        str(proc_dir / "sched_intervals.csv"),
        "--report-json",
        str(overlap_json_path),
    ]
    if emit_plot:
        tr_cmd.extend(["--plot", str(REPO_ROOT / "figures" / "forced_idle_overlap.pdf")])
    tr_rc = subprocess.run(tr_cmd, check=False).returncode
    overlap_data = json.loads(overlap_json_path.read_text(encoding="utf-8")) if overlap_json_path.is_file() else None
    if args.policy == "distinct_cookies" and tr_rc != EXIT_PASS:
        print(format_experiment_summary(run_id, None, overlap_data, manifest_meta, tr_rc))
        return tr_rc, overlap_data
    if args.policy == "scope_thread" and tr_rc != EXIT_VIOLATION:
        print(
            f"ERROR: Expected trace overlap violation (exit 1) under --scope thread, got exit {tr_rc}.",
            file=sys.stderr,
        )
        return EXIT_INCONCLUSIVE, overlap_data
    if tr_rc == EXIT_INCONCLUSIVE:
        return EXIT_INCONCLUSIVE, overlap_data
    return EXIT_PASS, overlap_data


def _run_statistical_eval_stage(
    args: argparse.Namespace,
    run_id: str,
    proc_dir: pathlib.Path,
    obs_analysis_path: pathlib.Path,
    lbl_csv: pathlib.Path,
    guard_frac: float,
    emit_plot: bool,
    overlap_data: Optional[dict],
    manifest_meta: dict,
) -> int:
    uniso_policies = {"unisolated", "same_cookie", "scope_thread"}
    analyzer_mode = "unisolated" if args.policy in uniso_policies else "isolated"
    if args.topology != "smt":
        analyzer_mode = "control"
    eval_json_path = proc_dir / EVAL_JSON
    an_cmd = [
        sys.executable,
        str(REPO_ROOT / "analysis" / "contention_analyzer.py"),
        "analyze-run",
        "--samples-csv",
        str(obs_analysis_path),
        "--labels-csv",
        str(lbl_csv),
        "--mode",
        analyzer_mode,
        "--guard-frac",
        str(guard_frac),
        "--window-agg",
        args.window_agg,
        "--permutations",
        "1000",
        "--out-json",
        str(eval_json_path),
    ]
    if args.allow_unequal_victim_time:
        an_cmd.append("--allow-unequal-victim-time")
    if emit_plot:
        an_cmd.extend(["--plot", str(REPO_ROOT / "figures" / "dudect_welch.pdf")])
    an_rc = subprocess.run(an_cmd, check=False).returncode
    eval_data = json.loads(eval_json_path.read_text(encoding="utf-8")) if eval_json_path.is_file() else None
    print(format_experiment_summary(run_id, eval_data, overlap_data, manifest_meta, an_rc))
    if eval_data and eval_data.get("verdict") == "INCONCLUSIVE_VICTIM_TIMING_LEAK":
        cause_note = (
            "In unisolated SMT runs this can occur from symmetric ALU1 contention slowing Victim Class 1."
            if args.policy in uniso_policies
            else "Check host thermal/IRQ stability or victim Class 0/1 calibration."
        )
        print(
            f"NOTE: {cause_note}\n"
            f"To inspect the timing separation without modifying raw CSVs, run:\n"
            f"  python3 analysis/contention_analyzer.py analyze-run --samples-csv {obs_analysis_path} "
            f"--labels-csv {lbl_csv} --mode {analyzer_mode} --guard-frac {guard_frac} "
            f"--window-agg {args.window_agg} --permutations 1000 --allow-unequal-victim-time "
            f"--out-json {eval_json_path}",
            file=sys.stderr,
        )
    return an_rc


def _run_single_experiment(
    cfg: dict,
    args: argparse.Namespace,
    run_id: str,
    emit_plot: bool,
    extra_meta: Optional[dict] = None,
) -> int:
    cpus = _validate_single_experiment_preconditions(cfg, args)
    if cpus is None:
        return EXIT_INCONCLUSIVE
    victim_cpu, observer_cpu = cpus

    run_dir = REPO_ROOT / "data" / "raw" / "local_runs" / run_id
    proc_dir = REPO_ROOT / "data" / "processed" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    proc_dir.mkdir(parents=True, exist_ok=True)

    obs_raw = run_dir / "observer_raw.csv"
    lbl_csv = run_dir / "victim_labels.csv"
    audit_json = run_dir / "cookie_audit.json"
    class1_iters = args.class1_iters if args.class1_iters is not None else 1_600_000
    default_guard = 0.10 if args.regime == "kvm" else 0.05
    guard_frac = args.guard_frac if args.guard_frac is not None else default_guard

    trace_txt = run_dir / "trace_report.txt"
    trace_session = _TraceSession(
        enabled=bool(args.with_trace),
        mask_hex=f"{(1 << victim_cpu) | (1 << observer_cpu):x}",
        trace_dat=run_dir / "trace.dat",
        trace_txt=trace_txt,
    )
    if os.geteuid() != 0 and (args.policy != "unisolated" or args.with_trace):
        subprocess.run(["sudo", "-v"], check=False)

    try:
        if args.regime == "native":
            exec_rc, exec_info = _execute_native_experiment(
                args, victim_cpu, observer_cpu, class1_iters, lbl_csv, obs_raw, audit_json, trace_session
            )
        else:
            exec_rc, exec_info = _execute_kvm_experiment(
                cfg, args, class1_iters, lbl_csv, obs_raw, audit_json, trace_session
            )
    finally:
        trace_session.finalize()

    if exec_rc != EXIT_PASS:
        return exec_rc

    obs_analysis_path = _compress_observer_raw_if_requested(obs_raw, bool(args.compress_raw))
    manifest_meta = {
        "regime": args.regime,
        "topology": args.topology,
        "smp": args.smp,
        "policy": args.policy,
        "n_muls": args.n_muls,
        "timer": args.timer,
        "resolved_timer": exec_info["resolved_timer"],
        "trials": args.trials,
        "class1_iters": class1_iters,
        "calibrated_class0_iters": exec_info["calibrated_class0_iters"],
        "victim_wall_ms": exec_info["victim_wall_ms"],
        "guard_frac": guard_frac,
        "window_agg": args.window_agg,
        "compressed_raw": bool(args.compress_raw),
        "victim_cpu": victim_cpu,
        "observer_cpu": observer_cpu,
        "with_trace": bool(args.with_trace),
        "victim_core_forceidle_delta_ms": _forceidle_delta(
            exec_info["v_forceidle_before"], exec_info["v_forceidle_after"]
        ),
        "observer_core_forceidle_delta_ms": _forceidle_delta(
            exec_info["o_forceidle_before"], exec_info["o_forceidle_after"]
        ),
        "clock_sync": exec_info["clock_sync_meta"],
    }
    if extra_meta:
        manifest_meta.update(extra_meta)
    seal_run_dir(run_dir, manifest_meta)

    tr_rc, overlap_data = _run_trace_overlap_stage(
        cfg,
        args,
        run_id,
        proc_dir,
        trace_txt,
        victim_cpu,
        observer_cpu,
        str(exec_info["victim_pids_str"]),
        str(exec_info["observer_pids_str"]),
        emit_plot,
        manifest_meta,
    )
    if tr_rc != EXIT_PASS:
        return tr_rc

    return _run_statistical_eval_stage(
        args,
        run_id,
        proc_dir,
        obs_analysis_path,
        lbl_csv,
        guard_frac,
        emit_plot,
        overlap_data,
        manifest_meta,
    )


def _load_repeat_manifest_meta(child_id: str) -> Optional[dict]:
    child_man = REPO_ROOT / "data" / "raw" / "local_runs" / child_id / MANIFEST_JSON
    if not child_man.is_file():
        return None
    return json.loads(child_man.read_text(encoding="utf-8")).get("metadata")


def _run_one_experiment_repeat(
    cfg: dict,
    args: argparse.Namespace,
    rep: int,
) -> tuple[int, pathlib.Path, pathlib.Path, Optional[dict]]:
    child_id = f"{args.run_id}_r{rep:02d}"
    rc = _run_single_experiment(
        cfg,
        args,
        child_id,
        emit_plot=False,
        extra_meta={
            "parent_run_id": args.run_id,
            "repeat_index": rep,
            "repeats_total": args.repeats,
        },
    )
    child_proc = REPO_ROOT / "data" / "processed" / child_id
    child_eval = child_proc / EVAL_JSON
    child_ov = child_proc / OVERLAP_REPORT_JSON
    meta = _load_repeat_manifest_meta(child_id)
    missing_ov = bool(args.with_trace) and not child_ov.is_file()
    if not child_eval.is_file() or missing_ov:
        return (rc if rc != EXIT_PASS else EXIT_INCONCLUSIVE), child_eval, child_ov, meta
    return EXIT_PASS, child_eval, child_ov, meta


def _run_experiment_repeats(
    cfg: dict,
    args: argparse.Namespace,
) -> tuple[int, list[pathlib.Path], list[pathlib.Path], Optional[dict]]:
    eval_paths: list[pathlib.Path] = []
    overlap_paths: list[pathlib.Path] = []
    last_manifest_meta: Optional[dict] = None
    for rep in range(1, args.repeats + 1):
        rep_rc, child_eval, child_ov, meta = _run_one_experiment_repeat(cfg, args, rep)
        if meta is not None:
            last_manifest_meta = meta
        if rep_rc != EXIT_PASS:
            return rep_rc, [], [], last_manifest_meta
        eval_paths.append(child_eval)
        if args.with_trace:
            overlap_paths.append(child_ov)
        if rep < args.repeats and args.cooldown_sec > 0.0:
            time.sleep(args.cooldown_sec)
    return EXIT_PASS, eval_paths, overlap_paths, last_manifest_meta


def _aggregate_experiment_traces(
    args: argparse.Namespace,
    cons_proc: pathlib.Path,
    overlap_paths: list[pathlib.Path],
    last_manifest_meta: Optional[dict],
) -> tuple[int, Optional[dict]]:
    if not args.with_trace:
        return EXIT_PASS, None
    cons_ov_json = cons_proc / OVERLAP_REPORT_JSON
    tr_agg_cmd = [
        sys.executable,
        str(REPO_ROOT / "analysis" / "trace_overlap_verifier.py"),
        *[arg for p in overlap_paths for arg in ("--aggregate", str(p))],
        "--copy-representative-intervals",
        str(cons_proc / "sched_intervals.csv"),
        "--report-json",
        str(cons_ov_json),
    ]
    if args.plot:
        tr_agg_cmd.extend(["--plot", str(REPO_ROOT / "figures" / "forced_idle_overlap.pdf")])
    tr_rc = subprocess.run(tr_agg_cmd, check=False).returncode
    cons_overlap_data = json.loads(cons_ov_json.read_text(encoding="utf-8")) if cons_ov_json.is_file() else None
    if args.policy == "distinct_cookies" and tr_rc != EXIT_PASS:
        print(format_experiment_summary(args.run_id, None, cons_overlap_data, last_manifest_meta, tr_rc))
        return tr_rc, cons_overlap_data
    if args.policy == "scope_thread" and tr_rc != EXIT_VIOLATION:
        print(
            f"ERROR: Expected consensus trace overlap violation (exit 1) under --scope thread, got exit {tr_rc}.",
            file=sys.stderr,
        )
        return EXIT_INCONCLUSIVE, cons_overlap_data
    if tr_rc == EXIT_INCONCLUSIVE:
        return EXIT_INCONCLUSIVE, cons_overlap_data
    return EXIT_PASS, cons_overlap_data


def cmd_run_experiment(cfg: dict, args: argparse.Namespace) -> int:
    if not _validate_repeat_args(args):
        return EXIT_INCONCLUSIVE
    if args.repeats == 1:
        return _run_single_experiment(cfg, args, args.run_id, emit_plot=bool(args.plot))
    if _validate_single_experiment_preconditions(cfg, args) is None:
        return EXIT_INCONCLUSIVE

    rep_rc, eval_paths, overlap_paths, last_manifest_meta = _run_experiment_repeats(cfg, args)
    if rep_rc != EXIT_PASS:
        return rep_rc

    cons_proc = REPO_ROOT / "data" / "processed" / args.run_id
    cons_proc.mkdir(parents=True, exist_ok=True)
    tr_rc, cons_overlap_data = _aggregate_experiment_traces(args, cons_proc, overlap_paths, last_manifest_meta)
    if tr_rc != EXIT_PASS:
        return tr_rc

    cons_eval_json = cons_proc / EVAL_JSON
    agg_cmd = [
        sys.executable,
        str(REPO_ROOT / "analysis" / "contention_analyzer.py"),
        "aggregate-evals",
        *[arg for p in eval_paths for arg in ("--eval", str(p))],
        *[arg for p in overlap_paths for arg in ("--overlap", str(p))],
        "--out-json",
        str(cons_eval_json),
        "--out-repeats-csv",
        str(cons_proc / "repeats_summary.csv"),
    ]
    if args.plot:
        agg_cmd.extend(["--plot", str(REPO_ROOT / "figures" / "dudect_welch.pdf")])
    an_rc = subprocess.run(agg_cmd, check=False).returncode
    cons_eval_data = json.loads(cons_eval_json.read_text(encoding="utf-8")) if cons_eval_json.is_file() else None
    print(format_experiment_summary(args.run_id, cons_eval_data, cons_overlap_data, last_manifest_meta, an_rc))
    return an_rc


def _apply_perf_coresched_cookie(policy: str, v_proc: subprocess.Popen, perf_proc: subprocess.Popen) -> int:
    if policy not in {"same_cookie", "distinct_cookies"}:
        return 0
    mode_flag = "share" if policy == "same_cookie" else "isolate"
    ctl_rc = subprocess.run(
        [
            "sudo",
            str(REPO_ROOT / "bin" / "coresched_ctl"),
            mode_flag,
            FLAG_VICTIM,
            str(v_proc.pid),
            FLAG_OBSERVER,
            str(perf_proc.pid),
            FLAG_SCOPE,
            CORESCHED_SCOPE_THREAD_GROUP,
        ],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode
    if ctl_rc != 0:
        v_proc.kill()
        perf_proc.kill()
        v_proc.wait()
        perf_proc.wait()
    return ctl_rc


def _run_single_perf_repeat(
    probe_bin: str,
    policy: str,
    rep: int,
    v_cpu: int,
    o_cpu: int,
    args: argparse.Namespace,
) -> tuple[int, Optional[dict]]:
    # Continuous co-runner ensures 100% concurrent contention during perf measurement window.
    v_proc = spawn_paused(
        [probe_bin, "--mode", "observe", "--n", str(args.n_muls), "--timer", args.timer, "--samples", "0", "--cpu", str(v_cpu), "--out", "/dev/null"]
    )
    perf_proc = spawn_paused(
        [
            "sudo",
            "perf",
            "stat",
            "-x",
            ",",
            "-e",
            "duration_time,task-clock,context-switches,cpu-migrations,cycles,instructions",
            "--",
            probe_bin,
            "--mode",
            "observe",
            "--n",
            str(args.n_muls),
            "--timer",
            args.timer,
            "--samples",
            str(args.samples),
            "--cpu",
            str(o_cpu),
            "--out",
            "/dev/null",
        ],
        capture_stderr=True,
    )
    ctl_rc = _apply_perf_coresched_cookie(policy, v_proc, perf_proc)
    if ctl_rc != 0:
        return ctl_rc, None

    t0 = time.monotonic()
    resume_process(v_proc.pid)
    resume_process(perf_proc.pid)
    _out, stderr_txt = perf_proc.communicate()
    wall_ms = (time.monotonic() - t0) * 1000.0
    v_proc.send_signal(signal.SIGTERM)
    v_rc = v_proc.wait(timeout=10)

    if perf_proc.returncode != 0 or v_rc != 0:
        print(
            f"ERROR: perf policy '{policy}' repeat {rep} failed (perf={perf_proc.returncode}, victim={v_rc}): {stderr_txt}",
            file=sys.stderr,
        )
        return EXIT_INCONCLUSIVE, None

    parsed = parse_perf_stat_stderr(stderr_txt or "", wall_duration_ms=wall_ms)
    row = {
        "policy": policy,
        "repeat": rep,
        "total_threads": 2,
        "duration_ms": f"{parsed['duration_ms']:.4f}",
        "task_clock_ms": f"{parsed['task_clock_ms']:.4f}",
        "context_switches": int(parsed["context_switches"]),
        "cpu_migrations": int(parsed["cpu_migrations"]),
        "cycles": int(parsed["cycles"]),
        "instructions": int(parsed["instructions"]),
    }
    return EXIT_PASS, row


def cmd_run_perf_policies(cfg: dict, args: argparse.Namespace) -> int:
    if args.repeats < 1:
        print(f"ERROR: --repeats must be >= 1 (got {args.repeats}).", file=sys.stderr)
        return EXIT_INCONCLUSIVE
    if not _require_debian_gate():
        return EXIT_INCONCLUSIVE
    if not shutil.which("perf"):
        print("ERROR: `perf` binary not installed.", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    cpu_cfg = cfg["cpu"]
    needed = {
        int(cpu_cfg["victim_primary"]),
        int(cpu_cfg["observer_presets"]["smt"]),
        int(cpu_cfg["observer_presets"]["same_l3"]),
    }
    if not _check_native_slice_cpus(cfg, needed):
        return EXIT_INCONCLUSIVE

    run_dir = REPO_ROOT / "data" / "raw" / "local_runs" / args.run_id
    proc_dir = REPO_ROOT / "data" / "processed" / args.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    proc_dir.mkdir(parents=True, exist_ok=True)

    probe_bin = str(REPO_ROOT / "bin" / "squip_probe")
    perf_csv = run_dir / "perf_policies.csv"
    policies = ("baseline_cookie0", "same_cookie", "distinct_cookies", "different_core")
    rows: list[dict] = []

    for policy in policies:
        subprocess.run(["sudo", "-v"], check=False)
        v_cpu = int(cpu_cfg["victim_primary"])
        o_cpu = int(cpu_cfg["observer_presets"]["same_l3"] if policy == "different_core" else cpu_cfg["observer_presets"]["smt"])
        for rep in range(args.repeats):
            rep_rc, row = _run_single_perf_repeat(probe_bin, policy, rep, v_cpu, o_cpu, args)
            if rep_rc != EXIT_PASS or row is None:
                return rep_rc
            rows.append(row)

    with perf_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    seal_run_dir(
        run_dir,
        {
            "experiment": "B9_4policy_perf",
            "repeats": args.repeats,
            "total_threads": 2,
            "n_muls": args.n_muls,
            "timer": args.timer,
        },
    )

    perf_summary_csv = proc_dir / "perf_summary.csv"
    oh_cmd = [
        sys.executable,
        str(REPO_ROOT / "analysis" / "contention_analyzer.py"),
        "overhead-summary",
        "--perf-csv",
        str(perf_csv),
        "--n-cpus",
        str(os.cpu_count() or 32),
        "--out-csv",
        str(perf_summary_csv),
    ]
    if args.plot:
        oh_cmd.extend(["--plot", str(REPO_ROOT / "figures" / "perf_overhead.pdf")])
    rc = subprocess.run(oh_cmd, check=False).returncode
    print(f"Summary: run_id={args.run_id} | exit={rc} | perf_summary={perf_summary_csv}")
    return rc


def cmd_plan_suite(cfg: dict, repeats: int = 10) -> int:
    """Print the ordered bare-metal Debian 13 (Trixie) experiment & synthesis sequence."""
    slice_name = cfg["cpu"]["experimental_slice"]
    wrap = (
        f'sudo systemd-run --quiet --scope --slice={slice_name} --same-dir -- '
        'setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env --'
    )
    rep_flags = f"--repeats {repeats} --window-agg mean --compress-raw"
    steps = [
        "# Host provisioning & preflight audit (once on headless Debian 13)",
        "make preflight && make vms-build",
        "",
        f"# Native CPU experiments ({repeats}-run consensus for B1-B3; 30 repeats for B9)",
        f"{wrap} python3 analysis/experiment_runner.py run-calibration --run-id b1_calibration_n1_30 --samples 1000 --repeats {repeats} --plot",
        f"{wrap} python3 analysis/experiment_runner.py run-experiment --run-id b2_native_unisolated --regime native --topology smt --policy unisolated {rep_flags} --allow-unequal-victim-time",
        f"{wrap} python3 analysis/experiment_runner.py run-experiment --run-id b3_native_distinct --regime native --topology smt --policy distinct_cookies {rep_flags}",
        f"{wrap} python3 analysis/experiment_runner.py run-perf-policies --run-id b9_perf_4policy --repeats 30 --plot",
        "",
        f"# KVM/QEMU cross-VM experiments ({repeats}-run consensus for B4-B8b)",
        "make vms-start TOPO=smt SMP=1 && python3 analysis/experiment_runner.py sync-guests",
        f"python3 analysis/experiment_runner.py run-experiment --run-id b4_kvm_smt_unisolated --regime kvm --topology smt --smp 1 --policy unisolated {rep_flags} --allow-unequal-victim-time --with-trace",
        f"python3 analysis/experiment_runner.py run-experiment --run-id b5_kvm_h1_scope_thread --regime kvm --topology smt --smp 1 --policy scope_thread {rep_flags} --allow-unequal-victim-time --with-trace",
        f"python3 analysis/experiment_runner.py run-experiment --run-id b6_kvm_smt_distinct --regime kvm --topology smt --smp 1 --policy distinct_cookies {rep_flags} --with-trace --plot",
        "make vms-stop",
        "",
        "make vms-start TOPO=smt SMP=2 && python3 analysis/experiment_runner.py sync-guests",
        f"python3 analysis/experiment_runner.py run-experiment --run-id b7_kvm_smt_2vcpu --regime kvm --topology smt --smp 2 --policy distinct_cookies {rep_flags} --with-trace",
        "make vms-stop",
        "",
        "make vms-start TOPO=same_l3 SMP=1 && python3 analysis/experiment_runner.py sync-guests",
        f"python3 analysis/experiment_runner.py run-experiment --run-id b8a_kvm_same_l3 --regime kvm --topology same_l3 --smp 1 --policy unisolated {rep_flags}",
        "make vms-stop",
        "",
        "make vms-start TOPO=cross_ccx SMP=1 && python3 analysis/experiment_runner.py sync-guests",
        f"python3 analysis/experiment_runner.py run-experiment --run-id b8b_kvm_cross_ccx --regime kvm --topology cross_ccx --smp 1 --policy unisolated {rep_flags}",
        "make vms-stop",
        "",
        "# Cross-run synthesis & overlaid plots",
        "python3 analysis/contention_analyzer.py meta-summary --secondary-dir data/raw/secondary --out-csv data/processed/secondary_meta_summary.csv --plot figures/secondary_channels.pdf",
        'python3 analysis/contention_analyzer.py compare-runs --run "B2 Native Unisolated=data/processed/b2_native_unisolated/eval.json" --run "B3 Native PR_SCHED_CORE=data/processed/b3_native_distinct/eval.json" --run "B4 KVM Unisolated=data/processed/b4_kvm_smt_unisolated/eval.json" --overlap "B4 KVM Unisolated=data/processed/b4_kvm_smt_unisolated/overlap_report.json" --run "B5 KVM H1 (--scope thread)=data/processed/b5_kvm_h1_scope_thread/eval.json" --overlap "B5 KVM H1 (--scope thread)=data/processed/b5_kvm_h1_scope_thread/overlap_report.json" --run "B6 KVM PR_SCHED_CORE=data/processed/b6_kvm_smt_distinct/eval.json" --overlap "B6 KVM PR_SCHED_CORE=data/processed/b6_kvm_smt_distinct/overlap_report.json" --run "B7 KVM 2-vCPU=data/processed/b7_kvm_smt_2vcpu/eval.json" --overlap "B7 KVM 2-vCPU=data/processed/b7_kvm_smt_2vcpu/overlap_report.json" --run "B8a KVM Same-L3=data/processed/b8a_kvm_same_l3/eval.json" --run "B8b KVM Cross-CCX=data/processed/b8b_kvm_cross_ccx/eval.json" --out-csv data/processed/experiment_summary.csv --out-full-csv data/processed/experiment_full_metrics.csv --out-md data/processed/experiment_summary.md --plot figures/dudect_welch.pdf',
        "python3 analysis/infographic_generator.py experiment-dashboard --calibration-json data/processed/b1_calibration_n1_30/calibration_summary.json --overlap-json data/processed/b6_kvm_smt_distinct/overlap_report.json --unisolated-json data/processed/b4_kvm_smt_unisolated/eval.json --isolated-json data/processed/b6_kvm_smt_distinct/eval.json --perf-csv data/raw/local_runs/b9_perf_4policy/perf_policies.csv --out-pdf figures/experiment_dashboard.pdf --out-svg docs/figures/experiment_dashboard.svg",
        "python3 analysis/infographic_generator.py timeline-comparison --broken-intervals data/processed/b5_kvm_h1_scope_thread/sched_intervals.csv --broken-report data/processed/b5_kvm_h1_scope_thread/overlap_report.json --isolated-intervals data/processed/b6_kvm_smt_distinct/sched_intervals.csv --isolated-report data/processed/b6_kvm_smt_distinct/overlap_report.json --out-pdf figures/h1_vs_isolated_timeline.pdf --out-svg docs/figures/h1_vs_isolated_timeline.svg",
        "python3 analysis/infographic_generator.py triangulation-dashboard --secondary-dir data/raw/secondary --div-smt-json data/processed/div_smt_welch_t_results.json --calibration-json data/processed/b1_calibration_n1_30/calibration_summary.json --full-metrics-csv data/processed/experiment_full_metrics.csv --perf-summary-csv data/processed/b9_perf_4policy/perf_summary.csv --out-pdf figures/triangulation_dashboard.pdf --out-svg docs/figures/triangulation_dashboard.svg",
        "python3 analysis/infographic_generator.py matrix-scorecard --full-metrics-csv data/processed/experiment_full_metrics.csv --out-pdf figures/matrix_scorecard.pdf --out-svg docs/figures/matrix_scorecard.svg",
        "python3 analysis/infographic_generator.py perf-mechanism --perf-csv data/raw/local_runs/b9_perf_4policy/perf_policies.csv --perf-summary-csv data/processed/b9_perf_4policy/perf_summary.csv --out-pdf figures/perf_mechanism.pdf --out-svg docs/figures/perf_mechanism.svg",
        'python3 analysis/infographic_generator.py repeat-stability --eval-json "B2 Native Unisolated=data/processed/b2_native_unisolated/eval.json" --eval-json "B3 Native PR_SCHED_CORE=data/processed/b3_native_distinct/eval.json" --eval-json "B4 KVM Unisolated=data/processed/b4_kvm_smt_unisolated/eval.json" --eval-json "B5 KVM H1 (--scope thread)=data/processed/b5_kvm_h1_scope_thread/eval.json" --eval-json "B6 KVM PR_SCHED_CORE=data/processed/b6_kvm_smt_distinct/eval.json" --eval-json "B7 KVM 2-vCPU=data/processed/b7_kvm_smt_2vcpu/eval.json" --eval-json "B8a KVM Same-L3=data/processed/b8a_kvm_same_l3/eval.json" --eval-json "B8b KVM Cross-CCX=data/processed/b8b_kvm_cross_ccx/eval.json" --overlap-json "B4 KVM Unisolated=data/processed/b4_kvm_smt_unisolated/overlap_report.json" --overlap-json "B5 KVM H1 (--scope thread)=data/processed/b5_kvm_h1_scope_thread/overlap_report.json" --overlap-json "B6 KVM PR_SCHED_CORE=data/processed/b6_kvm_smt_distinct/overlap_report.json" --overlap-json "B7 KVM 2-vCPU=data/processed/b7_kvm_smt_2vcpu/overlap_report.json" --calibration-json data/processed/b1_calibration_n1_30/calibration_summary.json --out-pdf figures/repeat_stability.pdf --out-svg docs/figures/repeat_stability.svg',
    ]
    print("\n".join(steps))
    return EXIT_PASS


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Bare-metal experiment & SHA-256 sealing orchestrator.")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("seal-run", help="Generate SHA-256 manifest.json in a local_runs/<run_id> folder.")
    ps.add_argument("--run-dir", required=True)

    pps = sub.add_parser("plan-suite", help="Print ordered bare-metal Debian 13 experiment execution sequence.")
    pps.add_argument("--repeats", type=int, default=10, help="Independent repeats per B1-B8b experiment (default 10).")

    sub.add_parser("sync-guests", help="[Debian] Sync and compile squip_probe, victim_workload & ptp_sync in VMs.")

    pc = sub.add_parser("run-calibration", help="[Debian] Run N=1..30 calibration and detect ALU1 stall knee.")
    pc.add_argument("--run-id", default="b1_calibration_n1_30")
    pc.add_argument("--samples", type=int, default=1000)
    pc.add_argument("--timer", choices=["auto", "rdpru", "rdtsc"], default="auto")
    pc.add_argument("--cpu", type=int)
    pc.add_argument("--repeats", type=int, default=1, help="Number of independent repeat captures (default 1).")
    pc.add_argument("--cooldown-sec", type=float, default=1.0, help="Cooldown seconds between repeats (default 1.0).")
    pc.add_argument("--plot", action="store_true")

    pe = sub.add_parser("run-experiment", help="[Debian] Run paired experiment with trace & leakage analysis.")
    pe.add_argument("--run-id", required=True)
    pe.add_argument("--regime", choices=["native", "kvm"], required=True)
    pe.add_argument("--topology", choices=["smt", "same_l3", "cross_ccx"], default="smt")
    pe.add_argument("--smp", type=int, choices=[1, 2], default=1)
    pe.add_argument("--policy", choices=["unisolated", "same_cookie", "distinct_cookies", "scope_thread"], required=True)
    pe.add_argument("--n-muls", type=int, default=18, help="ALU1 observe prime burst (default 18 watermark).")
    pe.add_argument("--timer", choices=["auto", "rdpru", "rdtsc"], default="auto")
    pe.add_argument("--trials", type=int, default=1000)
    pe.add_argument("--class1-iters", type=int)
    pe.add_argument("--guard-frac", type=float)
    pe.add_argument("--window-agg", choices=["median", "mean"], default="median")
    pe.add_argument("--repeats", type=int, default=1, help="Number of independent repeat captures (default 1).")
    pe.add_argument("--cooldown-sec", type=float, default=1.0, help="Cooldown seconds between repeats (default 1.0).")
    pe.add_argument("--allow-ssh-clock-fallback", action="store_true")
    pe.add_argument("--allow-unequal-victim-time", action="store_true")
    pe.add_argument("--compress-raw", action="store_true")
    pe.add_argument("--with-trace", action="store_true")
    pe.add_argument("--plot", action="store_true")

    pp = sub.add_parser("run-perf-policies", help="[Debian] Run ftrace-free 4-policy perf stat benchmark.")
    pp.add_argument("--run-id", default="b9_perf_4policy")
    pp.add_argument("--repeats", type=int, default=30)
    pp.add_argument("--samples", type=int, default=150000)
    pp.add_argument("--n-muls", type=int, default=18)
    pp.add_argument("--timer", choices=["auto", "rdpru", "rdtsc"], default="auto")
    pp.add_argument("--plot", action="store_true")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.cmd == "seal-run":
        manifest = seal_run_dir(pathlib.Path(args.run_dir))
        print(json.dumps(manifest, indent=2))
        return EXIT_PASS

    cfg = load_lab_toml()
    try:
        if args.cmd == "plan-suite":
            return cmd_plan_suite(cfg, repeats=args.repeats)
        if args.cmd == "sync-guests":
            return cmd_sync_guests(cfg)
        if args.cmd == "run-calibration":
            return cmd_run_calibration(cfg, args)
        if args.cmd == "run-experiment":
            return cmd_run_experiment(cfg, args)
        if args.cmd == "run-perf-policies":
            return cmd_run_perf_policies(cfg, args)
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE
    return EXIT_INCONCLUSIVE


if __name__ == "__main__":
    raise SystemExit(main())
