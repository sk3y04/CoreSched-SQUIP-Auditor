"""Offline validation tests for env/run_full_suite.sh and env/render_graphics.sh."""

import os
import pathlib
import subprocess
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SUITE_SCRIPT = REPO_ROOT / "env" / "run_full_suite.sh"
GRAPHICS_SCRIPT = REPO_ROOT / "env" / "render_graphics.sh"


class TestRunFullSuiteAndGraphicsScripts(unittest.TestCase):
    def test_bash_syntax_valid(self) -> None:
        for script in (SUITE_SCRIPT, GRAPHICS_SCRIPT):
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, msg=f"{script.name}: {res.stderr}")

    def test_help_exits_zero(self) -> None:
        res_suite = subprocess.run([str(SUITE_SCRIPT), "--help"], capture_output=True, text=True, check=False)
        self.assertEqual(res_suite.returncode, 0, msg=res_suite.stderr)
        for token in ("--repeats", "--perf-repeats", "--cooldown-sec", "--dry-run"):
            self.assertIn(token, res_suite.stdout)
        self.assertNotIn("http.server", res_suite.stdout)

        res_gfx = subprocess.run([str(GRAPHICS_SCRIPT), "--help"], capture_output=True, text=True, check=False)
        self.assertEqual(res_gfx.returncode, 0, msg=res_gfx.stderr)
        for token in ("--repeats", "--skip-analysis", "--open", "--dry-run"):
            self.assertIn(token, res_gfx.stdout)
        self.assertNotIn("http.server", res_gfx.stdout)

    def test_headless_suite_dry_run_10_repeats_omits_graphics(self) -> None:
        res = subprocess.run(
            [str(SUITE_SCRIPT), "--dry-run", "--repeats", "10"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        out = res.stdout
        for expected in (
            "b1_calibration_n1_30",
            "b2_native_unisolated",
            "b3_native_distinct",
            "b9_perf_4policy",
            "b4_kvm_smt_unisolated",
            "b5_kvm_h1_scope_thread",
            "b6_kvm_smt_distinct",
            "b7_kvm_smt_2vcpu",
            "b8a_kvm_same_l3",
            "b8b_kvm_cross_ccx",
            "meta-summary",
            "analyze-run",
            "compare-runs",
        ):
            self.assertIn(expected, out)
        for omitted in ("--plot", "infographic_generator.py", "build-gallery", "http.server"):
            self.assertNotIn(omitted, out)

    def test_render_graphics_dry_run_10_repeats_and_single_repeat(self) -> None:
        res10 = subprocess.run(
            [str(GRAPHICS_SCRIPT), "--dry-run", "--repeats", "10"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res10.returncode, 0, msg=res10.stderr)
        out10 = res10.stdout
        for expected in (
            "meta-summary",
            "overhead-summary",
            "compare-runs",
            "secondary-dashboard",
            "experiment-dashboard",
            "timeline-comparison",
            "distribution-comparison",
            "triangulation-dashboard",
            "matrix-scorecard",
            "perf-mechanism",
            "repeat-stability",
            "build-gallery",
            "b4_kvm_smt_unisolated_r01/observer_raw.csv.xz",
            "b4_kvm_smt_unisolated_r10/observer_raw.csv.xz",
            "b6_kvm_smt_distinct_r10/victim_labels.csv",
            "figures/report_gallery.html",
        ):
            self.assertIn(expected, out10)
        for omitted in ("vms-start", "run-experiment", "http.server"):
            self.assertNotIn(omitted, out10)

        res1 = subprocess.run(
            [str(GRAPHICS_SCRIPT), "--dry-run", "--repeats", "1"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res1.returncode, 0, msg=res1.stderr)
        self.assertIn("b4_kvm_smt_unisolated/observer_raw.csv.xz", res1.stdout)
        self.assertIn("b6_kvm_smt_distinct/observer_raw.csv.xz", res1.stdout)
        self.assertNotIn("b4_kvm_smt_unisolated_r01", res1.stdout)

    def test_render_graphics_skip_analysis_dry_run(self) -> None:
        res = subprocess.run(
            [str(GRAPHICS_SCRIPT), "--dry-run", "--skip-analysis"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        for omitted in ("meta-summary", "compare-runs", "overhead-summary"):
            self.assertNotIn(omitted, res.stdout)
        for present in ("triangulation-dashboard", "repeat-stability", "build-gallery"):
            self.assertIn(present, res.stdout)

    def test_non_debian_os_gate_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_os = pathlib.Path(tmp) / "os-release"
            fake_os.write_text('NAME="ExampleOS"\nID=exampleos\nVERSION_CODENAME=other\n', encoding="utf-8")
            env = dict(os.environ)
            env["OS_RELEASE_PATH"] = str(fake_os)
            res = subprocess.run([str(SUITE_SCRIPT)], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 2)
        self.assertIn("Debian 13 (trixie)", res.stderr)

    def test_invalid_arguments_fail_closed(self) -> None:
        for script, arg_list in (
            (SUITE_SCRIPT, ["--repeats", "0"]),
            (SUITE_SCRIPT, ["--perf-repeats", "0"]),
            (SUITE_SCRIPT, ["--cooldown-sec", "-1"]),
            (SUITE_SCRIPT, ["--unknown-flag"]),
            (SUITE_SCRIPT, ["--repeats"]),
            (GRAPHICS_SCRIPT, ["--repeats", "0"]),
            (GRAPHICS_SCRIPT, ["--unknown-flag"]),
            (GRAPHICS_SCRIPT, ["--repeats"]),
        ):
            res = subprocess.run([str(script), *arg_list], capture_output=True, text=True, check=False)
            self.assertEqual(
                res.returncode,
                2,
                msg=f"Expected exit 2 for {script.name} {arg_list}, got {res.returncode}",
            )


if __name__ == "__main__":
    unittest.main()
