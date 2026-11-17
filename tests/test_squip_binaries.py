"""Disassembly and CLI tests for Module 3B (src/squip_probe.c and src/victim_workload.c)."""

import csv
import pathlib
import re
import subprocess
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
BIN_DIR = REPO_ROOT / "bin"
PROBE_SRC = REPO_ROOT / "src" / "squip_probe.c"
VICTIM_SRC = REPO_ROOT / "src" / "victim_workload.c"
PROBE_BIN = BIN_DIR / "squip_probe"
VICTIM_BIN = BIN_DIR / "victim_workload"


def ensure_binaries() -> None:
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    for src, dst in [(PROBE_SRC, PROBE_BIN), (VICTIM_SRC, VICTIM_BIN)]:
        if not dst.exists() or dst.stat().st_mtime < src.stat().st_mtime:
            subprocess.run(
                [
                    "gcc",
                    "-std=gnu11",
                    "-O2",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    str(src),
                    "-o",
                    str(dst),
                ],
                check=True,
            )


def extract_symbol_disassembly(binary: pathlib.Path, symbol: str) -> str:
    res = subprocess.run(
        ["objdump", "-d", str(binary)],
        capture_output=True,
        text=True,
        check=True,
    )
    pattern = re.compile(rf"^[0-9a-fA-F]+\s+<{re.escape(symbol)}>:\s*$")
    lines: list[str] = []
    in_fn = False
    for line in res.stdout.splitlines():
        if pattern.match(line):
            in_fn = True
            continue
        if in_fn:
            if re.match(r"^[0-9a-fA-F]+\s+<[^>]+>:\s*$", line):
                break
            lines.append(line)
    return "\n".join(lines)


