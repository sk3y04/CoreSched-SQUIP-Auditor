#!/usr/bin/env python3
"""Mocked stdlib unittest suite for Module 0 (env/labctl.py & env/lab.toml)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "env"))

import labctl  # noqa: E402


def _make_stat_line(pid: int, comm: str, psr: int) -> str:
    """Build a synthetic 52-field /proc/<pid>/stat line with exact psr at field 39."""
    # Fields 3..52 (50 tokens after '(comm)'). Field 39 is index 36 in 0-based post-comm tokens.
    fields = ["S"] + ["0"] * 49
    fields[36] = str(psr)
    return f"{pid} ({comm}) " + " ".join(fields) + "\n"


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


class MockHostFixture:
    """Builds a complete mocked Debian 13.8.0 / Threadripper PRO 5955WX sys/proc tree."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.repo = root / "repo"
        self.proc = root / "proc"
        self.sys = root / "sys"
        self.boot = root / "boot"
        self.dev = root / "dev"
        self.etc = root / "etc"
        self.release = "6.12.117+deb13-amd64"

        for d in (self.repo / "env" / "manifests", self.proc, self.sys, self.boot, self.dev, self.etc):
            d.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "env" / "lab.toml", self.repo / "env" / "lab.toml")

        _write_text(
            self.etc / "os-release",
            'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n'
            'NAME="Debian GNU/Linux"\n'
            'VERSION_ID="13"\n'
            'VERSION="13 (trixie)"\n'
            'VERSION_CODENAME=trixie\n'
            "ID=debian\n",
        )
        _write_text(
            self.boot / f"config-{self.release}",
            "CONFIG_SCHED_CORE=y\nCONFIG_HZ=250\nCONFIG_HZ_250=y\n",
        )
        _write_text(self.sys / "kernel" / "debug" / "sched" / "base_slice_ns", "700000\n")
        _write_text(
            self.proc / "cpuinfo",
            "processor\t: 0\n"
            "cpu family\t: 25\n"
            "model\t\t: 8\n"
            "model name\t: AMD Ryzen Threadripper PRO 5955WX 16-Cores\n"
            "stepping\t: 2\n"
            "microcode\t: 0xa00820d\n"
            "flags\t\t: fpu vme de pse tsc msr pae mce cx8 rdpru avx2\n",
        )
        _write_text(
            self.proc / "self" / "status",
            "Name:\tpython3\nCpus_allowed_list:\t0-31\n",
        )
        _write_text(
            self.proc / "cmdline",
            "BOOT_IMAGE=/vmlinuz-6.12.117+deb13-amd64 root=UUID=abc ro quiet "
            "amd_pstate=disable irqaffinity=0-5,9-21\n",
        )
        (self.dev / "kvm").write_bytes(b"")

        _write_text(self.sys / "devices" / "system" / "cpu" / "cpufreq" / "boost", "1\n")
        _write_text(
            self.sys / "devices" / "system" / "cpu" / "cpu0" / "cpufreq" / "cpuinfo_max_freq",
            "4000000\n",
        )
        for cpu_id in (0, 6, 7, 8, 22, 23):
            _write_text(
                self.sys
                / "devices"
                / "system"
                / "cpu"
                / f"cpu{cpu_id}"
                / "cpufreq"
                / "scaling_governor",
                "schedutil\n",
            )
            _write_text(
                self.sys
                / "devices"
                / "system"
                / "cpu"
                / f"cpu{cpu_id}"
                / "cpufreq"
                / "scaling_driver",
                "acpi-cpufreq\n",
            )

        _write_text(
            self.sys / "devices" / "system" / "cpu" / "cpu7" / "topology" / "thread_siblings_list",
            "7,23\n",
        )
        _write_text(
            self.sys / "devices" / "system" / "cpu" / "cpu6" / "topology" / "thread_siblings_list",
            "6,22\n",
        )
        for cpu_id, l3_list in ((6, "0-7,16-23"), (7, "0-7,16-23"), (8, "8-15,24-31")):
            idx3 = self.sys / "devices" / "system" / "cpu" / f"cpu{cpu_id}" / "cache" / "index3"
            _write_text(idx3 / "level", "3\n")
            _write_text(idx3 / "shared_cpu_list", f"{l3_list}\n")

        self.commands: list[list[str]] = []
        self.slice_cpus: dict[str, str] = {
            "system.slice": "0-31",
            "user.slice": "0-31",
        }
        self.swapon_output = ""
        self.governor_value = "schedutil"

    def run_cmd(self, cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(list(cmd))
        if cmd[:3] == ["systemctl", "set-property", "--runtime"]:
            slice_name = cmd[3]
            allowed = cmd[4].split("=", 1)[1]
            self.slice_cpus[slice_name] = allowed
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:4] == ["systemctl", "show", "-p", "AllowedCPUs"]:
            slice_name = cmd[-1]
            # systemd formats comma lists with spaces when queried via systemctl show
            val = self.slice_cpus.get(slice_name, "").replace(",", " ")
            return subprocess.CompletedProcess(cmd, 0, val + "\n", "")
        if cmd[:3] == ["cpupower", "frequency-set", "-g"]:
            self.governor_value = cmd[3]
            for gf in (self.sys / "devices" / "system" / "cpu").glob(
                "cpu*/cpufreq/scaling_governor"
            ):
                gf.write_text(f"{self.governor_value}\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["swapon", "--show"]:
            return subprocess.CompletedProcess(cmd, 0, self.swapon_output, "")
        if cmd[:2] == ["uname", "-a"]:
            return subprocess.CompletedProcess(
                cmd, 0, f"Linux labhost {self.release} #1 SMP x86_64 GNU/Linux\n", ""
            )
        if cmd[:2] == ["qemu-system-x86_64", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "QEMU emulator version 10.0.0\n", "")
        if cmd[:2] == ["gcc", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "gcc (Debian 14.2.0) 14.2.0\n", "")
        if cmd[:2] == ["objdump", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "GNU objdump (GNU Binutils for Debian) 2.44\n", "")
        if cmd[:2] == ["ldd", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "ldd (Debian GLIBC 2.41-12) 2.41\n", "")
        if cmd[:2] == ["trace-cmd", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "trace-cmd version 3.3.1\n", "")
        if cmd[:2] == ["perf", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "perf version 6.12.117\n", "")
        if cmd[:2] == ["python3", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "Python 3.13.5\n", "")
        if "git" in cmd[0]:
            if "HEAD" in cmd:
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: bad revision 'HEAD'\n")
            if "--is-inside-work-tree" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "true\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def make_context(self, *, euid: int = 0) -> labctl.SystemContext:
        return labctl.SystemContext(
            repo_root=self.repo,
            proc_root=self.proc,
            sys_root=self.sys,
            boot_root=self.boot,
            dev_root=self.dev,
            etc_root=self.etc,
            uname_release=self.release,
            geteuid=lambda: euid,
            run_cmd=self.run_cmd,
            sleep=lambda _: None,
        )


class TestConfigParsing(unittest.TestCase):
    def test_load_real_lab_toml(self) -> None:
        cfg = labctl.load_config(REPO_ROOT / "env" / "lab.toml")
        self.assertEqual(cfg.project.target_os_id, "debian")
        self.assertEqual(cfg.project.target_os_codename, "trixie")
        self.assertEqual(cfg.project.expected_config_hz, 250)
        self.assertEqual(cfg.project.expected_config_sched_core, "y")
        self.assertEqual(
            cfg.grub.required_cmdline_tokens,
            ("amd_pstate=disable", "irqaffinity=0-5,9-21"),
        )
        self.assertEqual(cfg.grub.forbidden_cmdline_tokens, ("isolcpus=",))
        self.assertNotIn("isolcpus", cfg.grub.cmdline_linux_default)
        self.assertEqual(cfg.cpu.experimental_slice, "coresched-auditor.slice")
        self.assertEqual(cfg.cpu.expected_scaling_driver, "acpi-cpufreq")
        self.assertEqual(cfg.cpu.victim_primary, 7)
        self.assertEqual(cfg.cpu.victim_aux, 4)
        self.assertEqual(cfg.cpu.observer_aux, 5)
        self.assertEqual(
            cfg.cpu.observer_presets,
            {"smt": 23, "same_l3": 6, "cross_ccx": 8},
        )
        self.assertEqual(cfg.vm.disk_size, "2G")
        self.assertEqual(cfg.vm.memory_mb, 1024)
        self.assertEqual(cfg.vm.guests["victim_vm"].ssh_port, 2221)
        self.assertEqual(cfg.vm.guests["observer_vm"].ssh_port, 2222)
        self.assertEqual(cfg.paths.environment_audit, "env/manifests/environment_audit.json")

    def test_parse_cpu_list_comma_and_space(self) -> None:
        expected = {0, 1, 2, 3, 4, 5, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21}
        self.assertEqual(labctl.parse_cpu_list("0-5,9-21"), expected)
        self.assertEqual(labctl.parse_cpu_list("0-5 9-21"), expected)
        self.assertEqual(labctl.parse_cpu_list(""), set())
        with self.assertRaises(ValueError):
            labctl.parse_cpu_list("9-2")

    def test_invalid_config_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_toml = Path(tmp) / "bad.toml"
            bad_toml.write_text("[project]\nname = 'only'\n", encoding="utf-8")
            with self.assertRaises(labctl.LabError):
                labctl.load_config(bad_toml)


class TestGitRevisionFallback(unittest.TestCase):
    def test_short_sha_and_unavailable(self) -> None:
        def ok_git(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, "a1b2c3d\n", "")

        self.assertEqual(labctl.get_git_revision(Path("/tmp"), ok_git), "a1b2c3d")

        def no_git(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 128, "", "not a git repo")

        self.assertEqual(labctl.get_git_revision(Path("/tmp"), no_git), "unavailable")

    def test_unborn_branch_in_real_temp_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp) / "empty_repo"
            repo_dir.mkdir()
            init_res = subprocess.run(
                ["git", "init", "-b", "main", str(repo_dir)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(init_res.returncode, 0, init_res.stderr)
            self.assertEqual(labctl.get_git_revision(repo_dir), "unborn")


class TestPreflight(unittest.TestCase):
    def test_preflight_passes_on_valid_debian_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            audit = labctl.run_preflight(cfg, fx.make_context(euid=0))

            self.assertTrue(audit["all_checks_passed"])
            self.assertEqual(audit["git_commit"], "unborn")
            self.assertEqual(audit["checks"]["base_slice_ns"]["actual"], 700000)
            self.assertEqual(audit["hardware_identity"]["microcode"], "0xa00820d")
            self.assertEqual(audit["hardware_identity"]["stepping"], "2")
            self.assertEqual(audit["hardware_identity"]["tsc_freq_ghz"], 4.0)
            self.assertIn("Threadripper PRO 5955WX", audit["hardware_identity"]["model_name"])
            self.assertEqual(audit["tool_versions"]["kernel_release"], fx.release)
            self.assertIn("objdump", audit["tool_versions"]["objdump"])
            self.assertIn("GLIBC", audit["tool_versions"]["ldd"])
            self.assertEqual(
                (fx.sys / "devices" / "system" / "cpu" / "cpufreq" / "boost")
                .read_text(encoding="utf-8")
                .strip(),
                "0",
            )
            audit_file = fx.repo / cfg.paths.environment_audit
            self.assertTrue(audit_file.is_file())
            loaded = json.loads(audit_file.read_text(encoding="utf-8"))
            self.assertTrue(loaded["all_checks_passed"])

    def test_preflight_fails_when_isolcpus_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            _write_text(
                fx.proc / "cmdline",
                "BOOT_IMAGE=/vmlinuz quiet isolcpus=7,23 amd_pstate=disable\n",
            )
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            audit = labctl.run_preflight(cfg, fx.make_context(euid=0))
            self.assertFalse(audit["all_checks_passed"])
            self.assertFalse(audit["checks"]["no_isolcpus"]["passed"])
            self.assertEqual(
                audit["checks"]["no_isolcpus"]["forbidden_matches"], ["isolcpus=7,23"]
            )

    def test_preflight_prefers_base_freq_and_trace_cmd_help_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            cpufreq_dir = fx.sys / "devices" / "system" / "cpu" / "cpu0" / "cpufreq"
            _write_text(cpufreq_dir / "cpuinfo_max_freq", "4579269\n")
            _write_text(cpufreq_dir / "scaling_max_freq", "3992498\n")

            orig_run = fx.run_cmd

            def custom_run(cmd):
                if cmd[:2] == ["trace-cmd", "--version"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "trace-cmd: invalid option\n")
                if cmd[:2] == ["trace-cmd", "-h"]:
                    return subprocess.CompletedProcess(
                        cmd, 0, "\ntrace-cmd version 3.3.1 (not-a-git-repo)\n\nusage:\n", ""
                    )
                return orig_run(cmd)

            fx.run_cmd = custom_run
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            audit = labctl.run_preflight(cfg, fx.make_context(euid=0))
            self.assertEqual(audit["hardware_identity"]["tsc_freq_ghz"], 3.992498)
            self.assertEqual(
                audit["tool_versions"]["trace_cmd"],
                "trace-cmd version 3.3.1 (not-a-git-repo)",
            )

    def test_preflight_detects_individual_check_failures(self) -> None:
        failure_cases: list[tuple[str, object]] = [
            ("boost_disabled", lambda fx: _write_text(fx.sys / "devices/system/cpu/cpufreq/boost", "1\n")),
            (
                "scaling_driver",
                lambda fx: _write_text(
                    fx.sys / "devices/system/cpu/cpu7/cpufreq/scaling_driver", "amd-pstate-epp\n"
                ),
            ),
            (
                "required_cmdline_flags",
                lambda fx: _write_text(
                    fx.proc / "cmdline", "BOOT_IMAGE=/vmlinuz quiet\n"
                ),
            ),
            (
                "governor_performance",
                lambda fx: _write_text(
                    fx.sys / "devices/system/cpu/cpu7/cpufreq/scaling_governor", "powersave\n"
                ),
            ),
            (
                "config_hz",
                lambda fx: _write_text(
                    fx.boot / f"config-{fx.release}",
                    "CONFIG_SCHED_CORE=y\nCONFIG_HZ=300\n",
                ),
            ),
            (
                "config_sched_core",
                lambda fx: _write_text(
                    fx.boot / f"config-{fx.release}",
                    "CONFIG_HZ=250\n",
                ),
            ),
            (
                "cpu_flag_rdpru",
                lambda fx: _write_text(fx.proc / "cpuinfo", "processor\t: 0\nflags\t\t: avx2\n"),
            ),
            (
                "swap_disabled",
                lambda fx: setattr(fx, "swapon_output", "/dev/sdz9 partition 8G 0B -2\n"),
            ),
            (
                "smt_siblings",
                lambda fx: _write_text(
                    fx.sys / "devices/system/cpu/cpu7/topology/thread_siblings_list", "7\n"
                ),
            ),
            (
                "l3_cache_domains",
                lambda fx: _write_text(
                    fx.sys / "devices/system/cpu/cpu8/cache/index3/shared_cpu_list",
                    "0-7,16-23\n",
                ),
            ),
        ]
        for check_name, mutator in failure_cases:
            with self.subTest(check=check_name):
                with tempfile.TemporaryDirectory() as tmp:
                    fx = MockHostFixture(Path(tmp))
                    cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
                    # First stabilize baseline in check-mode readiness, then apply fault
                    _write_text(fx.sys / "devices/system/cpu/cpufreq/boost", "0\n")
                    for gf in (fx.sys / "devices/system/cpu").glob(
                        "cpu*/cpufreq/scaling_governor"
                    ):
                        gf.write_text("performance\n", encoding="utf-8")
                    fx.slice_cpus["system.slice"] = "0-5,9-21"
                    fx.slice_cpus["user.slice"] = "0-5,9-21"
                    mutator(fx)  # type: ignore[operator]
                    audit = labctl.run_preflight(cfg, fx.make_context(euid=0), check_only=True)
                    self.assertFalse(audit["all_checks_passed"])
                    self.assertFalse(audit["checks"][check_name]["passed"])

    def test_os_safety_gate_refuses_non_debian_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            _write_text(fx.etc / "os-release", "NAME='ExampleOS'\nID='exampleos'\n")
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            with self.assertRaises(labctl.LabError) as ctx_err:
                labctl.run_preflight(cfg, fx.make_context(euid=0), check_only=False)
            self.assertIn("OS safety gate", str(ctx_err.exception))
            self.assertEqual(fx.commands, [])

    def test_preflight_swapon_path_and_proc_swaps_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            base_run_cmd = fx.run_cmd

            # Case 1: bare `swapon` missing in non-root PATH, `/usr/sbin/swapon` succeeds.
            def run_cmd_sbin(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                if cmd[:2] == ["swapon", "--show"]:
                    raise FileNotFoundError("swapon")
                if cmd[:2] == ["/usr/sbin/swapon", "--show"]:
                    fx.commands.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return base_run_cmd(cmd, **kwargs)

            ctx = fx.make_context(euid=1000)
            ctx.run_cmd = run_cmd_sbin
            audit_sbin = labctl.run_preflight(cfg, ctx, check_only=True)
            self.assertTrue(audit_sbin["checks"]["swap_disabled"]["passed"])
            self.assertIn(["/usr/sbin/swapon", "--show", "--noheadings"], fx.commands)

            # Case 2: both `swapon` and `/usr/sbin/swapon` missing -> fallback to `/proc/swaps`.
            def run_cmd_no_swapon(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                if cmd[0] in ("swapon", "/usr/sbin/swapon"):
                    raise FileNotFoundError(cmd[0])
                return base_run_cmd(cmd, **kwargs)

            ctx2 = fx.make_context(euid=1000)
            ctx2.run_cmd = run_cmd_no_swapon
            _write_text(fx.proc / "swaps", "Filename\t\t\t\tType\t\tSize\tUsed\tPriority\n")
            audit_proc_empty = labctl.run_preflight(cfg, ctx2, check_only=True)
            self.assertTrue(audit_proc_empty["checks"]["swap_disabled"]["passed"])
            self.assertEqual(audit_proc_empty["checks"]["swap_disabled"]["actual"], "")

            _write_text(
                fx.proc / "swaps",
                "Filename\t\t\t\tType\t\tSize\tUsed\tPriority\n"
                "/dev/sdz9                               partition\t8388604\t0\t-2\n",
            )
            audit_proc_active = labctl.run_preflight(cfg, ctx2, check_only=True)
            self.assertFalse(audit_proc_active["checks"]["swap_disabled"]["passed"])
            self.assertIn("/dev/sdz9", audit_proc_active["checks"]["swap_disabled"]["actual"])


class TestThreadClassificationAndPinning(unittest.TestCase):
    def test_parse_proc_stat_psr_with_spaces_and_parens(self) -> None:
        self.assertEqual(
            labctl.parse_proc_stat_psr(_make_stat_line(4321, "CPU 0/KVM", 7)),
            7,
        )
        self.assertEqual(
            labctl.parse_proc_stat_psr(_make_stat_line(4322, "IO mon (iothread)", 14)),
            14,
        )
        self.assertIsNone(labctl.parse_proc_stat_psr("malformed"))

    def test_classify_qemu_thread_across_topologies_and_smp(self) -> None:
        hk = "0-5,9-21"
        self.assertEqual(labctl.classify_qemu_thread("CPU 0/KVM", 23, None, hk), ("vcpu0", "23"))
        self.assertEqual(labctl.classify_qemu_thread("CPU 1/KVM", 23, 5, hk), ("vcpu1", "5"))
        self.assertEqual(labctl.classify_qemu_thread("CPU 1/KVM", 23, None, hk), ("vcpu1", hk))
        self.assertEqual(
            labctl.classify_qemu_thread("IO mon_iothread", 23, 5, hk),
            ("housekeeping", hk),
        )
        self.assertEqual(
            labctl.classify_qemu_thread("qemu-system-x86", 7, 4, hk),
            ("housekeeping", hk),
        )

    def test_build_qemu_command_flags(self) -> None:
        cfg = labctl.load_config(REPO_ROOT / "env" / "lab.toml")
        cmd = labctl.build_qemu_command(cfg, cfg.vm.guests["victim_vm"], 2, REPO_ROOT)
        self.assertEqual(cmd[0], "qemu-system-x86_64")
        self.assertIn("-enable-kvm", cmd)
        self.assertIn("host", cmd)
        self.assertIn("guest=victim_vm,debug-threads=on", cmd)
        self.assertIn("user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:2221-:22", cmd)
        self.assertIn("-daemonize", cmd)
        self.assertIn("none", cmd)

    def test_start_pinning_sudo_fallback_stop_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            ssh_key = Path(tmp) / "id_ed25519"
            ssh_key.write_text("PRIV", encoding="utf-8")
            Path(f"{ssh_key}.pub").write_text("PUB", encoding="utf-8")
            cfg = labctl.LabConfig(
                project=cfg.project,
                grub=cfg.grub,
                cpu=cfg.cpu,
                vm=labctl.VmConfig(
                    **{
                        **cfg.vm.__dict__,
                        "ssh_key_path": str(ssh_key),
                    }
                ),
                paths=cfg.paths,
            )

            for rel in (cfg.paths.base_image, cfg.paths.kernel, cfg.paths.initrd):
                _write_text(fx.repo / rel, "artifact")
            for g in cfg.vm.guests.values():
                _write_text(fx.repo / g.overlay, "qcow2")

            pids_by_name = {"victim_vm": 5001, "observer_vm": 5002}
            alive_pids: set[int] = set()
            taskset_calls: list[list[str]] = []
            monitor_cmds: list[tuple[Path, str]] = []
            tid_to_proc: dict[int, tuple[int, str]] = {}

            def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                if cmd[0] == "qemu-system-x86_64":
                    name_arg = cmd[cmd.index("-name") + 1]
                    g_name = name_arg.split(",")[0].split("=", 1)[1]
                    pid = pids_by_name[g_name]
                    pidfile = Path(cmd[cmd.index("-pidfile") + 1])
                    sock_arg = cmd[cmd.index("-monitor") + 1]
                    sock_path = Path(sock_arg.split(",")[0].split(":", 1)[1])
                    _write_text(pidfile, f"{pid}\n")
                    sock_path.write_text("", encoding="utf-8")
                    alive_pids.add(pid)
                    base_tid = pid * 10
                    threads = [
                        (base_tid, "qemu-system-x86", 1),
                        (base_tid + 1, "CPU 0/KVM", 7 if g_name == "victim_vm" else 6),
                        (base_tid + 2, "IO mon_iothread", 2),
                    ]
                    for tid, comm, psr in threads:
                        tid_to_proc[tid] = (pid, comm)
                        tdir = fx.proc / str(pid) / "task" / str(tid)
                        _write_text(tdir / "comm", f"{comm}\n")
                        _write_text(tdir / "status", f"Name:\t{comm}\nCpus_allowed_list:\t0-31\n")
                        _write_text(tdir / "stat", _make_stat_line(tid, comm, psr))
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                if cmd[0] == "taskset":
                    taskset_calls.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 1, "", "Operation not permitted\n")

                if cmd[:2] == ["sudo", "taskset"]:
                    taskset_calls.append(list(cmd))
                    cpus = cmd[3]
                    tid = int(cmd[4])
                    pid, comm = tid_to_proc[tid]
                    tdir = fx.proc / str(pid) / "task" / str(tid)
                    _write_text(tdir / "status", f"Name:\t{comm}\nCpus_allowed_list:\t{cpus}\n")
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                if cmd[0] == "ssh":
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                return fx.run_cmd(cmd)

            def fake_monitor(sock: Path, command: str, timeout_s: float) -> None:
                monitor_cmds.append((sock, command))
                for g_name, pid in pids_by_name.items():
                    if g_name in str(sock):
                        alive_pids.discard(pid)

            ctx = labctl.SystemContext(
                repo_root=fx.repo,
                proc_root=fx.proc,
                sys_root=fx.sys,
                boot_root=fx.boot,
                dev_root=fx.dev,
                etc_root=fx.etc,
                uname_release=fx.release,
                geteuid=lambda: 1000,
                run_cmd=fake_run,
                sleep=lambda _: None,
                pid_alive=lambda pid: pid in alive_pids,
                tcp_probe=lambda _h, port, _t: port in (2221, 2222) and bool(alive_pids),
                send_monitor_cmd=fake_monitor,
            )

            affinity = labctl.run_start(cfg, ctx, topology="same_l3", smp=1)
            self.assertEqual(affinity["topology"], "same_l3")
            self.assertEqual(affinity["guests"]["victim_vm"]["primary_cpu"], 7)
            self.assertEqual(affinity["guests"]["observer_vm"]["primary_cpu"], 6)
            self.assertTrue(any(c[:2] == ["sudo", "taskset"] for c in taskset_calls))

            vcpu_obs = [
                th
                for th in affinity["guests"]["observer_vm"]["threads"]
                if th["role"] == "vcpu0"
            ][0]
            self.assertEqual(vcpu_obs["verified_cpus_allowed"], "6")
            self.assertEqual(vcpu_obs["psr"], 6)
            self.assertTrue((fx.repo / cfg.paths.vcpu_affinity_map).is_file())

            status = labctl.run_status(cfg, ctx)
            self.assertTrue(status["guests"]["victim_vm"]["running"])
            self.assertTrue(status["guests"]["observer_vm"]["ssh_reachable"])

            stop_res = labctl.run_stop(cfg, ctx)
            self.assertEqual([r["method"] for r in stop_res], ["acpi_powerdown", "acpi_powerdown"])
            self.assertEqual(len(monitor_cmds), 2)
            self.assertFalse((fx.repo / cfg.vm.guests["victim_vm"].pidfile).exists())
            self.assertFalse((fx.repo / cfg.vm.guests["observer_vm"].monitor_sock).exists())

    def test_start_wraps_qemu_with_systemd_run_when_caller_slice_confined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            _write_text(
                fx.proc / "self" / "status",
                "Name:\tpython3\nCpus_allowed_list:\t0-5,9-21\n",
            )
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            ssh_key = Path(tmp) / "id_ed25519"
            ssh_key.write_text("PRIV", encoding="utf-8")
            Path(f"{ssh_key}.pub").write_text("PUB", encoding="utf-8")
            cfg = labctl.LabConfig(
                project=cfg.project,
                grub=cfg.grub,
                cpu=cfg.cpu,
                vm=labctl.VmConfig(**{**cfg.vm.__dict__, "ssh_key_path": str(ssh_key)}),
                paths=cfg.paths,
            )
            for rel in (cfg.paths.base_image, cfg.paths.kernel, cfg.paths.initrd):
                _write_text(fx.repo / rel, "artifact")
            for g in cfg.vm.guests.values():
                _write_text(fx.repo / g.overlay, "qcow2")

            launched_cmds: list[list[str]] = []
            pids_by_name = {"victim_vm": 6001, "observer_vm": 6002}
            alive_pids: set[int] = set()

            def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                if "qemu-system-x86_64" in cmd:
                    launched_cmds.append(list(cmd))
                    name_arg = cmd[cmd.index("-name") + 1]
                    g_name = name_arg.split(",")[0].split("=", 1)[1]
                    pid = pids_by_name[g_name]
                    pidfile = Path(cmd[cmd.index("-pidfile") + 1])
                    sock_arg = cmd[cmd.index("-monitor") + 1]
                    sock_path = Path(sock_arg.split(",")[0].split(":", 1)[1])
                    _write_text(pidfile, f"{pid}\n")
                    sock_path.write_text("", encoding="utf-8")
                    alive_pids.add(pid)
                    tdir = fx.proc / str(pid) / "task" / str(pid * 10)
                    _write_text(tdir / "comm", "CPU 0/KVM\n")
                    target = "7" if g_name == "victim_vm" else "23"
                    _write_text(tdir / "status", f"Name:\tCPU 0/KVM\nCpus_allowed_list:\t{target}\n")
                    _write_text(tdir / "stat", _make_stat_line(pid * 10, "CPU 0/KVM", int(target)))
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[0] in ("taskset", "ssh"):
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return fx.run_cmd(cmd)

            ctx = labctl.SystemContext(
                repo_root=fx.repo,
                proc_root=fx.proc,
                sys_root=fx.sys,
                boot_root=fx.boot,
                dev_root=fx.dev,
                etc_root=fx.etc,
                uname_release=fx.release,
                geteuid=lambda: 1000,
                run_cmd=fake_run,
                sleep=lambda _: None,
                pid_alive=lambda pid: pid in alive_pids,
                tcp_probe=lambda _h, port, _t: port in (2221, 2222) and bool(alive_pids),
            )

            affinity = labctl.run_start(cfg, ctx, topology="smt", smp=1)
            self.assertEqual(len(launched_cmds), 2)
            for lcmd in launched_cmds:
                self.assertEqual(
                    lcmd[:7],
                    ["sudo", "systemd-run", "--quiet", "--scope", "--slice=coresched-auditor.slice", "--same-dir", "--"],
                )
                self.assertIn("setpriv", lcmd)
                self.assertIn("--init-groups", lcmd)
                self.assertIn("--reset-env", lcmd)
                self.assertTrue(any(tok.startswith("--reuid=") for tok in lcmd))
                self.assertTrue(any(tok.startswith("--regid=") for tok in lcmd))
            self.assertEqual(
                affinity["guests"]["victim_vm"]["systemd_slice"],
                "coresched-auditor.slice",
            )
            self.assertEqual(
                affinity["guests"]["observer_vm"]["systemd_slice"],
                "coresched-auditor.slice",
            )

    def test_start_accepts_kvm_tsc_fallback_when_rdpru_masked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            ssh_key = Path(tmp) / "id_ed25519"
            ssh_key.write_text("PRIV", encoding="utf-8")
            Path(f"{ssh_key}.pub").write_text("PUB", encoding="utf-8")
            cfg = labctl.LabConfig(
                project=cfg.project,
                grub=cfg.grub,
                cpu=cfg.cpu,
                vm=labctl.VmConfig(**{**cfg.vm.__dict__, "ssh_key_path": str(ssh_key)}),
                paths=cfg.paths,
            )
            for rel in (cfg.paths.base_image, cfg.paths.kernel, cfg.paths.initrd):
                _write_text(fx.repo / rel, "artifact")
            for g in cfg.vm.guests.values():
                _write_text(fx.repo / g.overlay, "qcow2")

            pids_by_name = {"victim_vm": 7001, "observer_vm": 7002}
            alive_pids: set[int] = set()
            allow_tsc = True

            def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                if "qemu-system-x86_64" in cmd:
                    name_arg = cmd[cmd.index("-name") + 1]
                    g_name = name_arg.split(",")[0].split("=", 1)[1]
                    pid = pids_by_name[g_name]
                    pidfile = Path(cmd[cmd.index("-pidfile") + 1])
                    sock_arg = cmd[cmd.index("-monitor") + 1]
                    sock_path = Path(sock_arg.split(",")[0].split(":", 1)[1])
                    _write_text(pidfile, f"{pid}\n")
                    sock_path.write_text("", encoding="utf-8")
                    alive_pids.add(pid)
                    tdir = fx.proc / str(pid) / "task" / str(pid * 10)
                    _write_text(tdir / "comm", "CPU 0/KVM\n")
                    target = "7" if g_name == "victim_vm" else "23"
                    _write_text(tdir / "status", f"Name:\tCPU 0/KVM\nCpus_allowed_list:\t{target}\n")
                    _write_text(tdir / "stat", _make_stat_line(pid * 10, "CPU 0/KVM", int(target)))
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[0] == "taskset":
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[0] == "ssh":
                    if "rdpru" in cmd:
                        return subprocess.CompletedProcess(cmd, 1, "", "")
                    if "tsc" in cmd:
                        return subprocess.CompletedProcess(cmd, 0 if allow_tsc else 1, "", "")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return fx.run_cmd(cmd)

            def fake_monitor(sock: Path, _command: str, _timeout_s: float) -> None:
                for g_name, pid in pids_by_name.items():
                    if g_name in str(sock):
                        alive_pids.discard(pid)

            ctx = labctl.SystemContext(
                repo_root=fx.repo,
                proc_root=fx.proc,
                sys_root=fx.sys,
                boot_root=fx.boot,
                dev_root=fx.dev,
                etc_root=fx.etc,
                uname_release=fx.release,
                geteuid=lambda: 1000,
                run_cmd=fake_run,
                sleep=lambda _: None,
                pid_alive=lambda pid: pid in alive_pids,
                tcp_probe=lambda _h, port, _t: port in (2221, 2222) and bool(alive_pids),
                send_monitor_cmd=fake_monitor,
            )

            affinity = labctl.run_start(cfg, ctx, topology="smt", smp=1)
            for key in ("victim_vm", "observer_vm"):
                self.assertFalse(affinity["guests"][key]["guest_rdpru_verified"])
                self.assertEqual(affinity["guests"][key]["guest_timer_source"], "rdtsc")

            labctl.run_stop(cfg, ctx)
            allow_tsc = False
            with self.assertRaises(labctl.LabError) as err:
                labctl.run_start(cfg, ctx, topology="smt", smp=1)
            self.assertIn("neither 'rdpru' nor 'tsc'", str(err.exception))
            self.assertEqual(alive_pids, set())


class TestVmBuilderAndManifests(unittest.TestCase):
    def test_debvm_command_uses_dash_z_never_dash_s(self) -> None:
        cfg = labctl.load_config(REPO_ROOT / "env" / "lab.toml")
        cmd = labctl.build_debvm_command(
            cfg, Path("/tmp/id_ed25519.pub"), Path("/tmp/base.ext4")
        )
        self.assertIn("-z", cmd)
        self.assertNotIn("-s", cmd)
        self.assertEqual(cmd[cmd.index("-z") + 1], "2G")
        self.assertIn("--include=gcc,libc6-dev,util-linux,kmod", cmd)

    def test_resolve_guest_boot_artifact_contained_in_mount(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mnt = Path(tmp) / "mnt"
            (mnt / "boot").mkdir(parents=True)
            k_real = mnt / "boot" / "vmlinuz-6.12.117+deb13-amd64"
            k_real.write_bytes(b"KERNEL")
            os.symlink("/boot/vmlinuz-6.12.117+deb13-amd64", mnt / "vmlinuz")
            resolved, name = labctl.resolve_guest_boot_artifact(mnt, "vmlinuz")
            self.assertEqual(resolved, k_real.resolve())
            self.assertEqual(name, "vmlinuz-6.12.117+deb13-amd64")

            os.symlink("../../etc/passwd", mnt / "initrd.img")
            with self.assertRaises(labctl.LabError):
                labctl.resolve_guest_boot_artifact(mnt, "initrd.img")

    def test_build_vms_and_reset_overlays(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            ssh_key = Path(tmp) / "id_ed25519"
            ssh_key.write_text("PRIV", encoding="utf-8")
            Path(f"{ssh_key}.pub").write_text("PUB", encoding="utf-8")
            cfg = labctl.LabConfig(
                project=cfg.project,
                grub=cfg.grub,
                cpu=cfg.cpu,
                vm=labctl.VmConfig(**{**cfg.vm.__dict__, "ssh_key_path": str(ssh_key)}),
                paths=cfg.paths,
            )

            recorded: list[list[str]] = []

            def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                recorded.append(list(cmd))
                if cmd[0] == "debvm-create":
                    out_path = Path(cmd[cmd.index("-o") + 1])
                    out_path.write_bytes(b"FAKE_EXT4_ROOTFS")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[:2] == ["sudo", "mount"]:
                    mnt_dir = Path(cmd[-1])
                    (mnt_dir / "boot").mkdir(parents=True, exist_ok=True)
                    (mnt_dir / "etc").mkdir(parents=True, exist_ok=True)
                    (mnt_dir / "var" / "lib" / "dpkg").mkdir(parents=True, exist_ok=True)
                    (mnt_dir / "boot" / "vmlinuz-6.12.117+deb13-amd64").write_bytes(b"VMLINUZ")
                    (mnt_dir / "boot" / "initrd.img-6.12.117+deb13-amd64").write_bytes(b"INITRD")
                    os.symlink("/boot/vmlinuz-6.12.117+deb13-amd64", mnt_dir / "vmlinuz")
                    os.symlink("/boot/initrd.img-6.12.117+deb13-amd64", mnt_dir / "initrd.img")
                    _write_text(mnt_dir / "etc" / "debian_version", "13.8\n")
                    _write_text(mnt_dir / "etc" / "os-release", "ID=debian\nVERSION_CODENAME=trixie\n")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[0] == "dpkg-query":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        "util-linux\t2.41-5\tamd64\ngcc\t4:14.2.0-1\tamd64\n",
                        "",
                    )
                if cmd[:2] == ["sudo", "umount"]:
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[:2] == ["qemu-img", "create"]:
                    Path(cmd[-1]).write_bytes(b"QCOW2_OVERLAY")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return fx.run_cmd(cmd)

            ctx = labctl.SystemContext(
                repo_root=fx.repo,
                proc_root=fx.proc,
                sys_root=fx.sys,
                boot_root=fx.boot,
                dev_root=fx.dev,
                etc_root=fx.etc,
                uname_release=fx.release,
                geteuid=lambda: 1000,
                run_cmd=fake_run,
                sleep=lambda _: None,
            )

            manifest = labctl.run_build_vms(cfg, ctx, reset_overlays=False)
            base_img = fx.repo / cfg.paths.base_image
            self.assertEqual(stat.S_IMODE(base_img.stat().st_mode), 0o444)
            self.assertEqual(
                manifest["overlays"]["victim_vm"]["backing_file"],
                "base_trixie_guest.ext4",
            )
            self.assertEqual(
                manifest["artifacts"]["base_image"]["sha256"],
                hashlib.sha256(b"FAKE_EXT4_ROOTFS").hexdigest(),
            )
            self.assertEqual(
                (fx.repo / cfg.paths.guest_dpkg_lock).read_text(encoding="utf-8"),
                "gcc\t4:14.2.0-1\tamd64\nutil-linux\t2.41-5\tamd64\n",
            )
            self.assertTrue(any(c[:2] == ["sudo", "umount"] for c in recorded))

            # Verify --reset-overlays skips debvm-create and mount
            recorded.clear()
            manifest_reset = labctl.run_build_vms(cfg, ctx, reset_overlays=True)
            self.assertTrue(manifest_reset["build_params"]["reset_overlays_only"])
            self.assertFalse(any(c[0] == "debvm-create" for c in recorded))
            self.assertEqual(manifest_reset["guest_os"]["debian_version"], "13.8")
            os.chmod(base_img, 0o644)

    def test_unmount_runs_even_on_dpkg_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            ssh_key = Path(tmp) / "id_ed25519"
            ssh_key.write_text("PRIV", encoding="utf-8")
            Path(f"{ssh_key}.pub").write_text("PUB", encoding="utf-8")
            cfg = labctl.LabConfig(
                project=cfg.project,
                grub=cfg.grub,
                cpu=cfg.cpu,
                vm=labctl.VmConfig(**{**cfg.vm.__dict__, "ssh_key_path": str(ssh_key)}),
                paths=cfg.paths,
            )

            recorded: list[list[str]] = []

            def failing_dpkg_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                recorded.append(list(cmd))
                if cmd[0] == "debvm-create":
                    Path(cmd[cmd.index("-o") + 1]).write_bytes(b"EXT4")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[:2] == ["sudo", "mount"]:
                    mnt_dir = Path(cmd[-1])
                    (mnt_dir / "boot").mkdir(parents=True, exist_ok=True)
                    (mnt_dir / "boot" / "vmlinuz-6.12").write_bytes(b"V")
                    (mnt_dir / "boot" / "initrd.img-6.12").write_bytes(b"I")
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                if cmd[0] == "dpkg-query":
                    return subprocess.CompletedProcess(cmd, 2, "", "corrupt dpkg db")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            ctx = labctl.SystemContext(
                repo_root=fx.repo,
                geteuid=lambda: 1000,
                run_cmd=failing_dpkg_run,
            )
            with self.assertRaises(labctl.LabError):
                labctl.run_build_vms(cfg, ctx, reset_overlays=False)
            self.assertTrue(any(c[:2] == ["sudo", "umount"] for c in recorded))

    def test_copy_boot_artifact_sudo_fallback_on_permission_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "initrd.img-6.12"
            dst = Path(tmp) / "initrd.img"
            src.write_bytes(b"SECRET_INITRD")
            src.chmod(0o000)
            cmds: list[list[str]] = []

            def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                cmds.append(list(cmd))
                if cmd[:2] == ["sudo", "cp"]:
                    Path(cmd[3]).write_bytes(b"COPIED")
                return subprocess.CompletedProcess(cmd, 0, "", "")

            try:
                ctx = labctl.SystemContext(
                    repo_root=Path(tmp),
                    geteuid=lambda: 1000,
                    run_cmd=fake_run,
                )
                labctl._copy_boot_artifact(src, dst, ctx)
            finally:
                src.chmod(0o644)

            if os.geteuid() != 0:
                self.assertEqual(cmds[0][:2], ["sudo", "cp"])
                self.assertEqual(cmds[1][:2], ["sudo", "chown"])
                self.assertEqual(cmds[2][:3], ["sudo", "chmod", "0644"])

    def test_preflight_emits_audit_json_when_boost_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            (fx.sys / "devices" / "system" / "cpu" / "cpufreq" / "boost").unlink()
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            ctx = labctl.SystemContext(
                repo_root=fx.repo,
                proc_root=fx.proc,
                sys_root=fx.sys,
                boot_root=fx.boot,
                dev_root=fx.dev,
                etc_root=fx.etc,
                uname_release=fx.release,
                geteuid=lambda: 1000,
                run_cmd=fx.run_cmd,
                sleep=lambda _: None,
            )
            audit = labctl.run_preflight(cfg, check_only=True, ctx=ctx)
            self.assertFalse(audit["all_checks_passed"])
            self.assertFalse(audit["checks"]["boost_disabled"]["passed"])
            self.assertIsNone(audit["checks"]["boost_disabled"]["actual"])
            audit_path = fx.repo / cfg.paths.environment_audit
            self.assertTrue(audit_path.is_file())
            loaded = json.loads(audit_path.read_text(encoding="utf-8"))
            self.assertFalse(loaded["all_checks_passed"])
            self.assertFalse(loaded["checks"]["boost_disabled"]["passed"])
            self.assertIsNone(loaded["checks"]["boost_disabled"]["actual"])

    def test_start_tolerates_ephemeral_housekeeping_thread_esrch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fx = MockHostFixture(Path(tmp))
            cfg = labctl.load_config(fx.repo / "env" / "lab.toml")
            ssh_key = Path(tmp) / "id_ed25519"
            ssh_key.write_text("PRIV", encoding="utf-8")
            Path(f"{ssh_key}.pub").write_text("PUB", encoding="utf-8")
            cfg = labctl.LabConfig(
                project=cfg.project,
                grub=cfg.grub,
                cpu=cfg.cpu,
                vm=labctl.VmConfig(**{**cfg.vm.__dict__, "ssh_key_path": str(ssh_key)}),
                paths=cfg.paths,
            )
            for rel in (cfg.paths.base_image, cfg.paths.kernel, cfg.paths.initrd):
                _write_text(fx.repo / rel, "artifact")
            for g in cfg.vm.guests.values():
                _write_text(fx.repo / g.overlay, "qcow2")

            pids_by_name = {"victim_vm": 6001, "observer_vm": 6002}
            alive_pids: set[int] = set()
            tid_to_proc: dict[int, tuple[int, str]] = {}

            def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
                if cmd[0] == "qemu-system-x86_64":
                    name_arg = cmd[cmd.index("-name") + 1]
                    g_name = name_arg.split(",")[0].split("=", 1)[1]
                    pid = pids_by_name[g_name]
                    pidfile = Path(cmd[cmd.index("-pidfile") + 1])
                    sock_arg = cmd[cmd.index("-monitor") + 1]
                    sock_path = Path(sock_arg.split(",")[0].split(":", 1)[1])
                    _write_text(pidfile, f"{pid}\n")
                    sock_path.write_text("", encoding="utf-8")
                    alive_pids.add(pid)
                    base_tid = pid * 10
                    threads = [
                        (pid, "qemu-system-x86", 1),
                        (base_tid + 1, "CPU 0/KVM", 7 if g_name == "victim_vm" else 23),
                        (base_tid + 2, "IO mon_iothread", 2),
                    ]
                    for tid, comm, psr in threads:
                        tid_to_proc[tid] = (pid, comm)
                        tdir = fx.proc / str(pid) / "task" / str(tid)
                        _write_text(tdir / "comm", f"{comm}\n")
                        _write_text(tdir / "status", f"Name:\t{comm}\nCpus_allowed_list:\t0-31\n")
                        _write_text(tdir / "stat", _make_stat_line(tid, comm, psr))
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                if cmd[0] == "taskset":
                    cpus = cmd[2]
                    tid = int(cmd[3])
                    pid, comm = tid_to_proc[tid]
                    tdir = fx.proc / str(pid) / "task" / str(tid)
                    if comm == "IO mon_iothread":
                        shutil.rmtree(tdir, ignore_errors=True)
                        return subprocess.CompletedProcess(cmd, 1, "", "No such process\n")
                    _write_text(tdir / "status", f"Name:\t{comm}\nCpus_allowed_list:\t{cpus}\n")
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                if cmd[0] == "ssh":
                    return subprocess.CompletedProcess(cmd, 0, "", "")

                return fx.run_cmd(cmd)

            ctx = labctl.SystemContext(
                repo_root=fx.repo,
                proc_root=fx.proc,
                sys_root=fx.sys,
                boot_root=fx.boot,
                dev_root=fx.dev,
                etc_root=fx.etc,
                uname_release=fx.release,
                geteuid=lambda: 1000,
                run_cmd=fake_run,
                sleep=lambda _: None,
                pid_alive=lambda pid: pid in alive_pids,
                tcp_probe=lambda _h, port, _t: port in (2221, 2222) and bool(alive_pids),
                send_monitor_cmd=lambda _s, _c, _t: None,
            )
            res = labctl.run_start(cfg, ctx, topology="smt", smp=1)
            for role_key in ("victim_vm", "observer_vm"):
                comms = [t["comm"] for t in res["guests"][role_key]["threads"]]
                self.assertIn("CPU 0/KVM", comms)
                self.assertNotIn("IO mon_iothread", comms)


class TestCliHelp(unittest.TestCase):
    def test_help_for_root_and_all_subcommands(self) -> None:
        labctl_py = REPO_ROOT / "env" / "labctl.py"
        for args in (
            ["--help"],
            ["preflight", "--help"],
            ["build-vms", "--help"],
            ["start", "--help"],
            ["stop", "--help"],
            ["status", "--help"],
        ):
            with self.subTest(args=args):
                res = subprocess.run(
                    [sys.executable, str(labctl_py), *args],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("usage:", res.stdout)

    def test_missing_config_returns_clean_exit_code_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_path = Path(tmp) / "nonexistent.toml"
            rc = labctl.main(["--config", str(missing_path), "status"])
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
