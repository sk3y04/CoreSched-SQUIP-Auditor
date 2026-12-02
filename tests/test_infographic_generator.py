"""Offline unit tests for analysis/infographic_generator.py multi-panel vector figures."""

import json
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "analysis"))

try:
    import infographic_generator as ig  # noqa: E402
    HAS_SCI_STACK = True
    _SCI_IMPORT_ERROR = ""
except ImportError as exc:
    ig = None  # type: ignore
    HAS_SCI_STACK = False
    _SCI_IMPORT_ERROR = str(exc)


def _make_fake_matplotlib() -> tuple[dict, list[dict]]:
    events: list[dict] = []

    class FakeBar:
        def __init__(self, x: float) -> None:
            self._x = x

        def get_x(self) -> float:
            return self._x

        def get_width(self) -> float:
            return 0.56

    class FakeAx:
        def barh(self, ys, _vals, **_kw):
            events.append({"kind": "barh", "n": len(list(ys))})

        def bar(self, xs, _ys, **_kw):
            xs_list = list(xs)
            events.append({"kind": "bar", "n": len(xs_list)})
            return [FakeBar(float(i)) for i in range(len(xs_list))]

        def broken_barh(self, spans, *_a, **_kw):
            events.append({"kind": "broken_barh", "n": len(list(spans))})

        def plot(self, xs, _ys, **_kw):
            events.append({"kind": "plot", "n": len(list(xs))})

        def fill_between(self, *_a, **_kw):
            pass

        def hist(self, vals, **_kw):
            events.append({"kind": "hist", "n": len(list(vals))})

        def scatter(self, *_a, **_kw):
            pass

        def text(self, *_a, **_kw):
            pass

        def axhline(self, *_a, **_kw):
            pass

        def axhspan(self, *_a, **_kw):
            pass

        def axvline(self, *_a, **_kw):
            pass

        def set_yticks(self, *_a, **_kw):
            pass

        def set_yticklabels(self, *_a, **_kw):
            pass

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

        def set_title(self, *_a, **_kw):
            pass

        def legend(self, *_a, **_kw):
            pass

        def grid(self, *_a, **_kw):
            pass

    class FakeFig:
        def suptitle(self, *_a, **_kw):
            pass

        def legend(self, *_a, **_kw):
            pass

        def tight_layout(self, **_kw):
            pass

        def savefig(self, path, format="pdf", **_kw):
            payload = b"<svg></svg>" if format == "svg" else b"%PDF-1.4\n%fake\n"
            pathlib.Path(path).write_bytes(payload)

    def fake_subplots(nrows=1, ncols=1, **_kw):
        if nrows == 1 and ncols == 1:
            return FakeFig(), FakeAx()
        if nrows == 1:
            return FakeFig(), [FakeAx() for _ in range(ncols)]
        if ncols == 1:
            return FakeFig(), [FakeAx() for _ in range(nrows)]
        return FakeFig(), [[FakeAx() for _ in range(ncols)] for _ in range(nrows)]

    plt_mod = types.ModuleType("matplotlib.pyplot")
    plt_mod.subplots = fake_subplots
    plt_mod.close = lambda _fig: None
    patches_mod = types.ModuleType("matplotlib.patches")
    patches_mod.Patch = lambda **_kw: object()
    mpl_mod = types.ModuleType("matplotlib")
    mpl_mod.use = lambda _b: None
    mpl_mod.pyplot = plt_mod
    mpl_mod.patches = patches_mod
    return {
        "matplotlib": mpl_mod,
        "matplotlib.pyplot": plt_mod,
        "matplotlib.patches": patches_mod,
    }, events


