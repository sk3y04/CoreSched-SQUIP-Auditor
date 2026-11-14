#!/usr/bin/env python3
"""Reproducible Debian 13.8.0 & KVM/QEMU lab controller for Module 0.

Pure Python 3.13 standard-library CLI managing host preflight stabilisation,
headless Debian Trixie base-image construction, CoW QCOW2 overlays, direct
QEMU lifecycle, per-thread vCPU/housekeeping pinning, and JSON manifests.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any, Callable, Sequence


DEFAULT_CONFIG_REL = Path("env/lab.toml")
_SHA256_CHUNK_BYTES = 1024 * 1024


class LabError(RuntimeError):
    """Raised on configuration, preflight, VM build, or lifecycle failures."""


@dataclass(frozen=True)
class ProjectConfig:
    name: str
    target_os_id: str
    target_os_codename: str
    target_debian_release: str
    expected_config_hz: int
    expected_config_sched_core: str


@dataclass(frozen=True)
class GrubConfig:
    dropin_path: str
    cmdline_linux_default: str
    required_cmdline_tokens: tuple[str, ...]
    forbidden_cmdline_tokens: tuple[str, ...]


@dataclass(frozen=True)
class CpuConfig:
    victim_primary: int
    victim_aux: int
    observer_aux: int
    housekeeping_cpus: str
    l3_same_domain_cpus: tuple[int, ...]
    l3_different_domain_cpu: int
    systemd_confined_slices: tuple[str, ...]
    experimental_slice: str
    expected_scaling_driver: str
    expected_governor: str
    expected_boost: int
    expected_smt_siblings: dict[str, str]
    observer_presets: dict[str, int]


@dataclass(frozen=True)
class GuestSpec:
    name: str
    role: str
    overlay: str
    ssh_port: int
    pidfile: str
    serial_log: str
    monitor_sock: str


@dataclass(frozen=True)
class VmConfig:
    release: str
    memory_mb: int
    disk_size: str
    default_smp: int
    allowed_smp: tuple[int, ...]
    default_topology: str
    guest_packages: tuple[str, ...]
    kernel_append: str
    ssh_user: str
    ssh_key_path: str
    ssh_ready_timeout_s: float
    ssh_poll_interval_s: float
    stop_timeout_s: float
    guests: dict[str, GuestSpec]


@dataclass(frozen=True)
class PathsConfig:
    vms_dir: str
    boot_dir: str
    run_dir: str
    logs_dir: str
    base_image: str
    kernel: str
    initrd: str
    manifests_dir: str
    host_dpkg_lock: str
    host_apt_holds: str
    environment_audit: str
    guest_dpkg_lock: str
    vm_manifest: str
    vcpu_affinity_map: str


@dataclass(frozen=True)
class LabConfig:
    project: ProjectConfig
    grub: GrubConfig
    cpu: CpuConfig
    vm: VmConfig
    paths: PathsConfig


def default_run_cmd(
    cmd: Sequence[str],
    *,
    check: bool = False,
    capture_output: bool = True,
    text: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute a subprocess command without shell interpolation."""
    return subprocess.run(
        list(cmd),
        check=check,
        capture_output=capture_output,
        text=text,
    )


def default_pid_alive(pid: int) -> bool:
    """Return True if a process with the given PID currently exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def default_tcp_probe(host: str, port: int, timeout_s: float) -> bool:
    """Return True if a TCP connection to host:port succeeds."""
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def default_send_monitor_cmd(sock_path: Path, command: str, timeout_s: float) -> None:
    """Send a single command over a QEMU HMP Unix domain socket."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_s)
        sock.connect(str(sock_path))
        sock.sendall(f"{command.rstrip()}\n".encode("utf-8"))


@dataclass
class SystemContext:
    """Injectable host-interface boundary enabling deterministic mocked testing."""

    repo_root: Path
    proc_root: Path = Path("/proc")
    sys_root: Path = Path("/sys")
    boot_root: Path = Path("/boot")
    dev_root: Path = Path("/dev")
    etc_root: Path = Path("/etc")
    uname_release: str | None = None
    geteuid: Callable[[], int] = os.geteuid
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = default_run_cmd
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    pid_alive: Callable[[int], bool] = default_pid_alive
    tcp_probe: Callable[[str, int, float], bool] = default_tcp_probe
    send_monitor_cmd: Callable[[Path, str, float], None] = default_send_monitor_cmd
    kill_pid: Callable[[int, int], None] = os.kill

    def kernel_release(self) -> str:
        return self.uname_release or os.uname().release


def _require_keys(section: dict[str, Any], keys: Sequence[str], label: str) -> None:
    missing = [k for k in keys if k not in section]
    if missing:
        raise LabError(f"Missing keys in [{label}]: {', '.join(missing)}")


def load_config(config_path: Path) -> LabConfig:
    """Parse and validate env/lab.toml into typed dataclasses."""
    if not config_path.is_file():
        raise LabError(f"Configuration file not found: {config_path}")
    with config_path.open("rb") as fh:
        raw = tomllib.load(fh)

    for top in ("project", "grub", "cpu", "vm", "paths"):
        if top not in raw or not isinstance(raw[top], dict):
            raise LabError(f"Missing required TOML section [{top}]")

    proj_raw = raw["project"]
    _require_keys(
        proj_raw,
        (
            "name",
            "target_os_id",
            "target_os_codename",
            "target_debian_release",
            "expected_config_hz",
            "expected_config_sched_core",
        ),
        "project",
    )
    project = ProjectConfig(
        name=str(proj_raw["name"]),
        target_os_id=str(proj_raw["target_os_id"]),
        target_os_codename=str(proj_raw["target_os_codename"]),
        target_debian_release=str(proj_raw["target_debian_release"]),
        expected_config_hz=int(proj_raw["expected_config_hz"]),
        expected_config_sched_core=str(proj_raw["expected_config_sched_core"]),
    )

    grub_raw = raw["grub"]
    _require_keys(
        grub_raw,
        (
            "dropin_path",
            "cmdline_linux_default",
            "required_cmdline_tokens",
            "forbidden_cmdline_tokens",
        ),
        "grub",
    )
    grub = GrubConfig(
        dropin_path=str(grub_raw["dropin_path"]),
        cmdline_linux_default=str(grub_raw["cmdline_linux_default"]),
        required_cmdline_tokens=tuple(
            str(x) for x in grub_raw["required_cmdline_tokens"]
        ),
        forbidden_cmdline_tokens=tuple(
            str(x) for x in grub_raw["forbidden_cmdline_tokens"]
        ),
    )

    cpu_raw = raw["cpu"]
    _require_keys(
        cpu_raw,
        (
            "victim_primary",
            "victim_aux",
            "observer_aux",
            "housekeeping_cpus",
            "l3_same_domain_cpus",
            "l3_different_domain_cpu",
            "systemd_confined_slices",
            "experimental_slice",
            "expected_scaling_driver",
            "expected_governor",
            "expected_boost",
            "expected_smt_siblings",
            "observer_presets",
        ),
        "cpu",
    )
    cpu = CpuConfig(
        victim_primary=int(cpu_raw["victim_primary"]),
        victim_aux=int(cpu_raw["victim_aux"]),
        observer_aux=int(cpu_raw["observer_aux"]),
        housekeeping_cpus=str(cpu_raw["housekeeping_cpus"]),
        l3_same_domain_cpus=tuple(int(x) for x in cpu_raw["l3_same_domain_cpus"]),
        l3_different_domain_cpu=int(cpu_raw["l3_different_domain_cpu"]),
        systemd_confined_slices=tuple(
            str(x) for x in cpu_raw["systemd_confined_slices"]
        ),
        experimental_slice=str(cpu_raw["experimental_slice"]),
        expected_scaling_driver=str(cpu_raw["expected_scaling_driver"]),
        expected_governor=str(cpu_raw["expected_governor"]),
        expected_boost=int(cpu_raw["expected_boost"]),
        expected_smt_siblings={
            str(k): str(v) for k, v in cpu_raw["expected_smt_siblings"].items()
        },
        observer_presets={
            str(k): int(v) for k, v in cpu_raw["observer_presets"].items()
        },
    )
    if not cpu.observer_presets:
        raise LabError("[cpu.observer_presets] must define at least one topology preset")

    vm_raw = raw["vm"]
    _require_keys(
        vm_raw,
        (
            "release",
            "memory_mb",
            "disk_size",
            "default_smp",
            "allowed_smp",
            "default_topology",
            "guest_packages",
            "kernel_append",
            "ssh_user",
            "ssh_key_path",
            "ssh_ready_timeout_s",
            "ssh_poll_interval_s",
            "stop_timeout_s",
            "guests",
        ),
        "vm",
    )
    guests: dict[str, GuestSpec] = {}
    for g_key, g_val in vm_raw["guests"].items():
        _require_keys(
            g_val,
            (
                "name",
                "role",
                "overlay",
                "ssh_port",
                "pidfile",
                "serial_log",
                "monitor_sock",
            ),
            f"vm.guests.{g_key}",
        )
        guests[str(g_key)] = GuestSpec(
            name=str(g_val["name"]),
            role=str(g_val["role"]),
            overlay=str(g_val["overlay"]),
            ssh_port=int(g_val["ssh_port"]),
            pidfile=str(g_val["pidfile"]),
            serial_log=str(g_val["serial_log"]),
            monitor_sock=str(g_val["monitor_sock"]),
        )
    if "victim_vm" not in guests or "observer_vm" not in guests:
        raise LabError("[vm.guests] must define both victim_vm and observer_vm")

    vm = VmConfig(
        release=str(vm_raw["release"]),
        memory_mb=int(vm_raw["memory_mb"]),
        disk_size=str(vm_raw["disk_size"]),
        default_smp=int(vm_raw["default_smp"]),
        allowed_smp=tuple(int(x) for x in vm_raw["allowed_smp"]),
        default_topology=str(vm_raw["default_topology"]),
        guest_packages=tuple(str(x) for x in vm_raw["guest_packages"]),
        kernel_append=str(vm_raw["kernel_append"]),
        ssh_user=str(vm_raw["ssh_user"]),
        ssh_key_path=str(vm_raw["ssh_key_path"]),
        ssh_ready_timeout_s=float(vm_raw["ssh_ready_timeout_s"]),
        ssh_poll_interval_s=float(vm_raw["ssh_poll_interval_s"]),
        stop_timeout_s=float(vm_raw["stop_timeout_s"]),
        guests=guests,
    )
    if vm.default_topology not in cpu.observer_presets:
        raise LabError(
            f"vm.default_topology '{vm.default_topology}' is not in cpu.observer_presets"
        )

    paths_raw = raw["paths"]
    _require_keys(
        paths_raw,
        (
            "vms_dir",
            "boot_dir",
            "run_dir",
            "logs_dir",
            "base_image",
            "kernel",
            "initrd",
            "manifests_dir",
            "host_dpkg_lock",
            "host_apt_holds",
            "environment_audit",
            "guest_dpkg_lock",
            "vm_manifest",
            "vcpu_affinity_map",
        ),
        "paths",
    )
    paths = PathsConfig(**{k: str(paths_raw[k]) for k in PathsConfig.__dataclass_fields__})
    return LabConfig(project=project, grub=grub, cpu=cpu, vm=vm, paths=paths)


