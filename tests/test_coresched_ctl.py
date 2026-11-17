"""Offline and live-kernel tests for Module 1 (src/coresched_ctl.c)."""

import json
import os
import pathlib
import subprocess
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC_FILE = REPO_ROOT / "src" / "coresched_ctl.c"
BIN_FILE = REPO_ROOT / "bin" / "coresched_ctl"


def ensure_binary() -> pathlib.Path:
    BIN_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not BIN_FILE.exists() or BIN_FILE.stat().st_mtime < SRC_FILE.stat().st_mtime:
        subprocess.run(
            [
                "gcc",
                "-std=gnu11",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                str(SRC_FILE),
                "-o",
                str(BIN_FILE),
            ],
            check=True,
        )
    return BIN_FILE


class TestCoreSchedCtl(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = ensure_binary()

    def test_invalid_and_dead_pids_return_exit_2(self) -> None:
        bad_cases = [
            ["audit", "--victim", "", "--observer", "1"],
            ["audit", "--victim", "abc", "--observer", "1"],
            ["audit", "--victim", "-5", "--observer", "1"],
            ["audit", "--victim", "0", "--observer", "1"],
            ["audit", "--victim", "99999999", "--observer", str(os.getpid())],
            ["isolate", "--victim", "1", "--observer", "2", "--scope", "invalid"],
            ["unknown-cmd"],
        ]
        for args in bad_cases:
            with self.subTest(args=args):
                res = subprocess.run(
                    [str(self.binary), *args],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 2, msg=res.stderr)

    def test_audit_self_emits_structured_json(self) -> None:
        res = subprocess.run(
            [str(self.binary), "audit-self"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 2 and (
            "Function not implemented" in res.stderr
            or "Operation not permitted" in res.stderr
            or "Invalid argument" in res.stderr
        ):
            self.skipTest("PR_SCHED_CORE not supported/permitted by running kernel")
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["mode"], "audit-self")
        self.assertEqual(payload["victim_pid"], payload["observer_pid"])
        self.assertGreaterEqual(len(payload["threads"]), 1)
        first = payload["threads"][0]
        self.assertIn("tid", first)
        self.assertIn("comm", first)
        self.assertIn("is_vcpu", first)
        self.assertIn("vcpu_thread_count", payload)
        self.assertFalse(first["is_vcpu"])
        self.assertIn("cpu", first)
        self.assertTrue(first["cookie_hex"].startswith("0x"))

    def test_hostile_self_collision_returns_exit_1(self) -> None:
        self_pid = str(os.getpid())
        res = subprocess.run(
            [str(self.binary), "audit", "--victim", self_pid, "--observer", self_pid],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 2 and (
            "Function not implemented" in res.stderr
            or "Operation not permitted" in res.stderr
            or "Invalid argument" in res.stderr
        ):
            self.skipTest("PR_SCHED_CORE not supported/permitted by running kernel")
        self.assertEqual(res.returncode, 1, msg=res.stderr)
        payload = json.loads(res.stdout)
        self.assertFalse(payload["all_checks_passed"])
        self.assertGreaterEqual(len(payload["violations"]), 1)

    def test_isolate_two_child_processes_and_multithreaded_h1(self) -> None:
        """Exercise real PR_SCHED_CORE isolation on two child Python processes."""
        script = (
            "import threading, time; "
            "ev = threading.Event(); "
            "t = threading.Thread(target=ev.wait, daemon=True); "
            "t.start(); "
            "print('READY', flush=True); "
            "time.sleep(10)"
        )
        p1 = subprocess.Popen(["python3", "-c", script], stdout=subprocess.PIPE, text=True)
        p2 = subprocess.Popen(["python3", "-c", script], stdout=subprocess.PIPE, text=True)
        try:
            assert p1.stdout is not None and p2.stdout is not None
            self.assertEqual(p1.stdout.readline().strip(), "READY")
            self.assertEqual(p2.stdout.readline().strip(), "READY")
            with tempfile.TemporaryDirectory() as tmp:
                audit_pre = pathlib.Path(tmp) / "pre.json"
                pre = subprocess.run(
                    [
                        str(self.binary),
                        "audit",
                        "--victim",
                        str(p1.pid),
                        "--observer",
                        str(p2.pid),
                        "--out",
                        str(audit_pre),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if pre.returncode == 2:
                    self.skipTest(f"PR_SCHED_CORE runtime unavailable: {pre.stderr.strip()}")

                self.assertEqual(pre.returncode, 1, msg=pre.stdout)

                # H1 Break-It check: --scope thread tags only main thread, leaving worker thread 0x0.
                broken_out = pathlib.Path(tmp) / "broken.json"
                broken = subprocess.run(
                    [
                        str(self.binary),
                        "isolate",
                        "--victim",
                        str(p1.pid),
                        "--observer",
                        str(p2.pid),
                        "--scope",
                        "thread",
                        "--out",
                        str(broken_out),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if broken.returncode == 2:
                    self.skipTest(f"PR_SCHED_CORE runtime unavailable: {broken.stderr.strip()}")
                self.assertEqual(broken.returncode, 1, msg=broken_out.read_text())

                # Full thread-group isolation must pass cleanly with zero 0x0 threads.
                good_out = pathlib.Path(tmp) / "good.json"
                good = subprocess.run(
                    [
                        str(self.binary),
                        "isolate",
                        "--victim",
                        str(p1.pid),
                        "--observer",
                        str(p2.pid),
                        "--scope",
                        "thread-group",
                        "--out",
                        str(good_out),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(good.returncode, 0, msg=good.stderr)
                data = json.loads(good_out.read_text())
                self.assertTrue(data["all_checks_passed"])
                self.assertEqual(data["vcpu_thread_count"], 0)
                self.assertNotEqual(data["victim_cookie_hex"], "0x0")
                self.assertNotEqual(data["observer_cookie_hex"], "0x0")
                self.assertNotEqual(data["victim_cookie_hex"], data["observer_cookie_hex"])
                self.assertGreaterEqual(len(data["threads"]), 4)

                # --require-vcpu on non-QEMU processes must fail with exit code 1.
                req_vcpu = subprocess.run(
                    [
                        str(self.binary),
                        "audit",
                        "--victim",
                        str(p1.pid),
                        "--observer",
                        str(p2.pid),
                        "--require-vcpu",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(req_vcpu.returncode, 1, msg=req_vcpu.stderr)
                req_data = json.loads(req_vcpu.stdout)
                self.assertFalse(req_data["all_checks_passed"])

                # Policy 2 (same_cookie): --scope thread fails closed on child thread 0x0 (exit 1).
                share_bad = subprocess.run(
                    [
                        str(self.binary),
                        "share",
                        "--victim",
                        str(p1.pid),
                        "--observer",
                        str(p2.pid),
                        "--scope",
                        "thread",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(share_bad.returncode, 1, msg=share_bad.stderr)

                # Policy 2 (same_cookie): `share --scope thread-group` gives identical non-zero cookies.
                share_out = pathlib.Path(tmp) / "share.json"
                shared = subprocess.run(
                    [
                        str(self.binary),
                        "share",
                        "--victim",
                        str(p1.pid),
                        "--observer",
                        str(p2.pid),
                        "--scope",
                        "thread-group",
                        "--out",
                        str(share_out),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if shared.returncode == 2:
                    self.skipTest(f"PR_SCHED_CORE runtime unavailable: {shared.stderr.strip()}")
                self.assertEqual(shared.returncode, 0, msg=shared.stderr)
                sdata = json.loads(share_out.read_text())
                self.assertTrue(sdata["all_checks_passed"])
                self.assertNotEqual(sdata["victim_cookie_hex"], "0x0")
                self.assertEqual(sdata["victim_cookie_hex"], sdata["observer_cookie_hex"])
                self.assertGreaterEqual(len(sdata["threads"]), 4)

                # Cross-domain shared cookie must fail subsequent `audit` with exit 1.
                coll_audit = subprocess.run(
                    [
                        str(self.binary),
                        "audit",
                        "--victim",
                        str(p1.pid),
                        "--observer",
                        str(p2.pid),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(coll_audit.returncode, 1, msg=coll_audit.stderr)
                cdata = json.loads(coll_audit.stdout)
                self.assertFalse(cdata["all_checks_passed"])
                self.assertTrue(any("Cross-domain cookie collision" in v for v in cdata["violations"]))
        finally:
            if p1.stdout is not None:
                p1.stdout.close()
            if p2.stdout is not None:
                p2.stdout.close()
            p1.terminate()
            p2.terminate()
            p1.wait(timeout=5)
            p2.wait(timeout=5)

    def test_vcpu_comm_detection_via_pr_set_name(self) -> None:
        """PR_SET_NAME('CPU 0/KVM') must trigger strict vcpu_thread_count & --require-vcpu pass."""
        script = (
            "import ctypes, time; "
            "libc = ctypes.CDLL('libc.so.6'); "
            "libc.prctl(15, b'CPU 0/KVM', 0, 0, 0); "
            "print('VCPU_READY', flush=True); "
            "time.sleep(10)"
        )
        p1 = subprocess.Popen(["python3", "-c", script], stdout=subprocess.PIPE, text=True)
        p2 = subprocess.Popen(["python3", "-c", script], stdout=subprocess.PIPE, text=True)
        try:
            assert p1.stdout is not None and p2.stdout is not None
            self.assertEqual(p1.stdout.readline().strip(), "VCPU_READY")
            self.assertEqual(p2.stdout.readline().strip(), "VCPU_READY")
            res = subprocess.run(
                [
                    str(self.binary),
                    "isolate",
                    "--victim",
                    str(p1.pid),
                    "--observer",
                    str(p2.pid),
                    "--scope",
                    "thread-group",
                    "--require-vcpu",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 2:
                self.skipTest(f"PR_SCHED_CORE runtime unavailable: {res.stderr.strip()}")
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            payload = json.loads(res.stdout)
            self.assertTrue(payload["all_checks_passed"])
            self.assertGreaterEqual(payload["vcpu_thread_count"], 2)
            self.assertTrue(any(t["is_vcpu"] and t["comm"] == "CPU 0/KVM" for t in payload["threads"]))
        finally:
            if p1.stdout is not None:
                p1.stdout.close()
            if p2.stdout is not None:
                p2.stdout.close()
            p1.terminate()
            p2.terminate()
            p1.wait(timeout=5)
            p2.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