@unittest.skipUnless(
    HAS_SCI_STACK,
    f"Requires scientific Python stack (numpy/scipy/pandas/sklearn): {_SCI_IMPORT_ERROR}",
)
class TestInfographicGenerator(unittest.TestCase):
    def test_secondary_dashboard_writes_pdf_and_svg_and_enforces_manifest(self) -> None:
        fake_mods, events = _make_fake_matplotlib()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            out_pdf = tmp_dir / "secondary.pdf"
            out_svg = tmp_dir / "secondary.svg"
            with mock.patch.dict(sys.modules, fake_mods):
                rc = ig.main(
                    [
                        "secondary-dashboard",
                        "--secondary-dir",
                        str(REPO_ROOT / "data" / "raw" / "secondary"),
                        "--div-smt-json",
                        str(REPO_ROOT / "data" / "processed" / "div_smt_welch_t_results.json"),
                        "--out-pdf",
                        str(out_pdf),
                        "--out-svg",
                        str(out_svg),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertTrue(out_pdf.is_file())
            self.assertTrue(out_svg.is_file())
            self.assertGreaterEqual(len(events), 4)

            # Tampered manifest must fail closed with exit code 2.
            bad_sec = tmp_dir / "bad_sec"
            bad_sec.mkdir()
            for p in (REPO_ROOT / "data" / "raw" / "secondary").iterdir():
                if p.is_file():
                    (bad_sec / p.name).write_bytes(p.read_bytes())
            (bad_sec / "squip_and_smt_channels.csv").write_text("tampered\n", encoding="utf-8")
            rc_bad = ig.main(
                [
                    "secondary-dashboard",
                    "--secondary-dir",
                    str(bad_sec),
                    "--div-smt-json",
                    str(REPO_ROOT / "data" / "processed" / "div_smt_welch_t_results.json"),
                    "--out-pdf",
                    str(tmp_dir / "fail.pdf"),
                ]
            )
            self.assertEqual(rc_bad, 2)

    def test_experiment_dashboard_and_distribution_panel_render_cleanly(self) -> None:
        fake_mods, events = _make_fake_matplotlib()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            cal = tmp_dir / "cal.json"
            ov = tmp_dir / "ov.json"
            uniso = tmp_dir / "uniso.json"
            iso = tmp_dir / "iso.json"
            perf = tmp_dir / "perf.csv"
            cal.write_text(json.dumps({"detected_knee_n_muls": 23, "points": [{"n_muls": 22, "median_aperf": 40}, {"n_muls": 23, "median_aperf": 120}]}), encoding="utf-8")
            ov.write_text(json.dumps({"overlap": {"concurrent_overlap_pct": 0.0}, "forced_idle": {"forced_idle_pct": 95.0}, "case_d": {"total_transitions": 120}}), encoding="utf-8")
            uniso.write_text(json.dumps({"welch_dudect": {"max_abs_welch_t": 15.2, "curve": [{"percentile": 0.9, "welch_t": 15.2}]}}), encoding="utf-8")
            iso.write_text(json.dumps({"welch_dudect": {"max_abs_welch_t": 0.9, "curve": [{"percentile": 0.9, "welch_t": 0.9}]}}), encoding="utf-8")
            perf.write_text("policy,duration_ms\nbaseline_cookie0,100.0\ndistinct_cookies,115.0\n", encoding="utf-8")

            b_pdf = tmp_dir / "experiment.pdf"
            d_pdf = tmp_dir / "dist.pdf"
            with mock.patch.dict(sys.modules, fake_mods):
                rc_b = ig.main(
                    [
                        "experiment-dashboard",
                        "--calibration-json",
                        str(cal),
                        "--overlap-json",
                        str(ov),
                        "--unisolated-json",
                        str(uniso),
                        "--isolated-json",
                        str(iso),
                        "--perf-csv",
                        str(perf),
                        "--out-pdf",
                        str(b_pdf),
                    ]
                )
                rc_d = ig.main(
                    [
                        "distribution-panel",
                        "--samples-csv",
                        str(REPO_ROOT / "data" / "raw" / "secondary" / "divide_and_surrender_timings_10k.csv"),
                        "--out-pdf",
                        str(d_pdf),
                    ]
                )
            self.assertEqual(rc_b, 0)
            self.assertEqual(rc_d, 0)
            self.assertTrue(b_pdf.is_file())
            self.assertTrue(d_pdf.is_file())
            self.assertTrue(any(e["kind"] == "hist" for e in events))

    def test_distribution_panel_window_agg_mean_recovers_quantized_separation(self) -> None:
        fake_mods, _events = _make_fake_matplotlib()
        titles: list[str] = []

        orig_subplots = fake_mods["matplotlib.pyplot"].subplots

        def tracking_subplots(*args, **kwargs):
            fig, axs = orig_subplots(*args, **kwargs)
            orig_suptitle = fig.suptitle

            def _suptitle(txt, *a, **kw):
                titles.append(str(txt))
                return orig_suptitle(txt, *a, **kw)

            fig.suptitle = _suptitle
            return fig, axs

        fake_mods["matplotlib.pyplot"].subplots = tracking_subplots

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            obs = tmp_dir / "obs.csv"
            lbl = tmp_dir / "lbl.csv"
            obs_lines = ["sample_id,t_ns,delta_aperf"]
            lbl_lines = ["trial_id,label,duration_ns,t_start_ns,t_end_ns"]
            sid = 0
            for tid in range(40):
                y = tid % 2
                t0 = tid * 100_000
                lbl_lines.append(f"{tid},{y},90000,{t0},{t0 + 90_000}")
                # 60% 160, 40% 120/122 for class 0; 60% 160, 40% 200/202 for class 1 -> trial median=160 for both!
                delta = (tid // 2) % 3
                vals = [160, 160, 160, 120 + delta, 120] if y == 0 else [160, 160, 160, 200 + delta, 200]
                for k, v in enumerate(vals):
                    obs_lines.append(f"{sid},{t0 + 15_000 + k * 10_000},{v}")
                    sid += 1
            obs.write_text("\n".join(obs_lines) + "\n", encoding="utf-8")
            lbl.write_text("\n".join(lbl_lines) + "\n", encoding="utf-8")

            out_pdf = tmp_dir / "dist_mean.pdf"
            with mock.patch.dict(sys.modules, fake_mods):
                rc = ig.main(
                    [
                        "distribution-panel",
                        "--samples-csv",
                        str(obs),
                        "--labels-csv",
                        str(lbl),
                        "--guard-frac",
                        "0.10",
                        "--window-agg",
                        "mean",
                        "--title",
                        "Quantized Test",
                        "--out-pdf",
                        str(out_pdf),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertTrue(out_pdf.is_file())
            self.assertTrue(any("KS D=1.0000" in t and "Cohen's d=0.0000" not in t for t in titles))

    def test_distribution_comparison_and_timeline_comparison_render_cleanly(self) -> None:
        fake_mods, events = _make_fake_matplotlib()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            obs_u = tmp_dir / "obs_u.csv"
            lbl_u = tmp_dir / "lbl_u.csv"
            obs_i = tmp_dir / "obs_i.csv"
            lbl_i = tmp_dir / "lbl_i.csv"
            for obs, lbl, shift in ((obs_u, lbl_u, 40), (obs_i, lbl_i, 0)):
                o_lines = ["sample_id,t_ns,delta_aperf"]
                l_lines = ["trial_id,label,duration_ns,t_start_ns,t_end_ns"]
                sid = 0
                for tid in range(40):
                    y = tid % 2
                    t0 = tid * 100_000
                    l_lines.append(f"{tid},{y},90000,{t0},{t0 + 90_000}")
                    base = 140 + (shift if y == 1 else 0)
                    for k in range(4):
                        o_lines.append(f"{sid},{t0 + 15_000 + k * 10_000},{base + (k % 3)}")
                        sid += 1
                obs.write_text("\n".join(o_lines) + "\n", encoding="utf-8")
                lbl.write_text("\n".join(l_lines) + "\n", encoding="utf-8")

            b_iv = tmp_dir / "broken_iv.csv"
            b_rep = tmp_dir / "broken_rep.json"
            i_iv = tmp_dir / "iso_iv.csv"
            i_rep = tmp_dir / "iso_rep.json"
            b_iv.write_text(
                "cpu,t_in_ns,t_out_ns,duration_ns,pid,comm,domain\n"
                "7,0,10000000,10000000,1140,CPU 0/KVM,victim\n"
                "23,0,10000000,10000000,1187,CPU 0/KVM,observer\n",
                encoding="utf-8",
            )
            b_rep.write_text(
                json.dumps(
                    {
                        "victim_cpu": 7,
                        "observer_cpu": 23,
                        "overlap": {"concurrent_overlap_pct": 98.8},
                        "forced_idle": {"forced_idle_pct": 0.0},
                        "case_d": {"total_transitions": 54, "runnable_preemptions_to_idle": 0},
                        "verdict": "OVERLAP_VIOLATION",
                    }
                ),
                encoding="utf-8",
            )
            i_iv.write_text(
                "cpu,t_in_ns,t_out_ns,duration_ns,pid,comm,domain\n"
                "7,0,4000000,4000000,1140,CPU 0/KVM,victim\n"
                "23,0,4000000,4000000,0,swapper/23,idle_swapper\n"
                "7,4000000,8000000,4000000,0,swapper/7,idle_swapper\n"
                "23,4000000,8000000,4000000,1187,CPU 0/KVM,observer\n",
                encoding="utf-8",
            )
            i_rep.write_text(
                json.dumps(
                    {
                        "victim_cpu": 7,
                        "observer_cpu": 23,
                        "overlap": {"concurrent_overlap_pct": 0.0005},
                        "forced_idle": {"forced_idle_pct": 99.95},
                        "case_d": {"total_transitions": 4952, "runnable_preemptions_to_idle": 2452},
                        "verdict": "ISOLATED_CASE_D",
                    }
                ),
                encoding="utf-8",
            )

            dc_pdf = tmp_dir / "dist_cmp.pdf"
            dc_svg = tmp_dir / "dist_cmp.svg"
            tl_pdf = tmp_dir / "timeline_cmp.pdf"
            tl_svg = tmp_dir / "timeline_cmp.svg"
            with mock.patch.dict(sys.modules, fake_mods):
                rc_dc = ig.main(
                    [
                        "distribution-comparison",
                        "--unisolated-samples",
                        str(obs_u),
                        "--unisolated-labels",
                        str(lbl_u),
                        "--isolated-samples",
                        str(obs_i),
                        "--isolated-labels",
                        str(lbl_i),
                        "--guard-frac",
                        "0.10",
                        "--window-agg",
                        "mean",
                        "--out-pdf",
                        str(dc_pdf),
                        "--out-svg",
                        str(dc_svg),
                    ]
                )
                rc_tl = ig.main(
                    [
                        "timeline-comparison",
                        "--broken-intervals",
                        str(b_iv),
                        "--broken-report",
                        str(b_rep),
                        "--isolated-intervals",
                        str(i_iv),
                        "--isolated-report",
                        str(i_rep),
                        "--window-ms",
                        "120.0",
                        "--out-pdf",
                        str(tl_pdf),
                        "--out-svg",
                        str(tl_svg),
                    ]
                )
            self.assertEqual(rc_dc, 0)
            self.assertEqual(rc_tl, 0)
            self.assertTrue(dc_pdf.is_file() and dc_svg.is_file())
            self.assertTrue(tl_pdf.is_file() and tl_svg.is_file())
            self.assertTrue(any(e["kind"] == "hist" for e in events))
            self.assertTrue(any(e["kind"] == "broken_barh" for e in events))

    def test_multi_repeat_consensus_dashboard_and_pooled_distribution_panel(self) -> None:
        """Dashboard renders consensus min-max bands and distribution commands pool multiple repeats."""
        fake_mods, events = _make_fake_matplotlib()
        titles: list[str] = []
        orig_subplots = fake_mods["matplotlib.pyplot"].subplots

        def tracking_subplots(*args, **kwargs):
            fig, axs = orig_subplots(*args, **kwargs)
            orig_suptitle = fig.suptitle

            def _suptitle(txt, *a, **kw):
                titles.append(str(txt))
                return orig_suptitle(txt, *a, **kw)

            fig.suptitle = _suptitle
            return fig, axs

        fake_mods["matplotlib.pyplot"].subplots = tracking_subplots

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            cal = tmp_dir / "cal_cons.json"
            ov = tmp_dir / "ov_cons.json"
            uniso = tmp_dir / "uniso_cons.json"
            iso = tmp_dir / "iso_cons.json"
            perf = tmp_dir / "perf.csv"
            cal.write_text(
                json.dumps(
                    {
                        "detected_knee_n_muls": 23,
                        "consensus": {"repeats": 5, "agreement_label": "5/5"},
                        "points": [
                            {"n_muls": 22, "median_aperf": 28.0, "min_median_aperf": 27.5, "max_median_aperf": 28.5},
                            {"n_muls": 23, "median_aperf": 119.0, "min_median_aperf": 117.0, "max_median_aperf": 121.0},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            ov.write_text(
                json.dumps(
                    {
                        "overlap": {"concurrent_overlap_pct": 0.0005},
                        "forced_idle": {"forced_idle_pct": 99.95},
                        "case_d": {"total_transitions": 4952, "runnable_preemptions_to_idle": 2452},
                        "consensus": {
                            "repeats": 5,
                            "agreement_label": "5/5",
                            "metrics": {
                                "concurrent_overlap_pct": {"min": 0.0003, "max": 0.0008},
                                "forced_idle_pct": {"min": 99.90, "max": 99.97},
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            uniso.write_text(
                json.dumps(
                    {
                        "welch_dudect": {
                            "max_abs_welch_t": 168.4,
                            "curve": [{"percentile": 0.9, "welch_t": 168.4, "median_abs_welch_t": 168.4, "min_abs_welch_t": 160.0, "max_abs_welch_t": 175.0}],
                        },
                        "consensus": {"repeats": 5, "metrics": {"max_abs_welch_t": {"min": 160.0, "max": 175.0}}},
                    }
                ),
                encoding="utf-8",
            )
            iso.write_text(
                json.dumps(
                    {
                        "welch_dudect": {
                            "max_abs_welch_t": 1.49,
                            "curve": [{"percentile": 0.9, "welch_t": -1.49, "median_abs_welch_t": 1.49, "min_abs_welch_t": 1.1, "max_abs_welch_t": 1.8}],
                        },
                        "consensus": {"repeats": 5, "metrics": {"max_abs_welch_t": {"min": 1.1, "max": 1.8}}},
                    }
                ),
                encoding="utf-8",
            )
            perf.write_text("policy,duration_ms\nbaseline_cookie0,100.0\ndistinct_cookies,104.0\n", encoding="utf-8")

            dash_pdf = tmp_dir / "dash_cons.pdf"
            obs1 = tmp_dir / "obs1.csv"
            obs2 = tmp_dir / "obs2.csv"
            lbl1 = tmp_dir / "lbl1.csv"
            lbl2 = tmp_dir / "lbl2.csv"
            for obs, lbl in ((obs1, lbl1), (obs2, lbl2)):
                o_lines = ["sample_id,t_ns,delta_aperf"]
                l_lines = ["trial_id,label,duration_ns,t_start_ns,t_end_ns"]
                sid = 0
                for tid in range(20):
                    y = tid % 2
                    t0 = tid * 100_000
                    l_lines.append(f"{tid},{y},90000,{t0},{t0 + 90_000}")
                    val = 140 if y == 0 else 180
                    for k in range(3):
                        o_lines.append(f"{sid},{t0 + 20_000 + k * 10_000},{val}")
                        sid += 1
                obs.write_text("\n".join(o_lines) + "\n", encoding="utf-8")
                lbl.write_text("\n".join(l_lines) + "\n", encoding="utf-8")

            pool_pdf = tmp_dir / "pool.pdf"
            with mock.patch.dict(sys.modules, fake_mods):
                rc_dash = ig.main(
                    [
                        "experiment-dashboard",
                        "--calibration-json",
                        str(cal),
                        "--overlap-json",
                        str(ov),
                        "--unisolated-json",
                        str(uniso),
                        "--isolated-json",
                        str(iso),
                        "--perf-csv",
                        str(perf),
                        "--out-pdf",
                        str(dash_pdf),
                    ]
                )
                rc_pool = ig.main(
                    [
                        "distribution-panel",
                        "--samples-csv",
                        str(obs1),
                        "--samples-csv",
                        str(obs2),
                        "--labels-csv",
                        str(lbl1),
                        "--labels-csv",
                        str(lbl2),
                        "--guard-frac",
                        "0.10",
                        "--window-agg",
                        "mean",
                        "--title",
                        "Pooled Multi-Run",
                        "--out-pdf",
                        str(pool_pdf),
                    ]
                )
            self.assertEqual(rc_dash, 0)
            self.assertEqual(rc_pool, 0)
            self.assertTrue(dash_pdf.is_file() and pool_pdf.is_file())
            self.assertTrue(any("n=2 runs" in t for t in titles))
            self.assertTrue(any(e["kind"] == "hist" for e in events))


if __name__ == "__main__":
    unittest.main()