def parse_cpu_list(spec: str) -> set[int]:
    """Parse Linux sysfs or systemd CPU list specs (e.g. '0-5,9-21' or '0-5 9-21')."""
    cpus: set[int] = set()
    cleaned = spec.strip()
    if not cleaned:
        return cpus
    for token in re.split(r"[\s,]+", cleaned):
        if not token:
            continue
        if "-" in token:
            parts = token.split("-", 1)
            start = int(parts[0])
            end = int(parts[1])
            if end < start:
                raise ValueError(f"Invalid CPU range '{token}' in '{spec}'")
            cpus.update(range(start, end + 1))
        else:
            cpus.add(int(token))
    return cpus


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    """Compute SHA-256 hex digest of a file using streaming reads."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_SHA256_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write deterministic formatted JSON to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def get_git_revision(
    repo_root: Path,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = default_run_cmd,
) -> str:
    """Return short HEAD commit hash, 'unborn' for empty repos, or 'unavailable'."""
    try:
        res = run_cmd(["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"])
    except OSError:
        return "unavailable"
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    try:
        wt = run_cmd(
            ["git", "-C", str(repo_root), "rev-parse", "--is-inside-work-tree"]
        )
    except OSError:
        return "unavailable"
    if wt.returncode == 0 and wt.stdout.strip() == "true":
        return "unborn"
    return "unavailable"


def parse_os_release_text(text: str) -> dict[str, str]:
    """Parse /etc/os-release key=value lines into a dictionary."""
    result: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        result[key.strip()] = val
    return result


def read_os_release(etc_root: Path) -> dict[str, str]:
    """Read and parse <etc_root>/os-release."""
    path = etc_root / "os-release"
    if not path.is_file():
        return {}
    return parse_os_release_text(path.read_text(encoding="utf-8", errors="replace"))


def parse_kernel_config_text(text: str) -> dict[str, str]:
    """Parse kernel config lines into a mapping of CONFIG_KEY -> value."""
    cfg: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        cfg[key.strip()] = val.strip()
    return cfg


def read_kernel_config(boot_root: Path, proc_root: Path, release: str) -> dict[str, str]:
    """Load kernel config from /boot/config-<release> or fallback /proc/config.gz."""
    boot_cfg = boot_root / f"config-{release}"
    if boot_cfg.is_file():
        return parse_kernel_config_text(
            boot_cfg.read_text(encoding="utf-8", errors="replace")
        )
    proc_cfg_gz = proc_root / "config.gz"
    if proc_cfg_gz.is_file():
        with gzip.open(proc_cfg_gz, "rt", encoding="utf-8", errors="replace") as fh:
            return parse_kernel_config_text(fh.read())
    return {}


def read_l3_shared_cpu_list(sys_root: Path, cpu_id: int) -> str | None:
    """Read the L3 cache shared_cpu_list for a logical CPU from sysfs."""
    cache_dir = sys_root / "devices" / "system" / "cpu" / f"cpu{cpu_id}" / "cache"
    if not cache_dir.is_dir():
        return None
    for index_dir in sorted(cache_dir.glob("index*")):
        level_file = index_dir / "level"
        shared_file = index_dir / "shared_cpu_list"
        if level_file.is_file() and shared_file.is_file():
            if level_file.read_text(encoding="utf-8").strip() == "3":
                return shared_file.read_text(encoding="utf-8").strip()
    fallback = cache_dir / "index3" / "shared_cpu_list"
    if fallback.is_file():
        return fallback.read_text(encoding="utf-8").strip()
    return None


def parse_proc_stat_psr(stat_text: str) -> int | None:
    """Extract the last-executed processor ID (field 39 in proc(5)) safely.

    Thread names in field 2 are enclosed in parentheses and may contain spaces
    (e.g. '1234 (CPU 0/KVM) S ...'), so we split after the final ')'.
    """
    if ")" not in stat_text:
        return None
    after_comm = stat_text.rsplit(")", 1)[1].split()
    # Field 3 ('state') is index 0; field 39 ('processor' / psr) is index 36.
    if len(after_comm) <= 36:
        return None
    try:
        return int(after_comm[36])
    except ValueError:
        return None


def parse_status_cpus_allowed(status_text: str) -> str | None:
    """Extract Cpus_allowed_list from /proc/<pid>/task/<tid>/status."""
    for line in status_text.splitlines():
        if line.startswith("Cpus_allowed_list:"):
            return line.split(":", 1)[1].strip()
    return None


def parse_cpuinfo_identity(cpuinfo_text: str) -> dict[str, str | None]:
    """Extract model, family, stepping, and microcode from the first CPU stanza."""
    wanted = {
        "model name": "model_name",
        "cpu family": "cpu_family",
        "model": "model",
        "stepping": "stepping",
        "microcode": "microcode",
    }
    identity: dict[str, str | None] = {dest: None for dest in wanted.values()}
    for line in cpuinfo_text.splitlines():
        if not line.strip():
            if any(v is not None for v in identity.values()):
                break
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        dest_key = wanted.get(key.strip().lower())
        if dest_key is not None and identity[dest_key] is None:
            identity[dest_key] = val.strip()
    return identity


def read_self_cpus_allowed(proc_root: Path) -> set[int] | None:
    """Read Cpus_allowed_list for the current process from <proc_root>/self/status."""
    status_path = proc_root / "self" / "status"
    if not status_path.is_file():
        return None
    raw = parse_status_cpus_allowed(status_path.read_text(encoding="utf-8", errors="replace"))
    if raw is None:
        return None
    try:
        return parse_cpu_list(raw)
    except ValueError:
        return None


def classify_qemu_thread(
    comm: str,
    primary_cpu: int,
    aux_cpu: int | None,
    housekeeping_cpus: str,
) -> tuple[str, str]:
    """Map a QEMU thread comm name to (role, target_cpu_spec)."""
    stripped = comm.strip()
    match = re.fullmatch(r"CPU\s+(\d+)/KVM", stripped)
    if match:
        vcpu_idx = int(match.group(1))
        if vcpu_idx == 0:
            return ("vcpu0", str(primary_cpu))
        if vcpu_idx == 1:
            target = str(aux_cpu) if aux_cpu is not None else housekeeping_cpus
            return ("vcpu1", target)
        return (f"vcpu{vcpu_idx}", housekeeping_cpus)
    return ("housekeeping", housekeeping_cpus)


def resolve_ssh_key_path(cfg: LabConfig) -> Path:
    """Resolve the lab user's SSH private key path, honoring SUDO_USER."""
    raw_path = cfg.vm.ssh_key_path
    if raw_path.startswith("~/") or raw_path == "~":
        sudo_user = os.environ.get("SUDO_USER")
        if sudo_user:
            try:
                home = Path(pwd.getpwnam(sudo_user).pw_dir)
                suffix = raw_path[2:] if raw_path.startswith("~/") else ""
                return (home / suffix) if suffix else home
            except KeyError:
                pass
    return Path(raw_path).expanduser()


