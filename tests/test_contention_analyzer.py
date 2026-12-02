"""Unit and statistical fixture tests for Module 3A (analysis/contention_analyzer.py)."""

import csv
import json
import pathlib
import random
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "analysis"))

try:
    from scipy import stats
    import contention_analyzer as ca  # noqa: E402

    HAS_SCI_STACK = True
    _SCI_IMPORT_ERROR = ""
except ImportError as exc:
    stats = None  # type: ignore
    ca = None  # type: ignore
    HAS_SCI_STACK = False
    _SCI_IMPORT_ERROR = str(exc)


@unittest.skipUnless(
    HAS_SCI_STACK,
    f"Requires Debian 13.8.0 scientific stack (numpy/scipy/pandas/sklearn): {_SCI_IMPORT_ERROR}",
)
class TestContentionAnalyzer(unittest.TestCase):
    def test_welch_t_matches_scipy_ttest_ind(self) -> None:
        rng = random.Random(123)
        c0 = [rng.gauss(42.5, 7.3) for _ in range(150)]
        c1 = [rng.gauss(46.0, 8.1) for _ in range(140)]
        t_val = ca.welch_t_statistic(c0, c1)
        scipy_t = float(stats.ttest_ind(c1, c0, equal_var=False).statistic)
        self.assertAlmostEqual(t_val, scipy_t, places=9)

    def test_leaky_run_with_interrupt_outliers_triggers_dudect_and_mi(self) -> None:
        rng = random.Random(7)
        rows = []
        for idx in range(400):
            lbl = idx % 2
            base = rng.gauss(25.0, 2.0) if lbl == 0 else rng.gauss(55.0, 2.5)
            # Inject 5% OS IRQ right-tail spikes that hurt uncropped variance.
            if idx % 20 == 0:
                base += 800.0
            rows.append((idx, lbl, round(base, 3)))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            obs_csv = tmp_dir / "observer_raw.csv"
            lbl_csv = tmp_dir / "victim_labels.csv"
            with obs_csv.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["trial_id", "delta_aperf"])
                for idx, _, val in rows:
                    w.writerow([idx, val])
            with lbl_csv.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["trial_id", "label"])
                for idx, lbl, _ in rows:
                    w.writerow([idx, lbl])

            out_uniso = tmp_dir / "uniso.json"
            rc_uniso = ca.main(
                [
                    "analyze-run",
                    "--samples-csv",
                    str(obs_csv),
                    "--labels-csv",
                    str(lbl_csv),
                    "--mode",
                    "unisolated",
                    "--permutations",
                    "200",
                    "--out-json",
                    str(out_uniso),
                ]
            )
            self.assertEqual(rc_uniso, 0)
            res = json.loads(out_uniso.read_text())
            self.assertGreater(res["welch_dudect"]["max_abs_welch_t"], 10.0)
            self.assertGreater(res["heldout_classification"]["balanced_accuracy"], 0.90)
            self.assertGreater(res["permutation_baseline"]["mi_corrected_bits"], 0.30)
            self.assertLess(res["permutation_baseline"]["perm_bal_acc_ci95_high"], 0.65)

            # Same leaky distribution under `--mode isolated` MUST fail with exit code 1.
            rc_iso = ca.main(
                [
                    "analyze-run",
                    "--samples-csv",
                    str(obs_csv),
                    "--labels-csv",
                    str(lbl_csv),
                    "--mode",
                    "isolated",
                    "--permutations",
                    "100",
                ]
            )
            self.assertEqual(rc_iso, 1)

    def test_null_isolated_run_passes_isolated_and_fails_positive_control(self) -> None:
        rng = random.Random(99)
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = pathlib.Path(tmp) / "null_run.csv"
            with csv_path.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["label", "delta_aperf"])
                for idx in range(400):
                    w.writerow([idx % 2, round(rng.gauss(26.0, 2.0), 3)])

            out_iso = pathlib.Path(tmp) / "iso.json"
            rc_iso = ca.main(
                [
                    "analyze-run",
                    "--samples-csv",
                    str(csv_path),
                    "--mode",
                    "isolated",
                    "--permutations",
                    "200",
                    "--out-json",
                    str(out_iso),
                ]
            )
            self.assertEqual(rc_iso, 0)
            res = json.loads(out_iso.read_text())
            self.assertLessEqual(res["welch_dudect"]["max_abs_welch_t"], 4.5)
            self.assertLess(res["permutation_baseline"]["mi_corrected_bits"], 0.05)

            # Positive control failure (Risk R2): no signal in unisolated mode -> exit 2!
            rc_pos = ca.main(
                [
                    "analyze-run",
                    "--samples-csv",
                    str(csv_path),
                    "--mode",
                    "unisolated",
                    "--permutations",
                    "50",
                ]
            )
            self.assertEqual(rc_pos, 2)

    def test_meta_summary_and_tampered_manifest_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            out_csv = tmp_dir / "secondary_meta_summary.csv"
            rc = ca.main(
                [
                    "meta-summary",
                    "--secondary-dir",
                    str(REPO_ROOT / "data" / "raw" / "secondary"),
                    "--out-csv",
                    str(out_csv),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(out_csv.exists())
            with out_csv.open("r", encoding="utf-8", newline="") as fh:
                meta_rows = list(csv.DictReader(fh))
            cats = {r["category"] for r in meta_rows}
            for req_cat in (
                "channel_leakage",
                "mitigation_overhead",
                "multi_trace_scaling",
                "scheduler_capacity",
                "methodology_benchmark",
            ):
                self.assertIn(req_cat, cats)

            # Hostile manifest tampering test: corrupt checksum must fail closed (exit 2).
            bad_sec = tmp_dir / "bad_sec"
            bad_sec.mkdir()
            (bad_sec / "squip_and_smt_channels.csv").write_text("a,b\n1,2\n", encoding="utf-8")
            (bad_sec / "manifest.json").write_text(
                json.dumps({"files": {"squip_and_smt_channels.csv": "0" * 64}}),
                encoding="utf-8",
            )
            rc_bad = ca.main(
                [
                    "meta-summary",
                    "--secondary-dir",
                    str(bad_sec),
                    "--out-csv",
                    str(tmp_dir / "unused.csv"),
                ]
            )
            self.assertEqual(rc_bad, 2)

    def test_overhead_summary_flags_light_load_regime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            perf_csv = tmp_dir / "perf.csv"
            with perf_csv.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["policy", "repeat", "total_threads", "duration_ms"])
                for r in range(5):
                    w.writerow(["baseline_cookie0", r, 4, 100.0 + r])
                    w.writerow(["distinct_cookies", r, 4, 120.0 + r])
            out_csv = tmp_dir / "summary.csv"
            rc = ca.main(
                [
                    "overhead-summary",
                    "--perf-csv",
                    str(perf_csv),
                    "--n-cpus",
                    "32",
                    "--out-csv",
                    str(out_csv),
                ]
            )
            self.assertEqual(rc, 0)
            with out_csv.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["light_load_regime"], "true")

    def test_timestamp_window_alignment_joins_observer_probes_into_victim_trials(self) -> None:
        """Observer `sample_id,t_ns,delta_aperf` buckets cleanly into victim `[t_start_ns, t_end_ns]`."""
        rng = random.Random(17)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            obs_csv = tmp_dir / "observer_raw.csv"
            lbl_csv = tmp_dir / "victim_labels.csv"
            with obs_csv.open("w", newline="", encoding="utf-8") as ofh, lbl_csv.open(
                "w", newline="", encoding="utf-8"
            ) as lfh:
                ow = csv.writer(ofh)
                lw = csv.writer(lfh)
                ow.writerow(["sample_id", "t_ns", "delta_aperf"])
                lw.writerow(["trial_id", "label", "duration_ns", "t_start_ns", "t_end_ns"])
                sid = 0
                for tid in range(120):
                    lbl = tid % 2
                    t_start = tid * 10_000
                    t_end = t_start + 8_000
                    lw.writerow([tid, lbl, 8_000, t_start, t_end])
                    for p in range(3):
                        val = rng.gauss(24.0, 1.5) if lbl == 0 else rng.gauss(48.0, 2.0)
                        ow.writerow([sid, t_start + 1_000 + p * 2_000, round(val, 3)])
                        sid += 1

            out_json = tmp_dir / "aligned.json"
            rc = ca.main(
                [
                    "analyze-run",
                    "--samples-csv",
                    str(obs_csv),
                    "--labels-csv",
                    str(lbl_csv),
                    "--mode",
                    "unisolated",
                    "--permutations",
                    "100",
                    "--out-json",
                    str(out_json),
                ]
            )
            self.assertEqual(rc, 0)
            res = json.loads(out_json.read_text())
            self.assertEqual(res["sample_counts"]["total"], 120)
            self.assertGreater(res["welch_dudect"]["max_abs_welch_t"], 10.0)
            self.assertGreater(res["heldout_classification"]["balanced_accuracy"], 0.95)

    def test_mismatched_row_count_without_timestamps_or_trial_id_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            obs_csv = tmp_dir / "obs.csv"
            lbl_csv = tmp_dir / "lbl.csv"
            obs_csv.write_text("sample_id,delta_aperf\n0,20\n1,21\n2,22\n", encoding="utf-8")
            lbl_csv.write_text("id,label\n0,0\n1,1\n", encoding="utf-8")
            rc = ca.main(
                [
                    "analyze-run",
                    "--samples-csv",
                    str(obs_csv),
                    "--labels-csv",
                    str(lbl_csv),
                    "--mode",
                    "unisolated",
                ]
            )
            self.assertEqual(rc, 2)

    def test_calibrate_summary_detects_zen3_alu1_knee(self) -> None:
        rng = random.Random(101)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            cal_csv = tmp_dir / "calibration_n1_30.csv"
            with cal_csv.open("w", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["n_muls", "sample_id", "delta_aperf"])
                for n in range(1, 31):
                    # Sharp back-end stall knee at N = 23 (Zen 3 ALU1 watermark + rdpru latency).
                    base = (28 + 3 * n) if n < 23 else (140 + 6 * (n - 23))
                    for sid in range(25):
                        w.writerow([n, sid, base + int(rng.randint(0, 3))])
            out_json = tmp_dir / "cal_summary.json"
            out_csv = tmp_dir / "cal_summary.csv"
            rc = ca.main(
                [
                    "calibrate-summary",
                    "--calibrate-csv",
                    str(cal_csv),
                    "--out-json",
                    str(out_json),
                    "--out-csv",
                    str(out_csv),
                ]
            )
            self.assertEqual(rc, 0)
            res = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(res["detected_knee_n_muls"], 23)
            self.assertTrue(res["expected_zen3_knee_match"])
            self.assertEqual(len(res["points"]), 30)
            self.assertTrue(out_csv.exists())

    def test_guard_frac_trims_corrupted_window_boundary_probes(self) -> None:
        rng = random.Random(314)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            obs_csv = tmp_dir / "obs.csv"
            lbl_csv = tmp_dir / "lbl.csv"
            with obs_csv.open("w", newline="", encoding="utf-8") as ofh, lbl_csv.open(
                "w", newline="", encoding="utf-8"
            ) as lfh:
                ow = csv.writer(ofh)
                lw = csv.writer(lfh)
                ow.writerow(["sample_id", "t_ns", "delta_aperf"])
                lw.writerow(["trial_id", "label", "duration_ns", "t_start_ns", "t_end_ns"])
                sid = 0
                for tid in range(100):
                    lbl = tid % 2
                    t0 = tid * 10_000
                    t1 = t0 + 10_000
                    lw.writerow([tid, lbl, 10_000, t0, t1])
                    # Inject massive reversed boundary noise at t0+200 (2%) and t0+9800 (98%),
                    # while interior probes (20%..80%) carry the clean true class separation.
                    ow.writerow([sid, t0 + 200, 900.0 if lbl == 0 else 5.0])
                    sid += 1
                    for pos in (3_000, 5_000, 7_000):
                        val = rng.gauss(25.0, 1.0) if lbl == 0 else rng.gauss(65.0, 1.0)
                        ow.writerow([sid, t0 + pos, round(val, 3)])
                        sid += 1
                    ow.writerow([sid, t0 + 9_800, 900.0 if lbl == 0 else 5.0])
                    sid += 1

            out_json = tmp_dir / "guarded.json"
            rc = ca.main(
                [
                    "analyze-run",
                    "--samples-csv",
                    str(obs_csv),
                    "--labels-csv",
                    str(lbl_csv),
                    "--mode",
                    "unisolated",
                    "--guard-frac",
                    "0.15",
                    "--permutations",
                    "100",
                    "--out-json",
                    str(out_json),
                ]
            )
            self.assertEqual(rc, 0)
            res = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertGreater(res["welch_dudect"]["max_abs_welch_t"], 20.0)
            self.assertGreater(res["heldout_classification"]["balanced_accuracy"], 0.95)

    def test_real_divide_and_surrender_raw_timings(self) -> None:
        """Run full statistical pipeline on real upstream DIV-SMT 10k timings slice."""
        timings_csv = REPO_ROOT / "data" / "raw" / "secondary" / "divide_and_surrender_timings_10k.csv"
        with tempfile.TemporaryDirectory() as tmp:
            out_json = pathlib.Path(tmp) / "div_smt.json"
            rc = ca.main(
                [
                    "analyze-run",
                    "--samples-csv",
                    str(timings_csv),
                    "--mode",
                    "unisolated",
                    "--permutations",
                    "200",
                    "--out-json",
                    str(out_json),
                ]
            )
            self.assertEqual(rc, 0)
            res = json.loads(out_json.read_text())
            self.assertEqual(res["sample_counts"]["total"], 10000)
            self.assertGreater(res["welch_dudect"]["max_abs_welch_t"], 10.0)
            self.assertGreater(res["heldout_classification"]["balanced_accuracy"], 0.60)
            self.assertGreater(
                res["heldout_classification"]["balanced_accuracy"],
                res["permutation_baseline"]["perm_bal_acc_ci95_high"],
            )
            self.assertGreater(res["permutation_baseline"]["mi_corrected_bits"], 0.05)
            self.assertIn("mi_effective_bins", res["permutation_baseline"])
            self.assertIn("mi_miller_madow_bias_bits", res["permutation_baseline"])
            self.assertIn("mi_perm_ci95_high_bits", res["permutation_baseline"])
            self.assertIn("mi_perm_p_value", res["permutation_baseline"])

    def test_dudect_thresholds_reach_high_tail_and_sorted(self) -> None:
        thrs = ca.dudect_percentile_thresholds(40)
        self.assertEqual(len(thrs), 40)
        self.assertEqual(thrs, sorted(thrs))
        self.assertGreater(thrs[-1], 0.999)

    def test_meta_summary_handles_empty_throughput_rows_without_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            sec = tmp_dir / "secondary"
            sec.mkdir()
            # Copy verified secondary CSVs and check meta-summary output skips empty primary_value safely.
            for fname in (
                "squip_and_smt_channels.csv",
                "mitigation_overheads.csv",
                "divide_and_surrender_smt.csv",
                "divide_and_surrender_timings_10k.csv",
                "divide_and_surrender_accuracy_curve.csv",
                "scheduler_and_methodology_benchmarks.csv",
                "manifest.json",
            ):
                (sec / fname).write_bytes((REPO_ROOT / "data" / "raw" / "secondary" / fname).read_bytes())
            out_csv = tmp_dir / "meta.csv"
            rc = ca.main(["meta-summary", "--secondary-dir", str(sec), "--out-csv", str(out_csv)])
            self.assertEqual(rc, 0)
            with out_csv.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            empty_rows = [r for r in rows if not r["primary_value"]]
            self.assertGreaterEqual(len(empty_rows), 1)

    def test_overhead_summary_aggregates_perf_counters_and_ipc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            perf_csv = tmp_dir / "perf_policies.csv"
            with perf_csv.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["policy", "repeat", "total_threads", "duration_ms", "task_clock_ms", "context_switches", "cpu_migrations", "cycles", "instructions"])
                w.writerow(["baseline_cookie0", 1, 2, 100.0, 200.0, 10, 0, 400000000, 600000000])
                w.writerow(["distinct_cookies", 1, 2, 115.0, 190.0, 45, 1, 380000000, 570000000])
            out_csv = tmp_dir / "perf_summary.csv"
            rc = ca.main(["overhead-summary", "--perf-csv", str(perf_csv), "--n-cpus", "32", "--out-csv", str(out_csv)])
            self.assertEqual(rc, 0)
            with out_csv.open(encoding="utf-8") as fh:
                rows = {r["policy"]: r for r in csv.DictReader(fh)}
            self.assertEqual(float(rows["distinct_cookies"]["overhead_vs_baseline_pct"]), 15.0)
            self.assertAlmostEqual(float(rows["distinct_cookies"]["median_task_clock_ms"]), 190.0, places=2)
            self.assertAlmostEqual(float(rows["distinct_cookies"]["median_ipc"]), 1.5, places=3)
            self.assertAlmostEqual(float(rows["distinct_cookies"]["cpu_utilization_ratio"]), 190.0 / 115.0, places=3)

    def test_nan_and_inf_samples_rejected_fail_closed(self) -> None:
        """NaN/Inf timing values must raise/exit 2 rather than silently poisoning statistics."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            nan_csv = tmp_dir / "nan_obs.csv"
            nan_csv.write_text("label,delta_aperf\n0,10.0\n1,nan\n", encoding="utf-8")
            rc = ca.main(["analyze-run", "--samples-csv", str(nan_csv), "--mode", "isolated"])
            self.assertEqual(rc, 2)

            inf_cal = tmp_dir / "inf_cal.csv"
            inf_cal.write_text("n_muls,sample_id,delta_aperf\n1,0,inf\n", encoding="utf-8")
            rc_cal = ca.main(["calibrate-summary", "--calibrate-csv", str(inf_cal)])
            self.assertEqual(rc_cal, 2)

    @staticmethod
    def _build_fake_matplotlib() -> tuple[dict, list[dict]]:
        import types

        captured: list[dict] = []

        class FakeBar:
            def __init__(self, x: float) -> None:
                self._x = x

            def get_x(self) -> float:
                return self._x

            def get_width(self) -> float:
                return 0.8

        class FakeAx:
            def __init__(self) -> None:
                self.record: dict = {
                    "bars": 0,
                    "barh": 0,
                    "plots": 0,
                    "plot_styles": [],
                    "yticks": [],
                    "yticklabels": [],
                    "title": "",
                }
                captured.append(self.record)

            def bar(self, xs, _ys, **_kw):
                self.record["bars"] += 1
                return [FakeBar(float(x) - 0.4) for x in xs]

            def barh(self, ys, _vals, **_kw):
                self.record["barh"] += len(list(ys))

            def plot(self, *_a, **kw):
                self.record["plots"] += 1
                if "color" in kw or "marker" in kw:
                    self.record["plot_styles"].append((kw.get("color"), kw.get("marker")))

            def scatter(self, *_a, **_kw):
                pass

            def text(self, *_a, **_kw):
                pass

            def fill_between(self, *_a, **_kw):
                pass

            def axhline(self, *_a, **_kw):
                pass

            def axvline(self, *_a, **_kw):
                pass

            def set_yticks(self, ys):
                self.record["yticks"] = list(ys)

            def set_yticklabels(self, lbls, **_kw):
                self.record["yticklabels"] = list(lbls)

            def set_xticks(self, *_a, **_kw):
                pass

            def set_xticklabels(self, *_a, **_kw):
                pass

            def set_xscale(self, *_a, **_kw):
                pass

            def set_yscale(self, *_a, **_kw):
                pass

            def set_xlim(self, *_a, **_kw):
                pass

            def set_ylim(self, *_a, **_kw):
                pass

            def set_xlabel(self, *_a, **_kw):
                pass

            def set_ylabel(self, *_a, **_kw):
                pass

            def set_title(self, title, **_kw):
                self.record["title"] = title

            def legend(self, *_a, **_kw):
                pass

            def grid(self, *_a, **_kw):
                pass

            def twinx(self):
                return FakeAx()

            def get_legend_handles_labels(self):
                return ([], [])

        class FakeFig:
            def suptitle(self, *_a, **_kw):
                pass

            def tight_layout(self, **_kw):
                pass

            def savefig(self, path, format="pdf", **_kw):
                pathlib.Path(path).write_bytes(b"%PDF-1.4\n%fake\n")

        def fake_subplots(nrows=1, ncols=1, **_kw):
            if nrows == 1 and ncols == 1:
                return FakeFig(), FakeAx()
            if nrows == 1:
                return FakeFig(), [FakeAx() for _ in range(ncols)]
            return FakeFig(), [[FakeAx() for _ in range(ncols)] for _ in range(nrows)]

        plt_mod = types.ModuleType("matplotlib.pyplot")
        plt_mod.subplots = fake_subplots
        plt_mod.close = lambda _fig: None

        patches_mod = types.ModuleType("matplotlib.patches")
        patches_mod.Patch = lambda **_kw: object()

        mpl_mod = types.ModuleType("matplotlib")
        mpl_mod.use = lambda _backend: None
        mpl_mod.pyplot = plt_mod
        mpl_mod.patches = patches_mod

        return {
            "matplotlib": mpl_mod,
            "matplotlib.pyplot": plt_mod,
            "matplotlib.patches": patches_mod,
        }, captured

    def test_compare_runs_and_all_plots_with_mock_matplotlib(self) -> None:
        """Exercise meta-summary unique labels, compare-runs, overhead, and knee plots."""
        from unittest import mock

        fake_mods, captured = self._build_fake_matplotlib()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            eval_a = tmp_dir / "eval_a.json"
            eval_b = tmp_dir / "eval_b.json"
            ov_b = tmp_dir / "overlap_b.json"
            sample_curve = [{"percentile": 0.9, "cutoff_value": 40.0, "n0": 90, "n1": 90, "welch_t": 8.5}]
            eval_a.write_text(
                json.dumps(
                    {
                        "mode": "unisolated",
                        "verdict": "POSITIVE_CONTROL_CONFIRMED",
                        "sample_counts": {"total": 200},
                        "welch_dudect": {"max_abs_welch_t": 8.5, "curve": sample_curve},
                        "heldout_classification": {"balanced_accuracy": 0.78, "roc_auc": 0.85, "f1_score": 0.77, "ber": 0.22},
                        "permutation_baseline": {
                            "perm_bal_acc_ci95_low": 0.45,
                            "perm_bal_acc_ci95_high": 0.55,
                            "perm_p_value": 0.000999,
                            "mi_corrected_bits": 0.12,
                            "mi_miller_madow_bias_bits": 0.01,
                        },
                        "distribution_diagnostics": {"ks_statistic": 0.75, "cohens_d": 1.8, "mannwhitney_p_value": 0.0, "median_shift": 10.0},
                    }
                ),
                encoding="utf-8",
            )
            eval_b.write_text(
                json.dumps(
                    {
                        "mode": "isolated",
                        "verdict": "ISOLATION_VERIFIED",
                        "sample_counts": {"total": 200},
                        "welch_dudect": {"max_abs_welch_t": 0.8, "curve": [{"percentile": 0.9, "cutoff_value": 30.0, "n0": 90, "n1": 90, "welch_t": 0.8}]},
                        "heldout_classification": {"balanced_accuracy": 0.50, "roc_auc": 0.51, "f1_score": 0.49, "ber": 0.50},
                        "permutation_baseline": {
                            "perm_bal_acc_ci95_low": 0.45,
                            "perm_bal_acc_ci95_high": 0.55,
                            "perm_p_value": 0.52,
                            "mi_corrected_bits": 0.0,
                            "mi_miller_madow_bias_bits": 0.01,
                        },
                        "distribution_diagnostics": {"ks_statistic": 0.05, "cohens_d": -0.02, "mannwhitney_p_value": 0.81, "median_shift": 0.0},
                        "alignment_diagnostics": {"victim_equal_time_check": {"max_abs_welch_t": 1.5, "equal_time_passed": True}},
                    }
                ),
                encoding="utf-8",
            )
            ov_b.write_text(
                json.dumps(
                    {
                        "overlap": {"concurrent_overlap_pct": 0.0},
                        "forced_idle": {"forced_idle_pct": 99.9},
                        "cadence": {"median_slice_ms": 4.0},
                        "case_d": {"total_transitions": 42, "runnable_preemptions_to_idle": 20, "voluntary_sleep_to_idle": 1},
                    }
                ),
                encoding="utf-8",
            )

            out_csv = tmp_dir / "compare.csv"
            out_full_csv = tmp_dir / "compare_full.csv"
            out_md = tmp_dir / "table53.md"
            fig1 = tmp_dir / "fig1.pdf"
            fig3 = tmp_dir / "fig3.pdf"
            fig4 = tmp_dir / "fig4.pdf"
            fig5 = tmp_dir / "fig5.pdf"
            perf_csv = tmp_dir / "perf.csv"
            perf_csv.write_text(
                "policy,repeat,total_threads,duration_ms,task_clock_ms,context_switches,cpu_migrations,cycles,instructions\n"
                "baseline_cookie0,0,2,100.0,100.0,10,0,1000,1500\n"
                "distinct_cookies,0,2,120.0,110.0,50,1,1200,1600\n",
                encoding="utf-8",
            )
            cal_csv = tmp_dir / "cal.csv"
            cal_csv.write_text("n_muls,sample_id,delta_aperf\n22,0,40\n23,0,120\n", encoding="utf-8")

            with mock.patch.dict(sys.modules, fake_mods):
                self.assertEqual(
                    ca.main(["meta-summary", "--secondary-dir", str(REPO_ROOT / "data" / "raw" / "secondary"), "--out-csv", str(tmp_dir / "meta.csv"), "--plot", str(fig1)]),
                    0,
                )
                self.assertEqual(
                    ca.main(
                        [
                            "compare-runs",
                            "--run",
                            f"B4 Unisolated={eval_a}",
                            "--run",
                            f"B6 Isolated={eval_b}",
                            "--overlap",
                            f"B6 Isolated={ov_b}",
                            "--out-csv",
                            str(out_csv),
                            "--out-full-csv",
                            str(out_full_csv),
                            "--out-md",
                            str(out_md),
                            "--plot",
                            str(fig3),
                        ]
                    ),
                    0,
                )
                self.assertEqual(
                    ca.main(["overhead-summary", "--perf-csv", str(perf_csv), "--n-cpus", "32", "--out-csv", str(tmp_dir / "perf_sum.csv"), "--plot", str(fig4)]),
                    0,
                )
                self.assertEqual(
                    ca.main(["calibrate-summary", "--calibrate-csv", str(cal_csv), "--out-json", str(tmp_dir / "cal.json"), "--plot", str(fig5)]),
                    0,
                )

            for pdf in (fig1, fig3, fig4, fig5):
                self.assertTrue(pdf.is_file())
            with out_csv.open(encoding="utf-8") as fh:
                std_cols = csv.DictReader(fh).fieldnames or []
            self.assertEqual(len(std_cols), 13)
            with out_full_csv.open(encoding="utf-8") as fh:
                full_rows = list(csv.DictReader(fh))
            self.assertEqual(len(full_rows), 2)
            for col in ("roc_auc", "ks_statistic", "cohens_d", "forced_idle_pct", "runnable_preemptions_to_idle"):
                self.assertIn(col, full_rows[0])
            self.assertEqual(full_rows[1]["runnable_preemptions_to_idle"], "20")
            self.assertEqual(full_rows[1]["victim_equal_time_passed"], "true")
            md_txt = out_md.read_text(encoding="utf-8")
            self.assertIn("**B6 Isolated**", md_txt)
            self.assertIn("42", md_txt)
            # Unique y-tick labels prevent AMD Zen 2 vs Intel Skylake label collisions.
            fig1_ax = captured[0]
            self.assertEqual(len(fig1_ax["yticklabels"]), len(set(fig1_ax["yticklabels"])))
            self.assertGreater(len(fig1_ax["yticks"]), 25)
            self.assertEqual(captured[1]["plots"], 2)

    def test_prefix_sum_dudect_matches_direct_welford_and_computes_ks_cohens_d(self) -> None:
        rng = random.Random(2026)
        c0 = [rng.gauss(10000.0, 4.0) for _ in range(300)] + [50000.0] * 10
        c1 = [rng.gauss(10012.0, 4.0) for _ in range(300)] + [50000.0] * 10
        sweep = ca.dudect_welch_sweep(c0, c1, num_thresholds=40)
        for pt in sweep["curve"]:
            cutoff = pt["cutoff_value"]
            sub0 = [v for v in c0 if v <= cutoff]
            sub1 = [v for v in c1 if v <= cutoff]
            direct_t = round(ca.welch_t_statistic(sub0, sub1), 6)
            self.assertAlmostEqual(pt["welch_t"], direct_t, delta=1e-5)

        x_vals = c0 + c1
        y_vals = [0] * len(c0) + [1] * len(c1)
        res = ca.analyze_binary_leakage(x_vals, y_vals, mode="unisolated", permutations=50, seed=7)
        diag = res["distribution_diagnostics"]
        self.assertGreater(diag["ks_statistic"], 0.5)
        self.assertLess(diag["ks_approx_p_value"], 1e-4)
        self.assertAlmostEqual(diag["median_shift"], 12.0, delta=2.0)
        self.assertGreater(diag["cohens_d"], 0.0)
        self.assertGreater(diag["welch_df"], 50.0)

    def test_high_volume_50k_streaming_timestamp_alignment(self) -> None:
        """Stream 50,000 monotonic observer probes into 500 victim windows cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            obs_csv = tmp_dir / "obs_50k.csv"
            lbl_csv = tmp_dir / "lbl_500.csv"
            with obs_csv.open("w", newline="", encoding="utf-8") as ofh:
                w = csv.writer(ofh)
                w.writerow(["sample_id", "t_ns", "delta_aperf"])
                for i in range(50_000):
                    w.writerow([i, i * 100, 40 + (i % 5)])
            with lbl_csv.open("w", newline="", encoding="utf-8") as lfh:
                lw = csv.writer(lfh)
                lw.writerow(["trial_id", "label", "duration_ns", "t_start_ns", "t_end_ns"])
                for t in range(500):
                    t0 = t * 10_000
                    lw.writerow([t, t % 2, 10_000, t0, t0 + 9_900])

            x_vals, y_vals, diag = ca.load_run_samples_with_diagnostics(obs_csv, lbl_csv, guard_frac=0.1)
            self.assertEqual(len(x_vals), 500)
            self.assertEqual(len(y_vals), 500)
            self.assertEqual(diag["join_mode"], "timestamp_window")
            self.assertEqual(diag["matched_trials"], 500)
            self.assertGreater(diag["mean_probes_per_trial"], 75.0)

    def test_xz_compressed_csv_and_max_rows_per_class_streaming(self) -> None:
        import lzma

        rng = random.Random(909)
        with tempfile.TemporaryDirectory() as tmp:
            xz_path = pathlib.Path(tmp) / "timings.csv.xz"
            with lzma.open(xz_path, "wt", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["ty", "time"])
                for i in range(400):
                    w.writerow(["fast", f"{rng.gauss(1000.0, 2.0):.2f}"])
                    w.writerow(["rand", f"{rng.gauss(1015.0, 2.0):.2f}"])

            out_json = pathlib.Path(tmp) / "xz_eval.json"
            rc = ca.main(
                [
                    "analyze-run",
                    "--samples-csv",
                    str(xz_path),
                    "--mode",
                    "unisolated",
                    "--max-rows-per-class",
                    "60",
                    "--permutations",
                    "40",
                    "--out-json",
                    str(out_json),
                ]
            )
            self.assertEqual(rc, 0)
            res = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(res["sample_counts"]["class0"], 60)
            self.assertEqual(res["sample_counts"]["class1"], 60)
            self.assertEqual(res["alignment_diagnostics"]["max_rows_per_class"], 60)
            self.assertGreater(res["welch_dudect"]["max_abs_welch_t"], 10.0)

    def test_victim_equal_time_dudect_audit_in_alignment_diagnostics(self) -> None:
        rng = random.Random(515)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            obs = tmp_dir / "obs.csv"
            lbl_ok = tmp_dir / "lbl_ok.csv"
            lbl_bad = tmp_dir / "lbl_bad.csv"
            with obs.open("w", newline="", encoding="utf-8") as ofh, lbl_ok.open("w", newline="", encoding="utf-8") as l1, lbl_bad.open("w", newline="", encoding="utf-8") as l2:
                ow, w1, w2 = csv.writer(ofh), csv.writer(l1), csv.writer(l2)
                ow.writerow(["trial_id", "delta_aperf"])
                w1.writerow(["trial_id", "label", "duration_ns"])
                w2.writerow(["trial_id", "label", "duration_ns"])
                for i in range(80):
                    y = i % 2
                    ow.writerow([i, 40.0 + rng.gauss(0.0, 1.0)])
                    w1.writerow([i, y, 100_000.0 + rng.gauss(0.0, 50.0)])
                    bad_dur = (100_000.0 if y == 0 else 150_000.0) + rng.gauss(0.0, 50.0)
                    w2.writerow([i, y, bad_dur])

            _, _, d_ok = ca.load_run_samples_with_diagnostics(obs, lbl_ok)
            _, _, d_bad = ca.load_run_samples_with_diagnostics(obs, lbl_bad)
            self.assertTrue(d_ok["victim_equal_time_check"]["checked"])
            self.assertTrue(d_ok["victim_equal_time_check"]["equal_time_passed"])
            self.assertTrue(d_bad["victim_equal_time_check"]["checked"])
            self.assertFalse(d_bad["victim_equal_time_check"]["equal_time_passed"])
            self.assertGreater(d_bad["victim_equal_time_check"]["max_abs_welch_t"], 4.5)

            # analyze-run must fail closed (exit 2) on victim equal-time failure unless overridden.
            bad_json = tmp_dir / "bad_vet.json"
            self.assertEqual(
                ca.main(
                    [
                        "analyze-run",
                        "--samples-csv",
                        str(obs),
                        "--labels-csv",
                        str(lbl_bad),
                        "--mode",
                        "isolated",
                        "--permutations",
                        "20",
                        "--out-json",
                        str(bad_json),
                    ]
                ),
                2,
            )
            bad_res = json.loads(bad_json.read_text(encoding="utf-8"))
            self.assertEqual(bad_res["verdict"], "INCONCLUSIVE_VICTIM_TIMING_LEAK")
            self.assertEqual(
                ca.main(
                    [
                        "analyze-run",
                        "--samples-csv",
                        str(obs),
                        "--labels-csv",
                        str(lbl_bad),
                        "--mode",
                        "isolated",
                        "--permutations",
                        "20",
                        "--allow-unequal-victim-time",
                    ]
                ),
                0,
            )

    def test_window_agg_median_resists_vmexit_spike(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            obs = tmp_dir / "obs.csv"
            lbl = tmp_dir / "lbl.csv"
            with obs.open("w", newline="", encoding="utf-8") as ofh, lbl.open("w", newline="", encoding="utf-8") as lfh:
                ow, lw = csv.writer(ofh), csv.writer(lfh)
                ow.writerow(["sample_id", "t_ns", "delta_aperf"])
                lw.writerow(["trial_id", "label", "duration_ns", "t_start_ns", "t_end_ns"])
                t0 = 1_000_000
                lw.writerow([0, 0, 10_000, t0, t0 + 10_000])
                for s, val in enumerate((25.0, 26.0, 25.5, 25.2, 50_000.0)):
                    ow.writerow([s, t0 + 2_000 + s * 1_500, val])
            x_med, _, diag_med = ca.load_run_samples_with_diagnostics(obs, lbl, window_agg="median")
            x_mean, _, diag_mean = ca.load_run_samples_with_diagnostics(obs, lbl, window_agg="mean")
            self.assertEqual(diag_med["window_agg"], "median")
            self.assertEqual(diag_mean["window_agg"], "mean")
            self.assertLess(x_med[0], 30.0)
            self.assertGreater(x_mean[0], 1_000.0)

    def test_scientific_stack_metadata_roc_auc_and_nonparametric_metrics(self) -> None:
        rng = random.Random(77)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            csv_p = tmp_dir / "run.csv"
            with csv_p.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(["label", "delta_aperf"])
                for i in range(100):
                    y = i % 2
                    w.writerow([y, (50.0 if y else 35.0) + rng.gauss(0.0, 1.0)])

            out_json = tmp_dir / "sci.json"
            rc_sci = ca.main(
                [
                    "analyze-run",
                    "--samples-csv",
                    str(csv_p),
                    "--mode",
                    "unisolated",
                    "--permutations",
                    "40",
                    "--out-json",
                    str(out_json),
                ]
            )
            self.assertEqual(rc_sci, 0)
            res = json.loads(out_json.read_text(encoding="utf-8"))
            for pkg in ("numpy", "scipy", "pandas", "sklearn"):
                self.assertIn(pkg, res["scientific_stack"])
            self.assertGreater(res["heldout_classification"]["roc_auc"], 0.99)
            self.assertIn("welch_p_value", res["welch_dudect"])
            self.assertGreater(res["distribution_diagnostics"]["ks_statistic"], 0.8)
            self.assertIn("mannwhitney_u", res["distribution_diagnostics"])
            self.assertIn("mannwhitney_p_value", res["distribution_diagnostics"])

            # Non-binary float label (1.5) must fail closed with exit 2 rather than truncating.
            bad_lbl_csv = tmp_dir / "bad_lbl.csv"
            bad_lbl_csv.write_text("label,delta_aperf\n0,10.0\n1.5,20.0\n", encoding="utf-8")
            self.assertEqual(
                ca.main(["analyze-run", "--samples-csv", str(bad_lbl_csv), "--mode", "isolated"]),
                2,
            )

    def test_inspect_csv_streams_xz_and_fails_closed_on_corrupt_archive(self) -> None:
        import io
        import lzma
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            xz_path = tmp_dir / "timings.csv.xz"
            with lzma.open(xz_path, "wt", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["ty", "time"])
                w.writerow(["fast", "12500"])
                w.writerow(["rand", "12525"])
                w.writerow(["fast", "12510"])

            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = ca.main(["inspect-csv", "--csv", str(xz_path)])
            self.assertEqual(rc, 0)
            info = json.loads(buf.getvalue())
            self.assertEqual(info["columns"], ["ty", "time"])
            self.assertEqual(info["row_count"], 3)
            self.assertEqual(info["sample_first_row"], {"ty": "fast", "time": "12500"})

            bad_xz = tmp_dir / "corrupt.csv.xz"
            bad_xz.write_bytes(b"not-valid-xz-stream")
            self.assertEqual(ca.main(["inspect-csv", "--csv", str(bad_xz)]), 2)

    def test_compare_runs_fails_closed_on_incomplete_eval_and_7run_palette(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            bad_eval = tmp_dir / "inconclusive_eval.json"
            bad_eval.write_text(
                json.dumps({"schema_version": 1, "mode": "isolated", "verdict": "INCONCLUSIVE", "exit_code": 2}),
                encoding="utf-8",
            )
            self.assertEqual(ca.main(["compare-runs", "--run", f"Bad={bad_eval}"]), 2)

            fake_mods, captured = self._build_fake_matplotlib()
            runs = [
                (
                    f"Run {idx}",
                    {
                        "welch_dudect": {
                            "max_abs_welch_t": 1.0 + idx,
                            "curve": [{"percentile": 0.9, "welch_t": 1.0 + idx}],
                        }
                    },
                )
                for idx in range(7)
            ]
            fig_path = tmp_dir / "fig3_7runs.pdf"
            with mock.patch.dict(sys.modules, fake_mods):
                ca.render_compare_runs_plot(fig_path, runs)
            self.assertTrue(fig_path.is_file())
            self.assertEqual(captured[0]["plots"], 7)
            self.assertEqual(len(set(captured[0]["plot_styles"])), 7)

    def test_aggregate_evals_calibrations_and_compare_runs_consensus(self) -> None:
        """5-repeat consensus aggregation for evals, calibrations, and compare-runs tables/plots."""
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            eval_paths: list[pathlib.Path] = []
            ov_paths: list[pathlib.Path] = []
            cal_paths: list[pathlib.Path] = []
            for idx, (max_t, bal, mi_c, ov_pct, cd_n) in enumerate(
                [
                    (1.10, 0.48, 0.0000, 0.0004, 4940),
                    (1.49, 0.51, 0.0017, 0.0005, 4952),
                    (1.85, 0.52, 0.0025, 0.0007, 4960),
                    (1.30, 0.49, 0.0005, 0.0006, 4950),
                    (1.62, 0.50, 0.0012, 0.0003, 4948),
                ],
                start=1,
            ):
                rdir = tmp_dir / f"b6_r{idx:02d}"
                rdir.mkdir()
                ep = rdir / "eval.json"
                ep.write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "mode": "isolated",
                            "sample_counts": {"total": 1000, "class0": 500, "class1": 500},
                            "welch_dudect": {
                                "raw_welch_t": max_t * 0.5,
                                "max_abs_welch_t": max_t,
                                "signed_max_welch_t": max_t,
                                "best_crop_percentile": 0.9,
                                "leak_detected": False,
                                "strong_leak": False,
                                "welch_p_value": 0.25,
                                "curve": [
                                    {"percentile": 0.5, "cutoff_value": 37.0, "n0": 250, "n1": 250, "welch_t": max_t * 0.5},
                                    {"percentile": 0.9, "cutoff_value": 37.5, "n0": 450, "n1": 450, "welch_t": max_t},
                                ],
                            },
                            "heldout_classification": {
                                "train_n": 500,
                                "test_n": 500,
                                "threshold": 37.0,
                                "polarity": ">=",
                                "tp": 125,
                                "tn": 125,
                                "fp": 125,
                                "fn": 125,
                                "balanced_accuracy": bal,
                                "f1_score": 0.49,
                                "ber": 1.0 - bal,
                                "roc_auc": bal,
                            },
                            "permutation_baseline": {
                                "permutations": 1000,
                                "perm_bal_acc_mean": 0.50,
                                "perm_bal_acc_ci95_low": 0.46,
                                "perm_bal_acc_ci95_high": 0.54,
                                "perm_p_value": 0.45,
                                "mi_effective_bins": 16,
                                "mi_raw_bits": 0.022,
                                "mi_miller_madow_bias_bits": 0.021,
                                "mi_perm_mean_bits": 0.021,
                                "mi_perm_ci95_high_bits": 0.039,
                                "mi_perm_p_value": 0.40,
                                "mi_corrected_bits": mi_c,
                            },
                            "distribution_diagnostics": {
                                "class0": {"n": 500, "mean": 37.1, "std": 0.5, "median": 37.0, "q25": 36.8, "q75": 37.2, "iqr": 0.4, "p95": 37.5},
                                "class1": {"n": 500, "mean": 37.1, "std": 0.5, "median": 37.0, "q25": 36.8, "q75": 37.2, "iqr": 0.4, "p95": 37.5},
                                "median_shift": 0.0,
                                "cohens_d": -0.02,
                                "welch_df": 990.0,
                                "ks_statistic": 0.05,
                                "ks_approx_p_value": 0.5,
                                "mannwhitney_u": 124000.0,
                                "mannwhitney_p_value": 0.6,
                            },
                            "alignment_diagnostics": {
                                "join_mode": "timestamp_window",
                                "window_agg": "mean",
                                "guard_frac": 0.1,
                                "total_victim_trials": 1000,
                                "matched_trials": 998,
                                "dropped_trials": 2,
                                "mean_probes_per_trial": 1650.0,
                                "victim_equal_time_check": {
                                    "checked": True,
                                    "class0_median_ns": 8800000.0,
                                    "class1_median_ns": 8800200.0,
                                    "max_abs_welch_t": 1.2 + 0.1 * idx,
                                    "equal_time_passed": True,
                                },
                            },
                            "verdict": "ISOLATION_VERIFIED",
                            "exit_code": 0,
                        }
                    ),
                    encoding="utf-8",
                )
                op = rdir / "overlap_report.json"
                op.write_text(
                    json.dumps(
                        {
                            "overlap": {"concurrent_overlap_pct": ov_pct},
                            "forced_idle": {"forced_idle_pct": 99.95},
                            "case_d": {"total_transitions": cd_n, "runnable_preemptions_to_idle": 2450, "voluntary_sleep_to_idle": 20},
                            "cadence": {"median_slice_ms": 3.998},
                            "verdict": "ISOLATED_CASE_D",
                            "exit_code": 0,
                        }
                    ),
                    encoding="utf-8",
                )
                cp = rdir / "calibration_summary.json"
                cp.write_text(
                    json.dumps(
                        {
                            "calibrate_csv": f"cal_{idx}.csv",
                            "detected_knee_n_muls": 23,
                            "knee_jump_cycles": 90.0 + idx,
                            "expected_zen3_knee_match": True,
                            "points": [
                                {"n_muls": 22, "count": 1000, "median_aperf": 27.0 + idx * 0.2, "mean_aperf": 28.0, "p95_aperf": 29.0, "q25_aperf": 27.0, "q75_aperf": 28.0, "iqr_aperf": 1.0},
                                {"n_muls": 23, "count": 1000, "median_aperf": 118.0 + idx * 0.5, "mean_aperf": 119.0, "p95_aperf": 120.0, "q25_aperf": 118.0, "q75_aperf": 119.0, "iqr_aperf": 1.0},
                            ],
                        }
                    ),
                    encoding="utf-8",
                )
                eval_paths.append(ep)
                ov_paths.append(op)
                cal_paths.append(cp)

            cons_eval_json = tmp_dir / "cons_eval.json"
            repeats_csv = tmp_dir / "repeats.csv"
            cons_fig = tmp_dir / "cons_welch.pdf"
            cons_cal_json = tmp_dir / "cons_cal.json"
            cons_cal_csv = tmp_dir / "cons_cal.csv"
            cons_cal_fig = tmp_dir / "cons_cal.pdf"
            fake_mods, captured = self._build_fake_matplotlib()

            with mock.patch.dict(sys.modules, fake_mods):
                rc_ae = ca.main(
                    [
                        "aggregate-evals",
                        *[arg for p in eval_paths for arg in ("--eval", str(p))],
                        *[arg for p in ov_paths for arg in ("--overlap", str(p))],
                        "--out-json",
                        str(cons_eval_json),
                        "--out-repeats-csv",
                        str(repeats_csv),
                        "--plot",
                        str(cons_fig),
                    ]
                )
                rc_ac = ca.main(
                    [
                        "aggregate-calibrations",
                        *[arg for p in cal_paths for arg in ("--cal-json", str(p))],
                        "--out-json",
                        str(cons_cal_json),
                        "--out-csv",
                        str(cons_cal_csv),
                        "--plot",
                        str(cons_cal_fig),
                    ]
                )
            self.assertEqual(rc_ae, 0)
            self.assertEqual(rc_ac, 0)
            self.assertTrue(cons_fig.is_file() and cons_cal_fig.is_file())

            cons_eval = json.loads(cons_eval_json.read_text(encoding="utf-8"))
            self.assertEqual(cons_eval["verdict"], "ISOLATION_VERIFIED")
            self.assertEqual(cons_eval["consensus"]["repeats"], 5)
            self.assertEqual(cons_eval["consensus"]["agreement_label"], "5/5")
            self.assertEqual(cons_eval["consensus"]["total_samples_across_repeats"], 5000)
            self.assertAlmostEqual(cons_eval["welch_dudect"]["max_abs_welch_t"], 1.49, places=4)
            self.assertEqual(cons_eval["consensus"]["representative_repeat"], "b6_r02")
            self.assertIn("min_abs_welch_t", cons_eval["welch_dudect"]["curve"][0])
            with repeats_csv.open(encoding="utf-8") as fh:
                rep_rows = list(csv.DictReader(fh))
            self.assertEqual(len(rep_rows), 5)
            self.assertIn("concurrent_overlap_pct", rep_rows[0])

            cons_cal = json.loads(cons_cal_json.read_text(encoding="utf-8"))
            self.assertEqual(cons_cal["detected_knee_n_muls"], 23)
            self.assertEqual(cons_cal["consensus"]["agreement_label"], "5/5")
            self.assertTrue(cons_cal["expected_zen3_knee_match"])
            self.assertTrue(cons_cal_csv.is_file())

            # compare-runs on consensus JSON preserves 13-col summary CSV + populates spread cols in full CSV/MD.
            cons_ov_json = tmp_dir / "cons_ov.json"
            cons_ov_json.write_text(
                json.dumps(
                    {
                        "overlap": {"concurrent_overlap_pct": 0.0005},
                        "forced_idle": {"forced_idle_pct": 99.95},
                        "case_d": {"total_transitions": 4950, "runnable_preemptions_to_idle": 2450, "voluntary_sleep_to_idle": 20},
                        "cadence": {"median_slice_ms": 3.998},
                        "consensus": {
                            "repeats": 5,
                            "agreement_label": "5/5",
                            "metrics": {
                                "concurrent_overlap_pct": {"min": 0.0003, "max": 0.0007},
                                "total_transitions": {"min": 4940, "max": 4960},
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            cmp_csv = tmp_dir / "cmp.csv"
            cmp_full = tmp_dir / "cmp_full.csv"
            cmp_md = tmp_dir / "cmp.md"
            cmp_pdf = tmp_dir / "cmp.pdf"
            with mock.patch.dict(sys.modules, fake_mods):
                rc_cmp = ca.main(
                    [
                        "compare-runs",
                        "--run",
                        f"B6 Consensus={cons_eval_json}",
                        "--overlap",
                        f"B6 Consensus={cons_ov_json}",
                        "--out-csv",
                        str(cmp_csv),
                        "--out-full-csv",
                        str(cmp_full),
                        "--out-md",
                        str(cmp_md),
                        "--plot",
                        str(cmp_pdf),
                    ]
                )
            self.assertEqual(rc_cmp, 0)
            with cmp_csv.open(encoding="utf-8") as fh:
                self.assertEqual(len(csv.DictReader(fh).fieldnames or []), 13)
            with cmp_full.open(encoding="utf-8") as fh:
                f_rows = list(csv.DictReader(fh))
            self.assertEqual(f_rows[0]["repeats"], "5")
            self.assertEqual(f_rows[0]["verdict_agreement"], "5/5")
            self.assertEqual(f_rows[0]["max_abs_welch_t_min"], "1.1000")
            self.assertEqual(f_rows[0]["max_abs_welch_t_max"], "1.8500")
            md_txt = cmp_md.read_text(encoding="utf-8")
            self.assertIn("5/5", md_txt)
            self.assertIn("[1.1000–1.8500]", md_txt)

            # Fail-closed check: 1 leaky repeat in isolated mode -> aggregate-evals returns exit 1.
            leaky = json.loads(eval_paths[4].read_text(encoding="utf-8"))
            leaky["verdict"] = "LEAKAGE_DETECTED"
            leaky["exit_code"] = 1
            leaky["welch_dudect"]["max_abs_welch_t"] = 9.2
            leaky["welch_dudect"]["leak_detected"] = True
            eval_paths[4].write_text(json.dumps(leaky), encoding="utf-8")
            rc_leak = ca.main(["aggregate-evals", *[arg for p in eval_paths for arg in ("--eval", str(p))]])
            self.assertEqual(rc_leak, 1)

    def test_victim_equal_time_bimodal_equivalence_and_fail_closed_guards(self) -> None:
        rng = random.Random(606)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            obs = tmp_dir / "obs.csv"
            lbl_bimodal = tmp_dir / "lbl_bimodal.csv"
            lbl_shift = tmp_dir / "lbl_shift.csv"
            lbl_tail_skew = tmp_dir / "lbl_tail_skew.csv"

            with (
                obs.open("w", newline="", encoding="utf-8") as ofh,
                lbl_bimodal.open("w", newline="", encoding="utf-8") as bfh,
                lbl_shift.open("w", newline="", encoding="utf-8") as sfh,
                lbl_tail_skew.open("w", newline="", encoding="utf-8") as tfh,
            ):
                ow, bw, sw, tw = csv.writer(ofh), csv.writer(bfh), csv.writer(sfh), csv.writer(tfh)
                ow.writerow(["trial_id", "delta_aperf"])
                bw.writerow(["trial_id", "label", "duration_ns"])
                sw.writerow(["trial_id", "label", "duration_ns"])
                tw.writerow(["trial_id", "label", "duration_ns"])
                for i in range(1000):
                    y = i % 2
                    ow.writerow([i, 40.0 + rng.gauss(0.0, 1.0)])

                    # 1. Bimodal forced-idle band mimicking b3_native_distinct_r09:
                    # ~6% unpreempted (~4.8 ms) and ~94% 1-preemption (~8.817 ms),
                    # tiny 200 ns (0.0023%) offset in the 8.817 ms cluster.
                    if rng.random() < (0.06 if y == 0 else 0.05):
                        b_dur = 4_814_000.0 + rng.gauss(0.0, 400.0)
                    else:
                        b_dur = (8_817_850.0 if y == 0 else 8_817_650.0) + rng.gauss(0.0, 400.0)
                    bw.writerow([i, y, round(b_dur, 2)])

                    # 2. Real 1.0% macro duration shift (exceeds 0.5% tolerance).
                    s_dur = (100_000.0 if y == 0 else 101_000.0) + rng.gauss(0.0, 50.0)
                    sw.writerow([i, y, round(s_dur, 2)])

                    # 3. Adversarial tail skew: equal medians (100_000 ns) but 35% of Class 1 at 200_000 ns.
                    if y == 1 and (i // 2) % 20 < 7:
                        t_dur = 200_000.0 + rng.gauss(0.0, 50.0)
                    else:
                        t_dur = 100_000.0 + rng.gauss(0.0, 50.0)
                    tw.writerow([i, y, round(t_dur, 2)])

            _, _, d_bimodal = ca.load_run_samples_with_diagnostics(obs, lbl_bimodal)
            vet_bi = d_bimodal["victim_equal_time_check"]
            self.assertTrue(vet_bi["checked"])
            self.assertGreater(vet_bi["max_abs_welch_t"], 4.5)
            self.assertLess(vet_bi["median_rel_diff_pct"], 0.05)
            self.assertLessEqual(abs(vet_bi["raw_welch_t"]), 4.5)
            self.assertTrue(vet_bi["equal_time_passed"])

            bi_json = tmp_dir / "bi.json"
            rc_bi = ca.main(
                [
                    "analyze-run",
                    "--samples-csv",
                    str(obs),
                    "--labels-csv",
                    str(lbl_bimodal),
                    "--mode",
                    "isolated",
                    "--permutations",
                    "20",
                    "--out-json",
                    str(bi_json),
                ]
            )
            self.assertEqual(rc_bi, 0)
            self.assertEqual(json.loads(bi_json.read_text(encoding="utf-8"))["verdict"], "ISOLATION_VERIFIED")

            _, _, d_shift = ca.load_run_samples_with_diagnostics(obs, lbl_shift)
            self.assertFalse(d_shift["victim_equal_time_check"]["equal_time_passed"])
            self.assertEqual(
                ca.main(
                    [
                        "analyze-run",
                        "--samples-csv",
                        str(obs),
                        "--labels-csv",
                        str(lbl_shift),
                        "--mode",
                        "isolated",
                        "--permutations",
                        "20",
                    ]
                ),
                2,
            )

            _, _, d_tail = ca.load_run_samples_with_diagnostics(obs, lbl_tail_skew)
            self.assertFalse(d_tail["victim_equal_time_check"]["equal_time_passed"])
            self.assertEqual(
                ca.main(
                    [
                        "analyze-run",
                        "--samples-csv",
                        str(obs),
                        "--labels-csv",
                        str(lbl_tail_skew),
                        "--mode",
                        "isolated",
                        "--permutations",
                        "20",
                    ]
                ),
                2,
            )

    def test_serialize_path_uses_repo_relative_posix_paths(self) -> None:
        inside = ca.REPO_ROOT / "data" / "processed" / "b1_calibration_n1_30" / "calibration_summary.json"
        serialized = ca._serialize_path(inside)
        self.assertEqual(serialized, "data/processed/b1_calibration_n1_30/calibration_summary.json")
        self.assertFalse(serialized.startswith("/"))
        with tempfile.TemporaryDirectory() as tmp:
            ext = pathlib.Path(tmp) / "eval.json"
            self.assertEqual(ca._serialize_path(ext), str(ext))

    def test_cli_rejects_paths_outside_allowed_roots(self) -> None:
        with self.assertRaises(ValueError):
            ca._resolve_safe_path("/etc/hosts")
        self.assertEqual(ca.main(["inspect-csv", "--csv", "/etc/hosts"]), 2)
        self.assertEqual(ca.main(["aggregate-evals", "--eval", "/etc/hosts"]), 2)


if __name__ == "__main__":
    unittest.main()