class TestSquipBinaries(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        ensure_binaries()

    def test_objdump_preserves_exact_alu1_probe_sequence(self) -> None:
        """GCC -O2 must preserve sqrtsd, 2x rdpru, and exact N imul instructions."""
        for n in (1, 22, 23, 30):
            with self.subTest(n=n):
                asm = extract_symbol_disassembly(PROBE_BIN, f"probe_once_n{n}")
                self.assertTrue(asm, msg=f"Missing symbol probe_once_n{n} in objdump")
                sqrtsd_count = len(re.findall(r"\bsqrtsd\b", asm))
                rdpru_count = len(re.findall(r"\brdpru\b", asm))
                imul_count = len(re.findall(r"\bimul\b", asm))
                self.assertGreaterEqual(sqrtsd_count, 5)
                self.assertEqual(rdpru_count, 2)
                self.assertEqual(imul_count, n)
                # Verify critical window between the two rdpru instructions has zero shl/or ops.
                parts = re.split(r"\brdpru\b", asm)
                self.assertEqual(len(parts), 3)
                window = parts[1]
                self.assertNotRegex(window, r"\b(shl|or)\b")
                self.assertEqual(len(re.findall(r"\bimul\b", window)), n)

        # Also verify KVM rdtsc fallback window preserves exact fences & 18x imul without shl/or.
        asm_rdtsc = extract_symbol_disassembly(PROBE_BIN, "probe_once_rdtsc_n18")
        self.assertTrue(asm_rdtsc, msg="Missing symbol probe_once_rdtsc_n18 in objdump")
        self.assertGreaterEqual(len(re.findall(r"\bsqrtsd\b", asm_rdtsc)), 5)
        self.assertEqual(len(re.findall(r"\brdtsc\b", asm_rdtsc)), 2)
        parts_r = re.split(r"\brdtsc\b", asm_rdtsc)
        self.assertEqual(len(parts_r), 3)
        self.assertNotRegex(parts_r[1], r"\b(shl|or)\b")
        self.assertEqual(len(re.findall(r"\bimul\b", parts_r[1])), 18)

    def test_probe_invalid_args_and_cpuid_check(self) -> None:
        for bad in (["--n", "0"], ["--n", "31"], ["--mode", "unknown", "--out", "/dev/null"]):
            res = subprocess.run(
                [str(PROBE_BIN), *bad],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 2)

        chk = subprocess.run(
            [str(PROBE_BIN), "--check-rdpru"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertIn(chk.returncode, (0, 2))
        self.assertIn("rdpru_supported=", chk.stdout)

    def test_victim_workload_generates_randomised_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_csv = pathlib.Path(tmp) / "victim_labels.csv"
            res = subprocess.run(
                [
                    str(VICTIM_BIN),
                    "--trials",
                    "40",
                    "--class1-iters",
                    "250",
                    "--calibrate-equal-time",
                    "--out",
                    str(out_csv),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            with out_csv.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 40)
            labels = {int(r["label"]) for r in rows}
            self.assertEqual(labels, {0, 1})

    def test_rdtsc_and_realtime_clock_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            obs_csv = tmp_dir / "obs_rdtsc.csv"
            lbl_csv = tmp_dir / "lbl_realtime.csv"

            r_obs = subprocess.run(
                [
                    str(PROBE_BIN),
                    "--timer",
                    "rdtsc",
                    "--mode",
                    "observe",
                    "--n",
                    "18",
                    "--samples",
                    "25",
                    "--clock",
                    "realtime",
                    "--out",
                    str(obs_csv),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_obs.returncode, 0, msg=r_obs.stderr)
            with obs_csv.open(encoding="utf-8") as fh:
                obs_rows = list(csv.DictReader(fh))
            self.assertEqual(len(obs_rows), 25)
            self.assertGreater(int(obs_rows[0]["t_ns"]), 1_700_000_000_000_000_000)

            r_lbl = subprocess.run(
                [
                    str(VICTIM_BIN),
                    "--trials",
                    "20",
                    "--class1-iters",
                    "50",
                    "--clock",
                    "realtime",
                    "--out",
                    str(lbl_csv),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_lbl.returncode, 0, msg=r_lbl.stderr)
            with lbl_csv.open(encoding="utf-8") as fh:
                lbl_rows = list(csv.DictReader(fh))
            self.assertEqual(len(lbl_rows), 20)
            self.assertGreater(int(lbl_rows[0]["t_start_ns"]), 1_700_000_000_000_000_000)

    def test_objdump_preserves_victim_workload_chains(self) -> None:
        """Victim binary must preserve >=4 imul in Class 1 and >=4 addsd in Class 0."""
        asm1 = extract_symbol_disassembly(VICTIM_BIN, "run_class1_alu1")
        self.assertTrue(asm1, msg="Missing symbol run_class1_alu1 in objdump")
        self.assertGreaterEqual(len(re.findall(r"\bimul\b", asm1)), 4)

        asm0 = extract_symbol_disassembly(VICTIM_BIN, "run_class0_non_alu1")
        self.assertTrue(asm0, msg="Missing symbol run_class0_non_alu1 in objdump")
        self.assertGreaterEqual(len(re.findall(r"\baddsd\b", asm0)), 4)

    def test_probe_continuous_sigterm_flushes_clean_csv(self) -> None:
        """Continuous --samples 0 mode must stop cleanly on SIGTERM and flush valid CSV rows."""
        with tempfile.TemporaryDirectory() as tmp:
            out_csv = pathlib.Path(tmp) / "continuous.csv"
            proc = subprocess.Popen(
                [
                    str(PROBE_BIN),
                    "--timer",
                    "rdtsc",
                    "--mode",
                    "observe",
                    "--n",
                    "18",
                    "--samples",
                    "0",
                    "--out",
                    str(out_csv),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                time.sleep(0.15)
                proc.terminate()
                _, stderr = proc.communicate(timeout=5)
            except Exception:
                proc.kill()
                proc.wait()
                raise
            self.assertEqual(proc.returncode, 0, msg=stderr)
            with out_csv.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertGreaterEqual(len(rows), 1)
            self.assertIn("delta_aperf", rows[0])

    def test_probe_calibrate_and_duration_ms_modes(self) -> None:
        """Calibrate sweeps N=1..30 and --duration-ms bounds observe execution cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            cal_csv = tmp_dir / "cal.csv"
            r_cal = subprocess.run(
                [
                    str(PROBE_BIN),
                    "--timer",
                    "rdtsc",
                    "--mode",
                    "calibrate",
                    "--samples",
                    "5",
                    "--out",
                    str(cal_csv),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_cal.returncode, 0, msg=r_cal.stderr)
            with cal_csv.open(encoding="utf-8") as fh:
                cal_rows = list(csv.DictReader(fh))
            self.assertEqual(len(cal_rows), 30 * 5)
            self.assertEqual({int(r["n_muls"]) for r in cal_rows}, set(range(1, 31)))

            dur_csv = tmp_dir / "dur.csv"
            r_dur = subprocess.run(
                [
                    str(PROBE_BIN),
                    "--timer",
                    "rdtsc",
                    "--mode",
                    "observe",
                    "--n",
                    "18",
                    "--samples",
                    "5000000",
                    "--duration-ms",
                    "60",
                    "--out",
                    str(dur_csv),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_dur.returncode, 0, msg=r_dur.stderr)
            with dur_csv.open(encoding="utf-8") as fh:
                dur_rows = list(csv.DictReader(fh))
            self.assertGreaterEqual(len(dur_rows), 1)

    def test_victim_invalid_and_mutually_exclusive_args(self) -> None:
        for bad in (
            ["--class0-iters", "10", "--calibrate-equal-time", "--out", "/dev/null"],
            ["--class0-iters", "10", "--calibrate-only"],
            ["--trials", "-1", "--out", "/dev/null"],
        ):
            res = subprocess.run(
                [str(VICTIM_BIN), *bad],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 2, msg=f"Expected exit 2 for {bad}")

    def test_victim_calibrate_only_emits_class0_iters(self) -> None:
        res = subprocess.run(
            [str(VICTIM_BIN), "--calibrate-only", "--class1-iters", "250"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        m = re.search(r"calibrated_class0_iters=(\d+)", res.stdout)
        self.assertIsNotNone(m, msg=res.stdout)
        assert m is not None
        self.assertGreaterEqual(int(m.group(1)), 1)


if __name__ == "__main__":
    unittest.main()