def _probe_tool_version(
    cmd: Sequence[str],
    ctx: SystemContext,
) -> str:
    """Capture the first non-empty output line of a tool version command."""
    try:
        res = ctx.run_cmd(list(cmd))
    except OSError:
        return "unavailable"
    output = (res.stdout or res.stderr or "").strip()
    if res.returncode != 0 or not output:
        return "unavailable"
    return output.splitlines()[0].strip()


def _probe_trace_cmd_version(ctx: SystemContext) -> str:
    """Probe trace-cmd version, falling back to `trace-cmd -h` when `--version` is rejected."""
    ver = _probe_tool_version(["trace-cmd", "--version"], ctx)
    if ver != "unavailable":
        return ver
    try:
        res = ctx.run_cmd(["trace-cmd", "-h"])
    except OSError:
        return "unavailable"
    combined = f"{res.stdout or ''}\n{res.stderr or ''}"
    for line in combined.splitlines():
        stripped = line.strip()
        if stripped and "trace-cmd version" in stripped.lower():
            return stripped
    return "unavailable"


def _resolve_within_mount(mount_dir: Path, target_str: str, base_dir: Path) -> Path:
    """Resolve a symlink target safely within mount_dir without host escape."""
    mount_resolved = mount_dir.resolve()
    target_path = Path(target_str)
    if target_path.is_absolute():
        candidate = (mount_resolved / target_str.lstrip("/")).resolve()
    else:
        candidate = (base_dir.resolve() / target_path).resolve()
    try:
        candidate.relative_to(mount_resolved)
    except ValueError as exc:
        raise LabError(
            f"Refusing symlink target '{target_str}' escaping mount '{mount_dir}'"
        ) from exc
    return candidate


def _version_sort_key(name: str) -> tuple[Any, ...]:
    parts = re.split(r"(\d+)", name)
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in parts)


def resolve_guest_boot_artifact(mount_dir: Path, prefix: str) -> tuple[Path, str]:
    """Locate a guest kernel or initrd inside a mounted root filesystem."""
    for link_candidate in (mount_dir / prefix, mount_dir / "boot" / prefix):
        if link_candidate.is_symlink():
            raw_target = os.readlink(link_candidate)
            resolved = _resolve_within_mount(
                mount_dir, raw_target, link_candidate.parent
            )
            if resolved.is_file():
                return (resolved, resolved.name)
        elif link_candidate.is_file():
            return (link_candidate, link_candidate.name)

    boot_dir = mount_dir / "boot"
    if boot_dir.is_dir():
        matches = sorted(
            (
                p
                for p in boot_dir.iterdir()
                if p.name.startswith(f"{prefix}-") and p.is_file()
            ),
            key=lambda p: _version_sort_key(p.name),
        )
        if matches:
            chosen = matches[-1]
            return (chosen, chosen.name)

    raise LabError(f"Could not find guest '{prefix}' artifact inside {mount_dir}")


def _write_boost_file(sys_root: Path, value: int) -> None:
    boost_path = sys_root / "devices" / "system" / "cpu" / "cpufreq" / "boost"
    if not boost_path.exists():
        raise LabError(f"Boost control file missing: {boost_path}")
    boost_path.write_text(f"{value}\n", encoding="utf-8")


def run_preflight(
    cfg: LabConfig,
    ctx: SystemContext,
    *,
    check_only: bool = False,
) -> dict[str, Any]:
    """Confine host slices, fix CPU frequency/boost, and audit all invariants."""
    os_rel = read_os_release(ctx.etc_root)
    os_ok = (
        os_rel.get("ID") == cfg.project.target_os_id
        and os_rel.get("VERSION_CODENAME") == cfg.project.target_os_codename
    )

    if not check_only:
        if ctx.geteuid() != 0:
            raise LabError("preflight requires root privileges (run with sudo)")
        if not os_ok:
            raise LabError(
                f"OS safety gate refused host mutation: expected "
                f"{cfg.project.target_os_id}/{cfg.project.target_os_codename}, "
                f"got {os_rel.get('ID', 'unknown')}/{os_rel.get('VERSION_CODENAME', 'unknown')}"
            )
        for slice_name in cfg.cpu.systemd_confined_slices:
            res = ctx.run_cmd(
                [
                    "systemctl",
                    "set-property",
                    "--runtime",
                    slice_name,
                    f"AllowedCPUs={cfg.cpu.housekeeping_cpus}",
                ]
            )
            if res.returncode != 0:
                raise LabError(
                    f"Failed to confine {slice_name}: {res.stderr.strip() or res.stdout.strip()}"
                )
        cpupower_res = ctx.run_cmd(
            ["cpupower", "frequency-set", "-g", cfg.cpu.expected_governor]
        )
        if cpupower_res.returncode != 0:
            raise LabError(
                f"cpupower frequency-set failed: "
                f"{cpupower_res.stderr.strip() or cpupower_res.stdout.strip()}"
            )
        try:
            _write_boost_file(ctx.sys_root, cfg.cpu.expected_boost)
        except LabError as exc:
            sys.stderr.write(f"WARNING: {exc}\n")

    release = ctx.kernel_release()
    kcfg = read_kernel_config(ctx.boot_root, ctx.proc_root, release)

    sched_core_val = kcfg.get("CONFIG_SCHED_CORE")
    sched_core_ok = sched_core_val == cfg.project.expected_config_sched_core

    hz_raw = kcfg.get("CONFIG_HZ")
    try:
        hz_val = int(hz_raw) if hz_raw is not None else None
    except ValueError:
        hz_val = None
    hz_ok = hz_val == cfg.project.expected_config_hz

    base_slice_path = ctx.sys_root / "kernel" / "debug" / "sched" / "base_slice_ns"
    base_slice_ns: int | None = None
    if base_slice_path.is_file():
        try:
            parsed_slice = int(base_slice_path.read_text(encoding="utf-8").strip())
            if parsed_slice > 0:
                base_slice_ns = parsed_slice
        except ValueError:
            base_slice_ns = None
    base_slice_ok = base_slice_ns is not None

    cpuinfo_path = ctx.proc_root / "cpuinfo"
    cpuinfo_text = (
        cpuinfo_path.read_text(encoding="utf-8", errors="replace")
        if cpuinfo_path.is_file()
        else ""
    )
    cpu_identity: dict[str, Any] = dict(parse_cpuinfo_identity(cpuinfo_text))
    cpu_base_dir = ctx.sys_root / "devices" / "system" / "cpu"
    for freq_name in ("base_frequency", "scaling_max_freq", "cpuinfo_max_freq"):
        freq_path = cpu_base_dir / "cpu0" / "cpufreq" / freq_name
        if freq_path.is_file():
            try:
                khz = int(freq_path.read_text(encoding="utf-8").strip())
                if khz > 0:
                    cpu_identity["tsc_freq_ghz"] = round(khz / 1_000_000.0, 6)
                    break
            except ValueError:
                pass
    rdpru_ok = False
    for line in cpuinfo_text.splitlines():
        if line.lower().startswith("flags"):
            tokens = line.split(":", 1)[1].split() if ":" in line else []
            if "rdpru" in tokens:
                rdpru_ok = True
                break

    kvm_ok = (ctx.dev_root / "kvm").exists()

    swap_actual = ""
    swap_ok = False
    for swapon_cmd in (
        ["swapon", "--show", "--noheadings"],
        ["/usr/sbin/swapon", "--show", "--noheadings"],
    ):
        try:
            swapon_res = ctx.run_cmd(swapon_cmd)
            swap_actual = swapon_res.stdout.strip()
            swap_ok = swapon_res.returncode == 0 and swap_actual == ""
            break
        except FileNotFoundError:
            continue
    else:
        swaps_path = ctx.proc_root / "swaps"
        if swaps_path.is_file():
            swap_lines = [
                ln.strip()
                for ln in swaps_path.read_text(encoding="utf-8", errors="replace").splitlines()[1:]
                if ln.strip()
            ]
            swap_actual = "\n".join(swap_lines)
            swap_ok = len(swap_lines) == 0

    boost_path = ctx.sys_root / "devices" / "system" / "cpu" / "cpufreq" / "boost"
    boost_val: int | None = None
    if boost_path.is_file():
        try:
            boost_val = int(boost_path.read_text(encoding="utf-8").strip())
        except ValueError:
            boost_val = None
    boost_ok = boost_val == cfg.cpu.expected_boost

    driver_files = sorted(cpu_base_dir.glob("cpu[0-9]*/cpufreq/scaling_driver"))
    drivers: dict[str, str] = {}
    for df in driver_files:
        drivers[df.parent.parent.name] = df.read_text(encoding="utf-8").strip()
    driver_ok = bool(drivers) and all(
        d == cfg.cpu.expected_scaling_driver for d in drivers.values()
    )

    gov_files = sorted(cpu_base_dir.glob("cpu[0-9]*/cpufreq/scaling_governor"))
    governors: dict[str, str] = {}
    for gf in gov_files:
        cpu_name = gf.parent.parent.name
        governors[cpu_name] = gf.read_text(encoding="utf-8").strip()
    governor_ok = bool(governors) and all(
        g == cfg.cpu.expected_governor for g in governors.values()
    )

    cmdline_path = ctx.proc_root / "cmdline"
    cmdline_text = (
        cmdline_path.read_text(encoding="utf-8", errors="replace").strip()
        if cmdline_path.is_file()
        else ""
    )
    cmdline_tokens = cmdline_text.split()
    missing_required = [
        req for req in cfg.grub.required_cmdline_tokens if req not in cmdline_tokens
    ]
    required_cmdline_ok = cmdline_path.is_file() and len(missing_required) == 0
    matched_forbidden = [
        tok
        for tok in cmdline_tokens
        if any(tok.startswith(forb) for forb in cfg.grub.forbidden_cmdline_tokens)
    ]
    no_isolcpus_ok = cmdline_path.is_file() and len(matched_forbidden) == 0

    smt_actual: dict[str, str | None] = {}
    smt_ok = True
    for cpu_key, expected_spec in cfg.cpu.expected_smt_siblings.items():
        sib_path = cpu_base_dir / cpu_key / "topology" / "thread_siblings_list"
        if not sib_path.is_file():
            smt_actual[cpu_key] = None
            smt_ok = False
            continue
        actual_spec = sib_path.read_text(encoding="utf-8").strip()
        smt_actual[cpu_key] = actual_spec
        try:
            if parse_cpu_list(actual_spec) != parse_cpu_list(expected_spec):
                smt_ok = False
        except ValueError:
            smt_ok = False

    same_l3_raw = {
        str(c): read_l3_shared_cpu_list(ctx.sys_root, c)
        for c in cfg.cpu.l3_same_domain_cpus
    }
    diff_l3_raw = read_l3_shared_cpu_list(ctx.sys_root, cfg.cpu.l3_different_domain_cpu)
    l3_ok = False
    if all(v is not None for v in same_l3_raw.values()) and diff_l3_raw is not None:
        try:
            same_sets = [parse_cpu_list(v) for v in same_l3_raw.values() if v is not None]
            diff_set = parse_cpu_list(diff_l3_raw)
            if same_sets and all(s == same_sets[0] for s in same_sets):
                l3_ok = bool(same_sets[0]) and bool(diff_set) and same_sets[0] != diff_set
        except ValueError:
            l3_ok = False

    expected_hk_set = parse_cpu_list(cfg.cpu.housekeeping_cpus)
    slice_actual: dict[str, str] = {}
    slices_ok = True
    for slice_name in cfg.cpu.systemd_confined_slices:
        show_res = ctx.run_cmd(
            ["systemctl", "show", "-p", "AllowedCPUs", "--value", slice_name]
        )
        val = show_res.stdout.strip()
        slice_actual[slice_name] = val
        try:
            if show_res.returncode != 0 or parse_cpu_list(val) != expected_hk_set:
                slices_ok = False
        except ValueError:
            slices_ok = False

    checks: dict[str, dict[str, Any]] = {
        "os_release": {
            "passed": os_ok,
            "expected": {
                "ID": cfg.project.target_os_id,
                "VERSION_CODENAME": cfg.project.target_os_codename,
            },
            "actual": {
                "ID": os_rel.get("ID"),
                "VERSION_CODENAME": os_rel.get("VERSION_CODENAME"),
                "VERSION_ID": os_rel.get("VERSION_ID"),
            },
        },
        "config_sched_core": {
            "passed": sched_core_ok,
            "expected": cfg.project.expected_config_sched_core,
            "actual": sched_core_val,
        },
        "config_hz": {
            "passed": hz_ok,
            "expected": cfg.project.expected_config_hz,
            "actual": hz_val,
        },
        "base_slice_ns": {
            "passed": base_slice_ok,
            "path": str(base_slice_path),
            "actual": base_slice_ns,
            **(
                {"note": "debugfs requires root (run preflight --check-only with sudo)"}
                if not base_slice_ok and ctx.geteuid() != 0
                else {}
            ),
        },
        "cpu_flag_rdpru": {
            "passed": rdpru_ok,
        },
        "dev_kvm_present": {
            "passed": kvm_ok,
            "path": str(ctx.dev_root / "kvm"),
        },
        "swap_disabled": {
            "passed": swap_ok,
            "actual": swap_actual,
        },
        "boost_disabled": {
            "passed": boost_ok,
            "expected": cfg.cpu.expected_boost,
            "actual": boost_val,
        },
        "scaling_driver": {
            "passed": driver_ok,
            "expected": cfg.cpu.expected_scaling_driver,
            "cpu_count": len(drivers),
            "unique_drivers": sorted(set(drivers.values())),
        },
        "governor_performance": {
            "passed": governor_ok,
            "expected": cfg.cpu.expected_governor,
            "cpu_count": len(governors),
            "unique_governors": sorted(set(governors.values())),
        },
        "required_cmdline_flags": {
            "passed": required_cmdline_ok,
            "expected": list(cfg.grub.required_cmdline_tokens),
            "missing": missing_required,
            "cmdline": cmdline_text,
        },
        "no_isolcpus": {
            "passed": no_isolcpus_ok,
            "cmdline": cmdline_text,
            "forbidden_matches": matched_forbidden,
        },
        "smt_siblings": {
            "passed": smt_ok,
            "expected": cfg.cpu.expected_smt_siblings,
            "actual": smt_actual,
        },
        "l3_cache_domains": {
            "passed": l3_ok,
            "same_domain": same_l3_raw,
            "different_domain": {
                str(cfg.cpu.l3_different_domain_cpu): diff_l3_raw,
            },
        },
        "systemd_slice_confinement": {
            "passed": slices_ok,
            "expected": cfg.cpu.housekeeping_cpus,
            "actual": slice_actual,
        },
    }

    all_passed = all(bool(item["passed"]) for item in checks.values())
    tool_versions = {
        "uname_a": _probe_tool_version(["uname", "-a"], ctx),
        "kernel_release": release,
        "qemu_system_x86_64": _probe_tool_version(
            ["qemu-system-x86_64", "--version"], ctx
        ),
        "gcc": _probe_tool_version(["gcc", "--version"], ctx),
        "objdump": _probe_tool_version(["objdump", "--version"], ctx),
        "ldd": _probe_tool_version(["ldd", "--version"], ctx),
        "trace_cmd": _probe_trace_cmd_version(ctx),
        "perf": _probe_tool_version(["perf", "--version"], ctx),
        "python3": _probe_tool_version(["python3", "--version"], ctx),
    }

    audit = {
        "generated_at_utc": utc_now_iso(),
        "git_commit": get_git_revision(ctx.repo_root, ctx.run_cmd),
        "check_only": check_only,
        "all_checks_passed": all_passed,
        "hardware_identity": cpu_identity,
        "checks": checks,
        "tool_versions": tool_versions,
    }
    audit_path = ctx.repo_root / cfg.paths.environment_audit
    try:
        write_json(audit_path, audit)
        if os.geteuid() == 0 and ctx.geteuid() == 0:
            suid = os.environ.get("SUDO_UID")
            sgid = os.environ.get("SUDO_GID")
            if suid and sgid:
                try:
                    uid_i, gid_i = int(suid), int(sgid)
                    os.chown(audit_path.parent, uid_i, gid_i)
                    os.chown(audit_path, uid_i, gid_i)
                except OSError:
                    pass
    except PermissionError as exc:
        if not check_only:
            raise LabError(f"Cannot write {audit_path}: {exc}") from exc
        sys.stderr.write(f"WARNING: Cannot update {audit_path} in --check-only mode: {exc}\n")
    return audit


def build_debvm_command(
    cfg: LabConfig,
    pubkey_path: Path,
    base_image_path: Path,
) -> list[str]:
    """Construct the debvm-create command (strictly using -z <size>, never -s)."""
    cmd = [
        "debvm-create",
        "-r",
        cfg.vm.release,
        "-z",
        cfg.vm.disk_size,
        "-k",
        str(pubkey_path),
        "-o",
        str(base_image_path),
    ]
    if cfg.vm.guest_packages:
        pkgs = ",".join(cfg.vm.guest_packages)
        cmd.extend(["--", f"--include={pkgs}"])
    return cmd


def _ensure_ssh_keypair(priv_key: Path, ctx: SystemContext) -> Path:
    pub_key = Path(f"{priv_key}.pub")
    if priv_key.is_file() and pub_key.is_file():
        return pub_key
    priv_key.parent.mkdir(parents=True, exist_ok=True)
    res = ctx.run_cmd(
        [
            "ssh-keygen",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            "coresched-auditor",
            "-f",
            str(priv_key),
        ]
    )
    if res.returncode != 0 or not pub_key.is_file():
        raise LabError(
            f"ssh-keygen failed: {res.stderr.strip() or res.stdout.strip()}"
        )
    return pub_key


def _create_cow_overlay(
    base_image: Path,
    overlay_path: Path,
    ctx: SystemContext,
) -> str:
    if overlay_path.exists():
        overlay_path.unlink()
    overlay_path.parent.mkdir(parents=True, exist_ok=True)
    rel_backing = os.path.relpath(base_image, overlay_path.parent)
    res = ctx.run_cmd(
        [
            "qemu-img",
            "create",
            "-f",
            "qcow2",
            "-F",
            "raw",
            "-b",
            rel_backing,
            str(overlay_path),
        ]
    )
    if res.returncode != 0:
        raise LabError(
            f"qemu-img create failed for {overlay_path}: "
            f"{res.stderr.strip() or res.stdout.strip()}"
        )
    return rel_backing


def _read_pid(pidfile: Path) -> int | None:
    if not pidfile.is_file():
        return None
    try:
        return int(pidfile.read_text(encoding="utf-8").strip())
    except ValueError:
        return None


def _is_vm_running(guest: GuestSpec, repo_root: Path, ctx: SystemContext) -> int | None:
    pid = _read_pid(repo_root / guest.pidfile)
    if pid is not None and ctx.pid_alive(pid):
        return pid
    return None


def _ensure_no_running_vms(cfg: LabConfig, ctx: SystemContext) -> None:
    for guest in cfg.vm.guests.values():
        pid = _is_vm_running(guest, ctx.repo_root, ctx)
        if pid is not None:
            raise LabError(
                f"VM '{guest.name}' is currently running (PID {pid}); run stop first."
            )


def _artifact_record(path: Path, repo_root: Path) -> dict[str, Any]:
    return {
        "path": str(path.relative_to(repo_root)),
        "sha256": sha256_file(path),
        "size_bytes": path.stat().st_size,
    }


def _copy_boot_artifact(src_path: Path, dst_path: Path, ctx: SystemContext) -> None:
    """Copy a kernel/initrd artifact out of a mounted guest rootfs, with sudo fallback."""
    if dst_path.exists():
        os.chmod(dst_path, 0o644)
        dst_path.unlink()
    try:
        shutil.copyfile(src_path, dst_path)
        os.chmod(dst_path, 0o644)
    except PermissionError as exc:
        if ctx.geteuid() == 0:
            raise LabError(f"Failed to copy {src_path} to {dst_path}: {exc}") from exc
        owner = f"{ctx.geteuid()}:{os.getgid()}"
        for cmd in (
            ["sudo", "cp", str(src_path), str(dst_path)],
            ["sudo", "chown", owner, str(dst_path)],
            ["sudo", "chmod", "0644", str(dst_path)],
        ):
            res = ctx.run_cmd(cmd)
            if res.returncode != 0:
                raise LabError(
                    f"Command {' '.join(cmd)} failed: "
                    f"{res.stderr.strip() or res.stdout.strip()}"
                ) from exc


def run_build_vms(
    cfg: LabConfig,
    ctx: SystemContext,
    *,
    reset_overlays: bool = False,
    force_base: bool = False,
) -> dict[str, Any]:
    """Build frozen Debian Trixie base image and/or fresh QCOW2 CoW overlays."""
    _ensure_no_running_vms(cfg, ctx)

    for rel_dir in (
        cfg.paths.vms_dir,
        cfg.paths.boot_dir,
        cfg.paths.run_dir,
        cfg.paths.logs_dir,
        cfg.paths.manifests_dir,
    ):
        (ctx.repo_root / rel_dir).mkdir(parents=True, exist_ok=True)

    base_image = ctx.repo_root / cfg.paths.base_image
    kernel_dst = ctx.repo_root / cfg.paths.kernel
    initrd_dst = ctx.repo_root / cfg.paths.initrd
    guest_lock_path = ctx.repo_root / cfg.paths.guest_dpkg_lock
    manifest_path = ctx.repo_root / cfg.paths.vm_manifest

    guest_os_meta: dict[str, Any] = {}
    kernel_src_name: str | None = None
    initrd_src_name: str | None = None

    if reset_overlays:
        for req in (base_image, kernel_dst, initrd_dst):
            if not req.is_file():
                raise LabError(
                    f"Required base artifact missing for --reset-overlays: {req}"
                )
        if manifest_path.is_file():
            prev = json.loads(manifest_path.read_text(encoding="utf-8"))
            guest_os_meta = prev.get("guest_os", {})
            kernel_src_name = prev.get("artifacts", {}).get("kernel", {}).get("source_name")
            initrd_src_name = prev.get("artifacts", {}).get("initrd", {}).get("source_name")
    else:
        if base_image.exists():
            if not force_base:
                raise LabError(
                    f"Base image already exists at {base_image}. "
                    "Use --reset-overlays to recreate overlays or --force-base to rebuild."
                )
            os.chmod(base_image, 0o644)
            base_image.unlink()

        priv_key = resolve_ssh_key_path(cfg)
        pub_key = _ensure_ssh_keypair(priv_key, ctx)

        debvm_cmd = build_debvm_command(cfg, pub_key, base_image)
        debvm_res = ctx.run_cmd(debvm_cmd)
        if debvm_res.returncode != 0 or not base_image.is_file():
            raise LabError(
                f"debvm-create failed: {debvm_res.stderr.strip() or debvm_res.stdout.strip()}"
            )

        use_sudo = ctx.geteuid() != 0
        mount_prefix = ["sudo"] if use_sudo else []

        mnt_dir = Path(tempfile.mkdtemp(prefix="squip_mnt_"))
        mounted = False
        umount_ok = True
        try:
            mnt_res = ctx.run_cmd(
                [*mount_prefix, "mount", "-o", "loop,ro", str(base_image), str(mnt_dir)]
            )
            if mnt_res.returncode != 0:
                raise LabError(
                    f"Failed to mount {base_image}: "
                    f"{mnt_res.stderr.strip() or mnt_res.stdout.strip()}"
                )
            mounted = True

            k_src, kernel_src_name = resolve_guest_boot_artifact(mnt_dir, "vmlinuz")
            i_src, initrd_src_name = resolve_guest_boot_artifact(mnt_dir, "initrd.img")
            _copy_boot_artifact(k_src, kernel_dst, ctx)
            _copy_boot_artifact(i_src, initrd_dst, ctx)

            deb_ver_file = mnt_dir / "etc" / "debian_version"
            guest_os_rel = read_os_release(mnt_dir / "etc")
            guest_os_meta = {
                "debian_version": (
                    deb_ver_file.read_text(encoding="utf-8").strip()
                    if deb_ver_file.is_file()
                    else "unknown"
                ),
                "os_release": guest_os_rel,
            }

            dpkg_res = ctx.run_cmd(
                [
                    "dpkg-query",
                    f"--admindir={mnt_dir / 'var' / 'lib' / 'dpkg'}",
                    "-W",
                    "-f=${Package}\t${Version}\t${Architecture}\n",
                ]
            )
            if dpkg_res.returncode != 0:
                raise LabError(
                    f"Guest dpkg-query failed: "
                    f"{dpkg_res.stderr.strip() or dpkg_res.stdout.strip()}"
                )
            sorted_lines = sorted(
                line for line in dpkg_res.stdout.splitlines() if line.strip()
            )
            guest_lock_text = "\n".join(sorted_lines) + ("\n" if sorted_lines else "")
            guest_lock_path.write_text(guest_lock_text, encoding="utf-8")
            guest_lock_sha = sha256_file(guest_lock_path)
            sha_sidecar = Path(f"{guest_lock_path}.sha256")
            sha_sidecar.write_text(
                f"{guest_lock_sha}  {guest_lock_path.name}\n",
                encoding="utf-8",
            )
        finally:
            if mounted:
                umount_res = ctx.run_cmd([*mount_prefix, "umount", str(mnt_dir)])
                if umount_res.returncode != 0:
                    umount_ok = False
                    sys.stderr.write(
                        f"WARNING: umount {mnt_dir} failed: "
                        f"{umount_res.stderr.strip() or umount_res.stdout.strip()}\n"
                    )
            if not mounted or umount_ok:
                shutil.rmtree(mnt_dir, ignore_errors=True)

        os.chmod(base_image, 0o444)

    overlays_meta: dict[str, Any] = {}
    for key in ("victim_vm", "observer_vm"):
        guest = cfg.vm.guests[key]
        overlay_path = ctx.repo_root / guest.overlay
        rel_backing = _create_cow_overlay(base_image, overlay_path, ctx)
        overlays_meta[key] = {
            "path": guest.overlay,
            "backing_file": rel_backing,
            "ssh_port": guest.ssh_port,
            "sha256": sha256_file(overlay_path),
            "size_bytes": overlay_path.stat().st_size,
        }

    kernel_rec = _artifact_record(kernel_dst, ctx.repo_root)
    if kernel_src_name:
        kernel_rec["source_name"] = kernel_src_name
    initrd_rec = _artifact_record(initrd_dst, ctx.repo_root)
    if initrd_src_name:
        initrd_rec["source_name"] = initrd_src_name

    artifacts_meta: dict[str, Any] = {
        "base_image": _artifact_record(base_image, ctx.repo_root),
        "kernel": kernel_rec,
        "initrd": initrd_rec,
    }
    if guest_lock_path.is_file():
        artifacts_meta["guest_dpkg_lock"] = _artifact_record(
            guest_lock_path, ctx.repo_root
        )

    manifest = {
        "generated_at_utc": utc_now_iso(),
        "git_commit": get_git_revision(ctx.repo_root, ctx.run_cmd),
        "build_params": {
            "release": cfg.vm.release,
            "disk_size": cfg.vm.disk_size,
            "memory_mb": cfg.vm.memory_mb,
            "guest_packages": list(cfg.vm.guest_packages),
            "debvm_size_flag": "-z",
            "reset_overlays_only": reset_overlays,
        },
        "guest_os": guest_os_meta,
        "artifacts": artifacts_meta,
        "overlays": overlays_meta,
    }
    write_json(manifest_path, manifest)
    return manifest


def build_qemu_command(
    cfg: LabConfig,
    guest: GuestSpec,
    smp: int,
    repo_root: Path,
) -> list[str]:
    """Construct the direct qemu-system-x86_64 command for a guest."""
    return [
        "qemu-system-x86_64",
        "-enable-kvm",
        "-cpu",
        "host",
        "-smp",
        str(smp),
        "-m",
        str(cfg.vm.memory_mb),
        "-name",
        f"guest={guest.name},debug-threads=on",
        "-kernel",
        str(repo_root / cfg.paths.kernel),
        "-initrd",
        str(repo_root / cfg.paths.initrd),
        "-append",
        cfg.vm.kernel_append,
        "-drive",
        f"file={repo_root / guest.overlay},format=qcow2,if=virtio",
        "-nic",
        f"user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:{guest.ssh_port}-:22",
        "-display",
        "none",
        "-daemonize",
        "-pidfile",
        str(repo_root / guest.pidfile),
        "-serial",
        f"file:{repo_root / guest.serial_log}",
        "-monitor",
        f"unix:{repo_root / guest.monitor_sock},server,nowait",
    ]


def wrap_qemu_launch_command(
    qemu_cmd: list[str],
    cfg: LabConfig,
    needed_cpus: set[int],
    ctx: SystemContext,
) -> tuple[list[str], str | None]:
    """Escape a confined cgroup v2 slice (e.g. user.slice) via systemd-run --scope.

    After `make preflight` restricts user.slice to housekeeping CPUs, QEMU must
    run inside a top-level experimental slice so `taskset -pc` can pin vCPU
    threads to CPUs 7, 23, 6, or 8 without hitting cgroup cpuset EINVAL.
    """
    current_allowed = read_self_cpus_allowed(ctx.proc_root)
    if current_allowed is None or needed_cpus.issubset(current_allowed):
        return (qemu_cmd, None)

    slice_name = cfg.cpu.experimental_slice
    if ctx.geteuid() == 0:
        return (
            [
                "systemd-run",
                "--quiet",
                "--scope",
                f"--slice={slice_name}",
                "--same-dir",
                "--",
                *qemu_cmd,
            ],
            slice_name,
        )

    uid = ctx.geteuid()
    gid = os.getgid()
    return (
        [
            "sudo",
            "systemd-run",
            "--quiet",
            "--scope",
            f"--slice={slice_name}",
            "--same-dir",
            "--",
            "setpriv",
            f"--reuid={uid}",
            f"--regid={gid}",
            "--init-groups",
            "--reset-env",
            "--",
            *qemu_cmd,
        ],
        slice_name,
    )


def _pin_thread(tid: int, target_cpus: str, ctx: SystemContext) -> None:
    res = ctx.run_cmd(["taskset", "-pc", target_cpus, str(tid)])
    if res.returncode == 0:
        return
    if ctx.geteuid() != 0:
        sudo_res = ctx.run_cmd(["sudo", "taskset", "-pc", target_cpus, str(tid)])
        if sudo_res.returncode == 0:
            return
        err = sudo_res.stderr.strip() or sudo_res.stdout.strip()
        raise LabError(f"sudo taskset -pc {target_cpus} {tid} failed: {err}")
    err = res.stderr.strip() or res.stdout.strip()
    raise LabError(f"taskset -pc {target_cpus} {tid} failed: {err}")


def _inspect_proc_threads(pid: int, ctx: SystemContext) -> list[dict[str, Any]]:
    task_dir = ctx.proc_root / str(pid) / "task"
    if not task_dir.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    tid_dirs = sorted(
        (d for d in task_dir.iterdir() if d.is_dir() and d.name.isdigit()),
        key=lambda d: int(d.name),
    )
    for tid_dir in tid_dirs:
        comm_file = tid_dir / "comm"
        status_file = tid_dir / "status"
        stat_file = tid_dir / "stat"
        if not comm_file.is_file():
            continue
        comm = comm_file.read_text(encoding="utf-8", errors="replace").strip()
        cpus_allowed = (
            parse_status_cpus_allowed(
                status_file.read_text(encoding="utf-8", errors="replace")
            )
            if status_file.is_file()
            else None
        )
        psr = (
            parse_proc_stat_psr(stat_file.read_text(encoding="utf-8", errors="replace"))
            if stat_file.is_file()
            else None
        )
        entries.append(
            {
                "tid": int(tid_dir.name),
                "comm": comm,
                "cpus_allowed": cpus_allowed,
                "psr": psr,
            }
        )
    return entries


def _wait_for_qemu_threads(
    pidfile: Path,
    smp: int,
    ctx: SystemContext,
    timeout_s: float = 15.0,
) -> tuple[int, list[dict[str, Any]]]:
    expected_vcpus = {f"CPU {i}/KVM" for i in range(smp)}
    deadline = ctx.monotonic() + timeout_s
    while True:
        pid = _read_pid(pidfile)
        if pid is not None and ctx.pid_alive(pid):
            threads = _inspect_proc_threads(pid, ctx)
            comms = {t["comm"] for t in threads}
            if expected_vcpus.issubset(comms):
                return pid, threads
        if ctx.monotonic() >= deadline:
            raise LabError(
                f"Timed out waiting for QEMU PID/vCPU threads ({sorted(expected_vcpus)}) at {pidfile}"
            )
        ctx.sleep(0.2)


def _ssh_base_args(cfg: LabConfig, port: int, key_path: Path) -> list[str]:
    return [
        "ssh",
        "-i",
        str(key_path),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "ConnectTimeout=3",
        "-p",
        str(port),
        f"{cfg.vm.ssh_user}@127.0.0.1",
    ]


def _wait_for_guest_ssh_and_timer(
    cfg: LabConfig,
    guest: GuestSpec,
    key_path: Path,
    ctx: SystemContext,
) -> tuple[bool, str]:
    deadline = ctx.monotonic() + cfg.vm.ssh_ready_timeout_s
    base_ssh = _ssh_base_args(cfg, guest.ssh_port, key_path)
    while True:
        if ctx.tcp_probe("127.0.0.1", guest.ssh_port, 1.0):
            ping_res = ctx.run_cmd([*base_ssh, "true"])
            if ping_res.returncode == 0:
                break
        if ctx.monotonic() >= deadline:
            raise LabError(
                f"Timed out waiting for SSH on {guest.name} (127.0.0.1:{guest.ssh_port})"
            )
        ctx.sleep(cfg.vm.ssh_poll_interval_s)

    rdpru_res = ctx.run_cmd([*base_ssh, "grep", "-qw", "rdpru", "/proc/cpuinfo"])
    if rdpru_res.returncode == 0:
        return True, "rdpru"
    tsc_res = ctx.run_cmd([*base_ssh, "grep", "-qw", "tsc", "/proc/cpuinfo"])
    if tsc_res.returncode == 0:
        sys.stderr.write(
            f"INFO: Guest '{guest.name}' masks 'rdpru' (upstream KVM INTERCEPT_RDPRU -> #UD); "
            "verified 'tsc' fallback for squip_probe --timer auto.\n"
        )
        return False, "rdtsc"
    raise LabError(
        f"Guest '{guest.name}' /proc/cpuinfo advertises neither 'rdpru' nor 'tsc'"
    )


def _stop_single_vm(cfg: LabConfig, guest: GuestSpec, ctx: SystemContext) -> dict[str, Any]:
    pidfile = ctx.repo_root / guest.pidfile
    sock_path = ctx.repo_root / guest.monitor_sock
    pid = _read_pid(pidfile)
    method = "not_running"

    if pid is not None and ctx.pid_alive(pid):
        if sock_path.exists():
            try:
                ctx.send_monitor_cmd(sock_path, "system_powerdown", 2.0)
                method = "acpi_powerdown"
            except OSError:
                method = "sigterm"
        else:
            method = "sigterm"

        if method == "acpi_powerdown":
            deadline = ctx.monotonic() + cfg.vm.stop_timeout_s
            while ctx.pid_alive(pid) and ctx.monotonic() < deadline:
                ctx.sleep(0.25)

        if ctx.pid_alive(pid):
            method = "sigterm"
            try:
                ctx.kill_pid(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = ctx.monotonic() + 5.0
            while ctx.pid_alive(pid) and ctx.monotonic() < deadline:
                ctx.sleep(0.2)

        if ctx.pid_alive(pid):
            method = "sigkill"
            try:
                ctx.kill_pid(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    for stale in (pidfile, sock_path):
        if stale.exists() or stale.is_symlink():
            stale.unlink()

    return {"name": guest.name, "pid": pid, "method": method}


def run_start(
    cfg: LabConfig,
    ctx: SystemContext,
    *,
    topology: str,
    smp: int,
) -> dict[str, Any]:
    """Start both VMs, pin vCPU and housekeeping threads, and verify SSH + guest timer."""
    if topology not in cfg.cpu.observer_presets:
        raise LabError(
            f"Invalid topology '{topology}'; expected one of {sorted(cfg.cpu.observer_presets)}"
        )
    if smp not in cfg.vm.allowed_smp:
        raise LabError(
            f"Invalid SMP '{smp}'; expected one of {list(cfg.vm.allowed_smp)}"
        )
    _ensure_no_running_vms(cfg, ctx)

    for req_rel in (cfg.paths.base_image, cfg.paths.kernel, cfg.paths.initrd):
        req_path = ctx.repo_root / req_rel
        if not req_path.is_file():
            raise LabError(f"Missing required VM artifact: {req_path}")
    for guest in cfg.vm.guests.values():
        overlay_path = ctx.repo_root / guest.overlay
        if not overlay_path.is_file():
            raise LabError(f"Missing QCOW2 overlay for {guest.name}: {overlay_path}")

    for rel_dir in (cfg.paths.run_dir, cfg.paths.logs_dir, cfg.paths.manifests_dir):
        (ctx.repo_root / rel_dir).mkdir(parents=True, exist_ok=True)

    cpu_assignments: dict[str, tuple[int, int | None]] = {
        "victim_vm": (
            cfg.cpu.victim_primary,
            cfg.cpu.victim_aux if smp == 2 else None,
        ),
        "observer_vm": (
            cfg.cpu.observer_presets[topology],
            cfg.cpu.observer_aux if smp == 2 else None,
        ),
    }

    ssh_key = resolve_ssh_key_path(cfg)
    started_keys: list[str] = []
    guest_records: dict[str, Any] = {}

    try:
        for key in ("victim_vm", "observer_vm"):
            guest = cfg.vm.guests[key]
            for stale in (
                ctx.repo_root / guest.pidfile,
                ctx.repo_root / guest.monitor_sock,
            ):
                if stale.exists() or stale.is_symlink():
                    stale.unlink()

            qemu_cmd = build_qemu_command(cfg, guest, smp, ctx.repo_root)
            primary_cpu, aux_cpu = cpu_assignments[key]
            needed_cpus = (
                {primary_cpu}
                | ({aux_cpu} if aux_cpu is not None else set())
                | parse_cpu_list(cfg.cpu.housekeeping_cpus)
            )
            launch_cmd, launch_slice = wrap_qemu_launch_command(
                qemu_cmd, cfg, needed_cpus, ctx
            )
            res = ctx.run_cmd(launch_cmd)
            if res.returncode != 0:
                raise LabError(
                    f"Failed to start {guest.name}: "
                    f"{res.stderr.strip() or res.stdout.strip()}"
                )
            started_keys.append(key)

            pid, threads = _wait_for_qemu_threads(
                ctx.repo_root / guest.pidfile, smp, ctx
            )
            pinned_threads: list[dict[str, Any]] = []
            for th in threads:
                role, target_cpus = classify_qemu_thread(
                    th["comm"], primary_cpu, aux_cpu, cfg.cpu.housekeeping_cpus
                )
                try:
                    _pin_thread(th["tid"], target_cpus, ctx)
                except LabError:
                    if role == "housekeeping" and th["tid"] != pid and not (ctx.proc_root / str(pid) / "task" / str(th["tid"])).exists():
                        continue
                    raise
                pinned_threads.append(
                    {
                        "tid": th["tid"],
                        "comm": th["comm"],
                        "role": role,
                        "target_cpus": target_cpus,
                    }
                )

            refreshed = {
                item["tid"]: item for item in _inspect_proc_threads(pid, ctx)
            }
            surviving_threads: list[dict[str, Any]] = []
            for entry in pinned_threads:
                live = refreshed.get(entry["tid"])
                if live is None and entry["role"] == "housekeeping" and entry["tid"] != pid:
                    continue
                verified = (live or {}).get("cpus_allowed")
                if verified is None or parse_cpu_list(verified) != parse_cpu_list(
                    entry["target_cpus"]
                ):
                    raise LabError(
                        f"Affinity verification mismatch for {guest.name} TID {entry['tid']} "
                        f"({entry['comm']}): expected {entry['target_cpus']}, got {verified}"
                    )
                entry["verified_cpus_allowed"] = verified
                entry["psr"] = (live or {}).get("psr")
                surviving_threads.append(entry)
            pinned_threads = surviving_threads

            rdpru_verified, guest_timer_source = _wait_for_guest_ssh_and_timer(
                cfg, guest, ssh_key, ctx
            )
            guest_records[key] = {
                "name": guest.name,
                "pid": pid,
                "ssh_port": guest.ssh_port,
                "systemd_slice": launch_slice,
                "primary_cpu": primary_cpu,
                "aux_cpu": aux_cpu,
                "guest_rdpru_verified": rdpru_verified,
                "guest_timer_source": guest_timer_source,
                "threads": pinned_threads,
            }
    except Exception:
        for key in reversed(started_keys):
            _stop_single_vm(cfg, cfg.vm.guests[key], ctx)
        raise

    affinity_map = {
        "generated_at_utc": utc_now_iso(),
        "git_commit": get_git_revision(ctx.repo_root, ctx.run_cmd),
        "topology": topology,
        "smp": smp,
        "housekeeping_cpus": cfg.cpu.housekeeping_cpus,
        "guests": guest_records,
    }
    write_json(ctx.repo_root / cfg.paths.vcpu_affinity_map, affinity_map)
    return affinity_map


def run_stop(cfg: LabConfig, ctx: SystemContext) -> list[dict[str, Any]]:
    """Gracefully stop both VMs and remove stale PID/socket files."""
    return [
        _stop_single_vm(cfg, cfg.vm.guests[key], ctx)
        for key in ("victim_vm", "observer_vm")
    ]


def run_status(cfg: LabConfig, ctx: SystemContext) -> dict[str, Any]:
    """Inspect live status, SSH port reachability, and thread affinity of both VMs."""
    guests_status: dict[str, Any] = {}
    for key in ("victim_vm", "observer_vm"):
        guest = cfg.vm.guests[key]
        pid = _is_vm_running(guest, ctx.repo_root, ctx)
        running = pid is not None
        threads = _inspect_proc_threads(pid, ctx) if pid is not None else []
        ssh_reachable = (
            ctx.tcp_probe("127.0.0.1", guest.ssh_port, 1.0) if running else False
        )
        guests_status[key] = {
            "name": guest.name,
            "running": running,
            "pid": pid,
            "ssh_port": guest.ssh_port,
            "ssh_reachable": ssh_reachable,
            "threads": threads,
        }
    return {"guests": guests_status}


def build_arg_parser(cfg: LabConfig | None = None) -> argparse.ArgumentParser:
    """Create the CLI argument parser with all subcommands."""
    default_topo = cfg.vm.default_topology if cfg else "smt"
    default_smp = cfg.vm.default_smp if cfg else 1
    topo_choices = sorted(cfg.cpu.observer_presets) if cfg else ["cross_ccx", "same_l3", "smt"]
    smp_choices = list(cfg.vm.allowed_smp) if cfg else [1, 2]

    parser = argparse.ArgumentParser(
        prog="labctl.py",
        description="Module 0 Lab-as-Code controller for headless Debian 13.8.0 & KVM/QEMU.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to lab.toml (default: <repo_root>/env/lab.toml).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pre = sub.add_parser(
        "preflight",
        help="Confine systemd slices, set governor/boost, and emit environment_audit.json.",
    )
    p_pre.add_argument(
        "--check-only",
        action="store_true",
        help="Verify host invariants without mutating slices, governor, or boost (run with sudo to read debugfs base_slice_ns).",
    )

    p_bld = sub.add_parser(
        "build-vms",
        help="Build read-only Debian Trixie base image and CoW QCOW2 overlays.",
    )
    p_bld.add_argument(
        "--reset-overlays",
        action="store_true",
        help="Recreate fresh CoW QCOW2 overlays without rebuilding base_trixie_guest.ext4.",
    )
    p_bld.add_argument(
        "--force-base",
        action="store_true",
        help="Overwrite an existing frozen base_trixie_guest.ext4 image.",
    )

    p_start = sub.add_parser(
        "start",
        help="Launch victim and observer VMs, pin vCPU/housekeeping threads, and check guest timer (rdpru/tsc).",
    )
    p_start.add_argument(
        "--topology",
        choices=topo_choices,
        default=default_topo,
        help=f"Observer CPU placement preset (default: {default_topo}).",
    )
    p_start.add_argument(
        "--smp",
        type=int,
        choices=smp_choices,
        default=default_smp,
        help=f"vCPU count per VM (default: {default_smp}).",
    )

    sub.add_parser(
        "stop",
        help="Shut down running VMs cleanly and remove stale PID/socket files.",
    )

    p_stat = sub.add_parser(
        "status",
        help="Report VM running state, SSH port reachability, and thread affinity.",
    )
    p_stat.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON status.",
    )
    return parser


def _print_preflight_summary(audit: dict[str, Any]) -> None:
    print(f"Preflight audit written (all_checks_passed={audit['all_checks_passed']}):")
    for name, details in audit["checks"].items():
        tag = "PASS" if details["passed"] else "FAIL"
        print(f"  [{tag}] {name}")


def _print_status_summary(status: dict[str, Any]) -> None:
    for key, info in status["guests"].items():
        state = f"RUNNING (pid={info['pid']})" if info["running"] else "STOPPED"
        print(
            f"{key} [{info['name']}]: {state} | "
            f"ssh=127.0.0.1:{info['ssh_port']} ({'up' if info['ssh_reachable'] else 'down'})"
        )
        for th in info["threads"]:
            print(
                f"  tid={th['tid']} comm={th['comm']!r} "
                f"allowed={th['cpus_allowed']} psr={th['psr']}"
            )


def main(argv: Sequence[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    prelim_parser = argparse.ArgumentParser(add_help=False)
    prelim_parser.add_argument("--config", type=Path, default=None)
    prelim_args, _ = prelim_parser.parse_known_args(argv)
    config_path = (prelim_args.config or (repo_root / DEFAULT_CONFIG_REL)).resolve()
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    try:
        if "-h" in raw_argv or "--help" in raw_argv:
            try:
                cfg = load_config(config_path) if config_path.is_file() else None
            except LabError:
                cfg = None
            build_arg_parser(cfg).parse_args(argv)
            return 0

        cfg = load_config(config_path)
        parser = build_arg_parser(cfg)
        args = parser.parse_args(argv)

        ctx = SystemContext(repo_root=repo_root)
        if args.command == "preflight":
            audit = run_preflight(cfg, ctx, check_only=args.check_only)
            _print_preflight_summary(audit)
            return 0 if audit["all_checks_passed"] else 1
        if args.command == "build-vms":
            manifest = run_build_vms(
                cfg,
                ctx,
                reset_overlays=args.reset_overlays,
                force_base=args.force_base,
            )
            print(f"VM manifest written: {ctx.repo_root / cfg.paths.vm_manifest}")
            print(f"Overlays ready: {', '.join(sorted(manifest['overlays']))}")
            return 0
        if args.command == "start":
            affinity = run_start(cfg, ctx, topology=args.topology, smp=args.smp)
            print(
                f"Started VMs (topology={affinity['topology']}, smp={affinity['smp']}); "
                f"affinity map written to {ctx.repo_root / cfg.paths.vcpu_affinity_map}"
            )
            return 0
        if args.command == "stop":
            results = run_stop(cfg, ctx)
            for item in results:
                print(f"Stopped {item['name']} (pid={item['pid']}, method={item['method']})")
            return 0
        if args.command == "status":
            status = run_status(cfg, ctx)
            if args.json:
                print(json.dumps(status, indent=2, sort_keys=True))
            else:
                _print_status_summary(status)
            return 0
    except LabError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
