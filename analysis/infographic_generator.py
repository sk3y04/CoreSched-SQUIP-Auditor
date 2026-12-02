#!/usr/bin/env python3
"""Vector PDF + SVG Multi-Panel Figure Generator for CoreSched-SQUIP-Auditor.

Produces multi-panel vector figures from SHA-256-verified reference secondary CSVs
and bare-metal Debian 13 capture outputs on top of the APT-pinned scientific
Python stack (`numpy`, `scipy`, `pandas`, `scikit-learn`) and lazy `matplotlib` rendering:
  1. `secondary-dashboard`     -> 2x2 comparative reference literature & DIV-SMT synthesis
  2. `experiment-dashboard`    -> 2x2 bare-metal evaluation summary
  3. `distribution-panel`      -> 1x2 Empirical CDF + trimmed histogram with KS D & Cohen's d
  4. `distribution-comparison` -> 2x2 before/after PR_SCHED_CORE ECDF + histogram comparison
  5. `timeline-comparison`     -> 2x1 H1 (--scope thread) vs enforced (--scope thread-group) timeline
  6. `triangulation-dashboard` -> 2x2 primary bare-metal vs. reference literature triangulation
  7. `matrix-scorecard`        -> 2x2 full B2–B8b empirical verification matrix scorecard
  8. `perf-mechanism`          -> 2x2 B9 forced-idle IPC × utilization microarchitectural breakdown
  9. `repeat-stability`        -> 2x2 multi-repeat consensus stability & reproducibility distributions
"""

from __future__ import annotations

import argparse
import base64
import csv
import datetime
import html
import json
import os
import pathlib
import sys
import tempfile
from typing import Optional

import numpy as np

ANALYSIS_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = ANALYSIS_DIR.parent
if str(ANALYSIS_DIR) not in sys.path:
    sys.path.insert(0, str(ANALYSIS_DIR))

import contention_analyzer as ca  # noqa: E402

EXIT_PASS = 0
EXIT_INCONCLUSIVE = 2

COLOR_UNISOLATED = "#dc2626"
COLOR_ISOLATED = "#2563eb"
COLOR_CONTROL = "#0f766e"
COLOR_SECONDARY = "#d97706"
COLOR_NEUTRAL = "#64748b"
COLOR_SLATE = "#475569"
COLOR_RESIDUAL = "#7c3aed"
COLOR_DARK = "#111827"
COLOR_LIGHT_BLUE = "#93c5fd"
COLOR_LIGHT_GRAY = "#cbd5e1"
COLOR_PRIMARY_ACCENT = "#1d4ed8"

PERF_POLICY_ORDER = ("baseline_cookie0", "same_cookie", "distinct_cookies", "different_core")
PERF_POLICY_LABELS = {
    "baseline_cookie0": "Baseline\n(cookie 0)",
    "same_cookie": "Same\nCookie",
    "distinct_cookies": "Distinct\nCookies",
    "different_core": "Different\nCore",
}
WELCH_THRESHOLD = 4.5

LOC_LOWER_RIGHT = "lower right"
LOC_UPPER_LEFT = "upper left"
SRC_GAST_2023 = "Gast et al."
SRC_GAST_2025 = "Gast, Juffinger"
FLAG_CALIBRATION_JSON = "--calibration-json"
FLAG_PERF_SUMMARY_CSV = "--perf-summary-csv"
OV_WELCH_FMT_SEP = "% | |t|="
STRUCT_EXEC_PORTS = "Execution Ports"
LABEL_WELCH_THRESHOLD = "Threshold |t| = 4.5"
PREFIX_SECSMT = "SecSMT "


def _resolve_safe_path(raw: str | pathlib.Path) -> pathlib.Path:
    """Canonicalize a CLI path and confine it to repo, CWD, or system temp roots."""
    resolved_str = os.path.realpath(os.fspath(raw))
    for root_dir in (
        os.path.realpath(os.fspath(REPO_ROOT)),
        os.path.realpath(os.getcwd()),
        os.path.realpath(tempfile.gettempdir()),
    ):
        prefix = root_dir.rstrip(os.sep) + os.sep
        if (
            os.path.commonpath([root_dir, resolved_str]) == root_dir
            and (resolved_str == root_dir or resolved_str.startswith(prefix))
        ):
            resolved = pathlib.Path(resolved_str).resolve()
            if resolved.is_relative_to(pathlib.Path(root_dir)):
                return resolved
    raise ValueError(f"Path outside allowed roots (repo, cwd, tempdir): {raw}")


def _resolve_opt_path(raw: Optional[str]) -> Optional[pathlib.Path]:
    return _resolve_safe_path(raw) if raw else None


def _save_figure(fig, out_pdf: Optional[pathlib.Path], out_svg: Optional[pathlib.Path]) -> None:
    if out_pdf is not None:
        out_pdf.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_pdf, format="pdf", bbox_inches="tight")
    if out_svg is not None:
        out_svg.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_svg, format="svg", bbox_inches="tight")


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(max(int(q * (len(sorted_vals) - 1)), 0), len(sorted_vals) - 1)
    return sorted_vals[idx]


def _build_secondary_panel_a_maps(
    chan_rows: list[dict],
) -> tuple[dict[str, float], dict[str, float]]:
    zen_map: dict[str, float] = {}
    intel_map: dict[str, float] = {}
    for r in chan_rows:
        if r["source_apa"] != "Taram et al. (2022)":
            continue
        struct = r["channel_type"].replace(PREFIX_SECSMT, "").replace(" Bandwidth", "")
        val = float(r["throughput_kbit_s"]) if r["throughput_kbit_s"] else 0.0
        if "AMD Zen 2" in r["microarchitecture"]:
            zen_map[struct] = val
        elif "Intel Skylake" in r["microarchitecture"]:
            intel_map[struct] = val
    return zen_map, intel_map


def _classify_panel_b_row(r: dict) -> Optional[tuple[str, float, str]]:
    tp_raw = r["throughput_kbit_s"]
    if not tp_raw:
        return None
    u = r["microarchitecture"]
    tp = float(tp_raw)
    if SRC_GAST_2023 in r["source_apa"] and "KVM" in u and "True Capacity" not in u:
        return (u.replace("AMD ", ""), tp, COLOR_PRIMARY_ACCENT)
    if "Rauscher" in r["source_apa"] and "KVM" in u:
        return ("Sapphire Rapids KVM IPI", tp, COLOR_UNISOLATED)
    if "Liu et al." in u:
        return ("LLC Prime+Probe (Cross-VM)", tp, COLOR_SLATE)
    if "Pessl et al." in u:
        return ("DRAMA Row-Buffer (Cross-VM)", tp, COLOR_SLATE)
    return None


def _build_secondary_panel_b_items(chan_rows: list[dict]) -> list[tuple[str, float, str]]:
    items = [item for r in chan_rows if (item := _classify_panel_b_row(r)) is not None]
    items.sort(key=lambda it: it[1])
    return items


def _plot_secondary_panel_c(ax_c, acc_rows: list[dict], t_a: dict) -> None:
    main_rows = [r for r in acc_rows if int(r["n_traces"]) < 100]
    sweep_100 = [r for r in acc_rows if int(r["n_traces"]) == 100]
    ns = [int(r["n_traces"]) for r in main_rows]
    med_accs = [float(r["median_accuracy_pct"]) for r in main_rows]
    p95_accs = [float(r["p95_accuracy_pct"]) for r in main_rows]
    ta_bal = t_a["heldout_classification"]["balanced_accuracy"] * 100.0
    ci_lo = t_a["permutation_baseline"]["perm_bal_acc_ci95_low"] * 100.0
    ci_hi = t_a["permutation_baseline"]["perm_bal_acc_ci95_high"] * 100.0
    ta_t = t_a["welch_dudect"]["max_abs_welch_t"]

    ax_c.plot(ns, med_accs, marker="o", linewidth=1.8, color=COLOR_PRIMARY_ACCENT, label="DIV-SMT Median Accuracy (%)")
    ax_c.fill_between(ns, med_accs, p95_accs, color=COLOR_LIGHT_BLUE, alpha=0.35, label="Median–P95 Band")
    if sweep_100:
        acc_100 = float(sweep_100[0]["median_accuracy_pct"])
        ax_c.scatter(
            [100],
            [acc_100],
            marker="D",
            color=COLOR_SECONDARY,
            zorder=5,
            s=45,
            label=f"n=100 sweep agg. ({acc_100:.1f}%)",
        )
    ax_c.axhspan(ci_lo, ci_hi, color=COLOR_NEUTRAL, alpha=0.18, label=f"10k Reference Null CI95 ([{ci_lo:.1f}%, {ci_hi:.1f}%])")
    ax_c.scatter([1], [ta_bal], color=COLOR_UNISOLATED, zorder=5, s=55, label=f"Reference 10k Held-Out ({ta_bal:.2f}%, |t|={ta_t:.1f})")
    ax_c.set_xlabel("Aggregated Traces (n_traces)")
    ax_c.set_ylabel("Oracle Balanced Accuracy (%)")
    ax_c.set_title("C. DIV-SMT Multi-Trace Scaling (Schröder et al., 2024)", fontsize=10, fontweight="bold")
    ax_c.legend(fontsize=7.5, loc=LOC_LOWER_RIGHT)
    ax_c.grid(alpha=0.25)


def _build_secondary_panel_d_series(ovh_rows: list[dict]) -> tuple[list[str], list[float], list[str]]:
    ovh_labels: list[str] = []
    ovh_vals: list[float] = []
    ovh_colours: list[str] = []
    for r in ovh_rows:
        if r["source_apa"] == "Faggioli (2019)":
            lo = float(r["overhead_min_pct"])
            hi = float(r["overhead_max_pct"])
            short_m = "PR_SCHED_CORE" if "PR_SCHED_CORE" in r["mitigation_mechanism"] else "nosmt"
            ovh_labels.append(f"{r['workload']} ({short_m}, {lo:.0f}–{hi:.0f}%)")
            ovh_vals.append((lo + hi) / 2.0)
            ovh_colours.append("#0f766e" if short_m == "PR_SCHED_CORE" else "#64748b")
        elif r["workload"] == "SPEC CPU2017":
            short_m = r["mitigation_mechanism"].replace("SecSMT Full Pipeline ", PREFIX_SECSMT)
            ovh_labels.append(short_m)
            ovh_vals.append(float(r["overhead_mean_pct"]))
            ovh_colours.append("#d97706")
    return ovh_labels, ovh_vals, ovh_colours


def run_secondary_dashboard(
    secondary_dir: pathlib.Path,
    div_smt_json: pathlib.Path,
    out_pdf: Optional[pathlib.Path],
    out_svg: Optional[pathlib.Path],
) -> int:
    """Render 2x2 reference secondary synthesis & DIV-SMT scaling vector figure."""
    ca.verify_secondary_manifest(secondary_dir)
    if not div_smt_json.exists():
        print(f"ERROR: Reference DIV-SMT JSON not found: {div_smt_json}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    with (secondary_dir / "squip_and_smt_channels.csv").open(encoding="utf-8") as fh:
        chan_rows = list(csv.DictReader(fh))
    with (secondary_dir / "mitigation_overheads.csv").open(encoding="utf-8") as fh:
        ovh_rows = list(csv.DictReader(fh))
    with (secondary_dir / "divide_and_surrender_accuracy_curve.csv").open(encoding="utf-8") as fh:
        acc_rows = list(csv.DictReader(fh))
    t_a = json.loads(div_smt_json.read_text(encoding="utf-8"))

    zen_map, intel_map = _build_secondary_panel_a_maps(chan_rows)
    matched_structs = [
        (name, name, name)
        for name in ("L1d Read BW", "L1 dCache", "L1 iCache", "Decode/Issue", "dTLB", "Fetch")
    ] + [
        ("Exec Ports", STRUCT_EXEC_PORTS, STRUCT_EXEC_PORTS),
        ("BTB", "BTB", "BTB"),
    ]
    panel_b_items = _build_secondary_panel_b_items(chan_rows)
    ovh_labels, ovh_vals, ovh_colours = _build_secondary_panel_d_series(ovh_rows)

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.patches as mpatches
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 2, figsize=(13.8, 9.2))
    fig.suptitle(
        "CoreSched-SQUIP-Auditor — Reference Microarchitectural Threat & Mitigation Synthesis",
        fontsize=13,
        fontweight="bold",
    )

    # Panel A
    ax_a = axes[0][0]
    ys_a = list(range(len(matched_structs)))
    h = 0.36
    ax_a.barh([y + h / 2 for y in ys_a], [zen_map.get(zk, 0.0) for _, zk, _ in matched_structs], height=h, color="#1d4ed8", label="AMD Zen 2 (3960X)")
    ax_a.barh([y - h / 2 for y in ys_a], [intel_map.get(ik, 0.0) for _, _, ik in matched_structs], height=h, color="#d97706", label="Intel Skylake (i7-6700K)")
    ax_a.set_yticks(ys_a)
    ax_a.set_yticklabels([lbl for lbl, _, _ in matched_structs], fontsize=8)
    ax_a.set_xlabel("SMT Covert Bandwidth (kbit/s)")
    ax_a.set_title("A. Pipeline Contention Asymmetry (Taram et al., 2022)", fontsize=10, fontweight="bold")
    ax_a.legend(fontsize=8)
    ax_a.grid(axis="x", alpha=0.25)

    # Panel B
    ax_b = axes[0][1]
    ys_b = list(range(len(panel_b_items)))
    ax_b.barh(ys_b, [it[1] for it in panel_b_items], color=[it[2] for it in panel_b_items])
    ax_b.set_yticks(ys_b)
    ax_b.set_yticklabels([it[0] for it in panel_b_items], fontsize=8)
    ax_b.set_xscale("log")
    ax_b.set_xlabel("Throughput (kbit/s, log scale)")
    ax_b.set_title("B. Cross-VM SQUIP vs. SEV & Residual IPI Channel", fontsize=10, fontweight="bold")
    ax_b.legend(
        handles=[
            mpatches.Patch(color="#1d4ed8", label="SQUIP Cross-VM (SEV / non-SEV)"),
            mpatches.Patch(color="#dc2626", label="Residual Boundary (IPI)"),
            mpatches.Patch(color="#475569", label="Cross-Core Reference"),
        ],
        loc=LOC_LOWER_RIGHT,
        fontsize=7.5,
    )
    ax_b.grid(axis="x", alpha=0.25)

    # Panel C
    _plot_secondary_panel_c(axes[1][0], acc_rows, t_a)

    # Panel D
    ax_d = axes[1][1]
    ys_d = list(range(len(ovh_labels)))
    ax_d.barh(ys_d, ovh_vals, color=ovh_colours)
    ax_d.axvline(0.0, color="#111827", linewidth=0.9)
    ax_d.set_yticks(ys_d)
    ax_d.set_yticklabels(ovh_labels, fontsize=8)
    ax_d.set_xlabel("Throughput Overhead (%) — Negative = Speed-up")
    ax_d.set_title("D. Countermeasure Overhead Profiles (Faggioli / SecSMT)", fontsize=10, fontweight="bold")
    ax_d.grid(axis="x", alpha=0.25)

    fig.tight_layout(rect=(0, 0, 1, 0.96))
    _save_figure(fig, out_pdf, out_svg)
    plt.close(fig)
    return EXIT_PASS




def _plot_exp_panel_a_calibration(ax_a, cal: dict) -> None:
    pts = cal.get("points", [])
    xs_a = [pt["n_muls"] for pt in pts]
    meds_a = [pt["median_aperf"] for pt in pts]
    ax_a.plot(xs_a, meds_a, marker="o", markersize=3.5, color="#1d4ed8", label="Median delta_aperf")
    cal_cons = cal.get("consensus")
    if pts and "min_median_aperf" in pts[0] and "max_median_aperf" in pts[0]:
        mins_a = [pt["min_median_aperf"] for pt in pts]
        maxs_a = [pt["max_median_aperf"] for pt in pts]
        n_cal = cal_cons.get("repeats", 1) if isinstance(cal_cons, dict) else 1
        if any(hi > lo for lo, hi in zip(mins_a, maxs_a)):
            ax_a.fill_between(xs_a, mins_a, maxs_a, color="#93c5fd", alpha=0.32, label=f"Min–max (n={n_cal})")
    knee = cal.get("detected_knee_n_muls")
    if knee is not None:
        if isinstance(cal_cons, dict) and cal_cons.get("repeats", 1) > 1:
            knee_lbl = f"Stall Knee N={knee} ({cal_cons['agreement_label']})"
        else:
            knee_lbl = f"Stall Knee N={knee}"
        ax_a.axvline(knee, color="#dc2626", linestyle="--", label=knee_lbl)
    ax_a.set_xlabel("Dependent imulq Instructions (N)")
    ax_a.set_ylabel("Measured Cycles (delta_aperf)")
    ax_a.set_title("A. Zen 3 ALU1 Saturation Knee (B1 Calibration)", fontsize=10, fontweight="bold")
    ax_a.legend(fontsize=8)
    ax_a.grid(alpha=0.25)


def _plot_exp_panel_b_overlap(ax_b, ov: dict) -> None:
    ov_pct = float(ov.get("overlap", {}).get("concurrent_overlap_pct", 0.0))
    fi_pct = float(ov.get("forced_idle", {}).get("forced_idle_pct", 0.0))
    case_d_blk = ov.get("case_d", {})
    case_d_n = int(case_d_blk.get("total_transitions", 0))
    run_r_n = case_d_blk.get("runnable_preemptions_to_idle")
    ov_cons = ov.get("consensus")
    bar_kw: dict = {"color": ["#dc2626", "#0f766e"], "width": 0.52}
    if isinstance(ov_cons, dict) and ov_cons.get("repeats", 1) > 1:
        ov_m = ov_cons.get("metrics", {})
        ov_s = ov_m.get("concurrent_overlap_pct", {})
        fi_s = ov_m.get("forced_idle_pct", {})
        yerr_lo = [
            max(0.0, ov_pct - float(ov_s.get("min", ov_pct))),
            max(0.0, fi_pct - float(fi_s.get("min", fi_pct))),
        ]
        yerr_hi = [
            max(0.0, float(ov_s.get("max", ov_pct)) - ov_pct),
            max(0.0, float(fi_s.get("max", fi_pct)) - fi_pct),
        ]
        if any(v > 0.0 for v in yerr_lo + yerr_hi):
            bar_kw["yerr"] = [yerr_lo, yerr_hi]
            bar_kw["capsize"] = 4
    bars_b = ax_b.bar(["Concurrent\nOverlap %", "Forced-Idle\nswapper %"], [ov_pct, fi_pct], **bar_kw)
    b_max = max(ov_pct, fi_pct, 100.0)
    ax_b.text(bars_b[0].get_x() + bars_b[0].get_width() / 2.0, ov_pct + b_max * 0.025, f"{ov_pct:.4f}%", ha="center", va="bottom", fontsize=9, fontweight="bold", color="#b91c1c")
    ax_b.text(bars_b[1].get_x() + bars_b[1].get_width() / 2.0, fi_pct + b_max * 0.025, f"{fi_pct:.2f}%", ha="center", va="bottom", fontsize=9, fontweight="bold", color="#0f766e")
    ax_b.set_ylim(0.0, b_max * 1.16)
    ax_b.set_ylabel("Share of Observation Window (%)")
    b_sub = f"Case D={case_d_n}, {run_r_n} R->swapper" if isinstance(run_r_n, int) else f"Case D={case_d_n}"
    if isinstance(ov_cons, dict) and ov_cons.get("repeats", 1) > 1:
        b_sub = f"{b_sub}, {ov_cons['agreement_label']}"
    ax_b.set_title(f"B. x86-tsc Temporal Audit ({b_sub})", fontsize=10, fontweight="bold")
    ax_b.grid(axis="y", alpha=0.25)


def _plot_exp_dudect_series(ax_c, lbl: str, ev: dict, col: str) -> float:
    curve = ev.get("welch_dudect", {}).get("curve", [])
    if not curve:
        return 0.0
    xs_c = [pt["percentile"] * 100.0 for pt in curve]
    ys = [pt.get("median_abs_welch_t", abs(pt["welch_t"])) for pt in curve]
    peak_y = max(ys)
    ev_cons = ev.get("consensus")
    max_t = ev["welch_dudect"]["max_abs_welch_t"]
    if isinstance(ev_cons, dict) and ev_cons.get("repeats", 1) > 1:
        t_stat = ev_cons.get("metrics", {}).get("max_abs_welch_t", {})
        t_lo = t_stat.get("min", max_t)
        t_hi = t_stat.get("max", max_t)
        c_lbl = f"{lbl} (med |t|={max_t:.2f} [{t_lo:.2f}–{t_hi:.2f}], n={ev_cons['repeats']})"
    else:
        c_lbl = f"{lbl} (max |t|={max_t:.2f})"
    ax_c.plot(xs_c, ys, linewidth=1.8, color=col, label=c_lbl)
    if all("min_abs_welch_t" in pt and "max_abs_welch_t" in pt for pt in curve):
        mins_c = [float(pt["min_abs_welch_t"]) for pt in curve]
        maxs_c = [float(pt["max_abs_welch_t"]) for pt in curve]
        peak_y = max(peak_y, max(maxs_c, default=0.0))
        if any(hi > lo for lo, hi in zip(mins_c, maxs_c)):
            ax_c.fill_between(xs_c, mins_c, maxs_c, color=col, alpha=0.16)
    return peak_y


def _plot_exp_panel_c_dudect(ax_c, uniso: dict, iso: dict) -> None:
    peak_y = 0.0
    for lbl, ev, col in (
        ("Unisolated Control", uniso, "#dc2626"),
        ("PR_SCHED_CORE (Distinct)", iso, "#2563eb"),
    ):
        peak_y = max(peak_y, _plot_exp_dudect_series(ax_c, lbl, ev, col))
    ax_c.axhline(4.5, color="#111827", linestyle="--", linewidth=1.2, label=LABEL_WELCH_THRESHOLD)
    if peak_y > 50.0 and hasattr(ax_c, "set_yscale"):
        ax_c.set_yscale("symlog", linthresh=5.0)
        ax_c.set_ylim(0.0, max(peak_y * 2.5, 10.0))
    else:
        ax_c.set_ylim(0.0, max(peak_y * 1.25, 6.0))
    ax_c.set_xlabel("Upper-Tail Crop Percentile (%)")
    ax_c.set_ylabel("|Welch's t|")
    ax_c.set_title("C. Leakage Suppression (dudect Sweep)", fontsize=10, fontweight="bold")
    ax_c.legend(fontsize=8, loc=LOC_UPPER_LEFT)
    ax_c.grid(alpha=0.25)


def _plot_exp_panel_d_perf(ax_d, by_pol: dict[str, list[float]]) -> None:
    pol_names = list(by_pol.keys())
    pol_meds = [float(np.median(by_pol[p])) for p in pol_names]
    base_med = float(np.median(by_pol["baseline_cookie0"])) if "baseline_cookie0" in by_pol else None
    bars_d = ax_d.bar(list(range(len(pol_names))), pol_meds, color="#0f766e", width=0.56)
    d_max = max(pol_meds, default=1.0)
    for bar, pname, pmed in zip(bars_d, pol_names, pol_meds):
        if pname == "baseline_cookie0":
            dlbl = f"{pmed:.1f} ms\n(Baseline)"
        elif base_med and base_med > 0:
            pct = (pmed - base_med) / base_med * 100.0
            sign = "+" if pct >= 0 else ""
            dlbl = f"{pmed:.1f} ms\n({sign}{pct:.2f}%)"
        else:
            dlbl = f"{pmed:.1f} ms"
        ax_d.text(bar.get_x() + bar.get_width() / 2.0, pmed + d_max * 0.025, dlbl, ha="center", va="bottom", fontsize=8, fontweight="bold", color="#111827")
    ax_d.set_ylim(0.0, d_max * 1.24)
    ax_d.set_xticks(list(range(len(pol_names))))
    ax_d.set_xticklabels([p.replace("_", "\n") for p in pol_names], fontsize=8.5)
    ax_d.set_ylabel("Median Duration (ms)")
    ax_d.set_title("D. Four-Policy Forced-Idle Trade-Off (B9)", fontsize=10, fontweight="bold")
    ax_d.grid(axis="y", alpha=0.25)


def run_experiment_dashboard(
    calibration_json: pathlib.Path,
    overlap_json: pathlib.Path,
    unisolated_json: pathlib.Path,
    isolated_json: pathlib.Path,
    perf_csv: pathlib.Path,
    out_pdf: Optional[pathlib.Path],
    out_svg: Optional[pathlib.Path],
) -> int:
    """Render 2x2 bare-metal empirical summary vector figure."""
    for p in (calibration_json, overlap_json, unisolated_json, isolated_json, perf_csv):
        if not p.exists():
            print(f"ERROR: Missing experiment input file: {p}", file=sys.stderr)
            return EXIT_INCONCLUSIVE

    cal = json.loads(calibration_json.read_text(encoding="utf-8"))
    ov = json.loads(overlap_json.read_text(encoding="utf-8"))
    uniso = json.loads(unisolated_json.read_text(encoding="utf-8"))
    iso = json.loads(isolated_json.read_text(encoding="utf-8"))
    with perf_csv.open(encoding="utf-8") as fh:
        perf_rows = list(csv.DictReader(fh))

    by_pol: dict[str, list[float]] = {}
    for r in perf_rows:
        by_pol.setdefault(r["policy"], []).append(float(r["duration_ms"]))

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 2, figsize=(13.8, 9.0))
    fig.suptitle(
        "CoreSched-SQUIP-Auditor — Bare-Metal Zen 3 Verification Summary",
        fontsize=13,
        fontweight="bold",
    )

    _plot_exp_panel_a_calibration(axes[0][0], cal)
    _plot_exp_panel_b_overlap(axes[0][1], ov)
    _plot_exp_panel_c_dudect(axes[1][0], uniso, iso)
    _plot_exp_panel_d_perf(axes[1][1], by_pol)

    fig.tight_layout(rect=(0, 0, 1, 0.96))
    _save_figure(fig, out_pdf, out_svg)
    plt.close(fig)
    return EXIT_PASS




def _normalize_path_list(arg: Optional[pathlib.Path | list[pathlib.Path]]) -> list[pathlib.Path]:
    if arg is None:
        return []
    if isinstance(arg, list):
        return arg
    return [arg]


def _load_multi_run_samples(
    sample_paths: list[pathlib.Path],
    label_paths: Optional[list[pathlib.Path]],
    guard_frac: float,
    window_agg: str,
) -> tuple[list[float], list[int], int]:
    if not sample_paths:
        raise ValueError("At least one samples CSV path is required.")
    lbls = label_paths or []
    if lbls and len(lbls) != len(sample_paths):
        raise ValueError(
            f"Number of labels CSVs ({len(lbls)}) must match samples CSVs ({len(sample_paths)})."
        )
    x_all: list[float] = []
    y_all: list[int] = []
    for idx, s_path in enumerate(sample_paths):
        l_path = lbls[idx] if lbls else None
        xv, yv, _ = ca.load_run_samples_with_diagnostics(
            s_path, l_path, guard_frac=guard_frac, window_agg=window_agg
        )
        x_all.extend(xv)
        y_all.extend(yv)
    return x_all, y_all, len(sample_paths)


def _plot_ecdf_and_hist_pair(
    ax_cdf,
    ax_hist,
    samples_csv: pathlib.Path | list[pathlib.Path],
    labels_csv: Optional[pathlib.Path | list[pathlib.Path]],
    guard_frac: float,
    window_agg: str,
    prefix_label: str = "",
) -> tuple[dict, int]:
    """Plot 1x2 ECDF + tail-trimmed histogram onto existing axes; returns (diagnostics, n_runs)."""
    sample_list = _normalize_path_list(samples_csv)
    label_list = _normalize_path_list(labels_csv)
    x_vals, y_vals, n_runs = _load_multi_run_samples(
        sample_list, label_list or None, guard_frac=guard_frac, window_agg=window_agg
    )
    c0 = sorted(x for x, y in zip(x_vals, y_vals) if y == 0)
    c1 = sorted(x for x, y in zip(x_vals, y_vals) if y == 1)
    if not c0 or not c1:
        raise ValueError("Requires both Class 0 and Class 1 observations.")

    diag = ca.compute_distribution_diagnostics(c0, c1)
    pooled = sorted(c0 + c1)
    lo_clip = _quantile(pooled, 0.01)
    hi_clip = _quantile(pooled, 0.99)
    if hi_clip <= lo_clip:
        lo_clip, hi_clip = pooled[0], pooled[-1] + 1e-6

    c0_trim = [v for v in c0 if lo_clip <= v <= hi_clip]
    c1_trim = [v for v in c1 if lo_clip <= v <= hi_clip]

    y0 = [(i + 1) / len(c0) for i in range(len(c0))]
    y1 = [(i + 1) / len(c1) for i in range(len(c1))]
    ax_cdf.plot(
        [v for v in c0 if lo_clip <= v <= hi_clip],
        [p for v, p in zip(c0, y0) if lo_clip <= v <= hi_clip],
        color="#2563eb",
        linewidth=1.8,
        label=f"Class 0 (n={len(c0)})",
    )
    ax_cdf.plot(
        [v for v in c1 if lo_clip <= v <= hi_clip],
        [p for v, p in zip(c1, y1) if lo_clip <= v <= hi_clip],
        color="#dc2626",
        linewidth=1.8,
        label=f"Class 1 (n={len(c1)})",
    )
    ax_cdf.set_xlabel("Measured Timing")
    ax_cdf.set_ylabel("Empirical CDF F(x)")
    run_tag = f", n={n_runs} runs" if n_runs > 1 else ""
    if prefix_label:
        ecdf_title = f"{prefix_label} ECDF (KS D={diag['ks_statistic']:.4f}{run_tag})"
        hist_title = (
            f"{prefix_label} Density (Cohen's d={diag['cohens_d']:.4f}, "
            f"Δmed={diag['median_shift']:+.2f}{run_tag})"
        )
    else:
        ecdf_title = f"Empirical Cumulative Distribution (1st–99th pct{run_tag})"
        hist_title = f"Tail-Trimmed Class Distributions (1st–99th pct{run_tag})"
    ax_cdf.set_title(ecdf_title, fontsize=10, fontweight="bold" if prefix_label else "normal")
    ax_cdf.legend(fontsize=8.5)
    ax_cdf.grid(alpha=0.25)

    bin_edges = np.linspace(lo_clip, hi_clip, 36)
    ax_hist.hist(
        c0_trim,
        bins=bin_edges,
        density=True,
        alpha=0.45,
        color="#2563eb",
        label=f"Class 0 med={diag['class0']['median']:.2f}",
    )
    ax_hist.hist(
        c1_trim,
        bins=bin_edges,
        density=True,
        alpha=0.45,
        color="#dc2626",
        label=f"Class 1 med={diag['class1']['median']:.2f}",
    )
    ax_hist.axvline(diag["class0"]["median"], color="#1d4ed8", linestyle="--", linewidth=1.2)
    ax_hist.axvline(diag["class1"]["median"], color="#b91c1c", linestyle="--", linewidth=1.2)
    ax_hist.set_xlabel("Measured Timing")
    ax_hist.set_ylabel("Probability Density")
    ax_hist.set_title(hist_title, fontsize=10, fontweight="bold" if prefix_label else "normal")
    ax_hist.legend(fontsize=8.5)
    ax_hist.grid(alpha=0.25)
    return diag, n_runs


def run_distribution_panel(
    samples_csv: pathlib.Path | list[pathlib.Path],
    labels_csv: Optional[pathlib.Path | list[pathlib.Path]],
    guard_frac: float,
    title: str,
    out_pdf: Optional[pathlib.Path],
    out_svg: Optional[pathlib.Path],
    window_agg: str = "median",
) -> int:
    """Render 1x2 Empirical CDF + tail-trimmed histogram distribution panel with KS D & Cohen's d."""
    sample_list = _normalize_path_list(samples_csv)
    label_list = _normalize_path_list(labels_csv)
    for p in sample_list + label_list:
        if not p.exists():
            print(f"ERROR: Input CSV not found: {p}", file=sys.stderr)
            return EXIT_INCONCLUSIVE

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, (ax_cdf, ax_hist) = plt.subplots(1, 2, figsize=(12.2, 4.8))
    try:
        diag, n_runs = _plot_ecdf_and_hist_pair(
            ax_cdf, ax_hist, sample_list, label_list or None, guard_frac, window_agg
        )
    except ValueError as exc:
        plt.close(fig)
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    run_note = f", n={n_runs} runs" if n_runs > 1 else ""
    fig.suptitle(
        f"{title} (KS D={diag['ks_statistic']:.4f}, Cohen's d={diag['cohens_d']:.4f}{run_note})",
        fontsize=11.5,
        fontweight="bold",
    )
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    _save_figure(fig, out_pdf, out_svg)
    plt.close(fig)
    return EXIT_PASS




def run_distribution_comparison(
    unisolated_samples: pathlib.Path | list[pathlib.Path],
    unisolated_labels: Optional[pathlib.Path | list[pathlib.Path]],
    isolated_samples: pathlib.Path | list[pathlib.Path],
    isolated_labels: Optional[pathlib.Path | list[pathlib.Path]],
    guard_frac: float,
    window_agg: str,
    unisolated_title: str,
    isolated_title: str,
    out_pdf: Optional[pathlib.Path],
    out_svg: Optional[pathlib.Path],
) -> int:
    """Render 2x2 paired Before vs. After PR_SCHED_CORE ECDF + histogram comparison."""
    u_samples = _normalize_path_list(unisolated_samples)
    u_labels = _normalize_path_list(unisolated_labels)
    i_samples = _normalize_path_list(isolated_samples)
    i_labels = _normalize_path_list(isolated_labels)
    for p in u_samples + u_labels + i_samples + i_labels:
        if not p.exists():
            print(f"ERROR: Input CSV not found: {p}", file=sys.stderr)
            return EXIT_INCONCLUSIVE

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 2, figsize=(13.2, 8.6))
    try:
        _plot_ecdf_and_hist_pair(
            axes[0][0],
            axes[0][1],
            u_samples,
            u_labels or None,
            guard_frac,
            window_agg,
            prefix_label=unisolated_title,
        )
        _plot_ecdf_and_hist_pair(
            axes[1][0],
            axes[1][1],
            i_samples,
            i_labels or None,
            guard_frac,
            window_agg,
            prefix_label=isolated_title,
        )
    except ValueError as exc:
        plt.close(fig)
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    fig.suptitle(
        "Before vs. After Linux Core Scheduling: Cross-VM ALU1 Timing Distributions",
        fontsize=12.5,
        fontweight="bold",
    )
    fig.tight_layout(rect=(0, 0, 1, 0.955))
    _save_figure(fig, out_pdf, out_svg)
    plt.close(fig)
    return EXIT_PASS




def _load_intervals_csv(path: pathlib.Path) -> list[dict]:
    rows = []
    with path.open(encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            rows.append(
                {
                    "cpu": int(r["cpu"]),
                    "t_in_ns": int(r["t_in_ns"]),
                    "t_out_ns": int(r["t_out_ns"]),
                    "domain": str(r["domain"]),
                }
            )
    return rows


def _select_steady_window_ms(intervals: list[dict], window_ms: float) -> tuple[float, float]:
    if not intervals:
        return 0.0, max(window_ms, 1.0)
    active = [iv for iv in intervals if iv["domain"] in {"victim", "observer"}]
    active_start_ms = (min(iv["t_in_ns"] for iv in active) if active else intervals[0]["t_in_ns"]) / 1_000_000.0
    active_end_ms = (max(iv["t_out_ns"] for iv in active) if active else max(iv["t_out_ns"] for iv in intervals)) / 1_000_000.0
    trace_end_ms = max(iv["t_out_ns"] for iv in intervals) / 1_000_000.0
    if window_ms > 0.0 and (active_end_ms - active_start_ms) > window_ms:
        win_start_ms = 0.5 * (active_start_ms + active_end_ms) - 0.5 * window_ms
        return win_start_ms, win_start_ms + window_ms
    if window_ms > 0.0 and (trace_end_ms - active_start_ms) > window_ms:
        return active_start_ms, active_start_ms + window_ms
    return active_start_ms, max(trace_end_ms, active_start_ms + 1.0)


def _collect_cpu_domain_spans(
    ivs: list[dict],
    cpu: int,
    win_start_ms: float,
    win_end_ms: float,
) -> dict[str, list[tuple[float, float]]]:
    by_dom: dict[str, list[tuple[float, float]]] = {}
    for iv in ivs:
        if iv["cpu"] != cpu:
            continue
        s_ms = max(iv["t_in_ns"] / 1_000_000.0, win_start_ms)
        e_ms = min(iv["t_out_ns"] / 1_000_000.0, win_end_ms)
        if e_ms > s_ms:
            by_dom.setdefault(iv["domain"], []).append((s_ms - win_start_ms, e_ms - s_ms))
    return by_dom


def _render_timeline_panel(
    ax,
    ivs: list[dict],
    rep: dict,
    panel_title: str,
    window_ms: float,
    domain_specs: tuple[tuple[str, str, str], ...],
    seen_domains: set[str],
) -> None:
    v_cpu = int(rep["victim_cpu"])
    o_cpu = int(rep["observer_cpu"])
    win_start_ms, win_end_ms = _select_steady_window_ms(ivs, window_ms)
    span_ms = max(win_end_ms - win_start_ms, 1.0)
    for y_idx, cpu in enumerate([v_cpu, o_cpu]):
        by_dom = _collect_cpu_domain_spans(ivs, cpu, win_start_ms, win_end_ms)
        for dom_key, colour, _label in domain_specs:
            spans = by_dom.get(dom_key)
            if spans:
                ax.broken_barh(spans, (y_idx - 0.28, 0.56), facecolors=colour, edgecolor="none")
                seen_domains.add(dom_key)

    ov_pct = float(rep.get("overlap", {}).get("concurrent_overlap_pct", 0.0))
    fi_pct = float(rep.get("forced_idle", {}).get("forced_idle_pct", 0.0))
    case_d_blk = rep.get("case_d", {})
    case_d_n = int(case_d_blk.get("total_transitions", 0))
    run_r = case_d_blk.get("runnable_preemptions_to_idle")
    r_note = f", {run_r} R->swapper" if isinstance(run_r, int) else ""
    verdict = rep.get("verdict", "")
    cons = rep.get("consensus")
    cons_note = (
        f", {cons['agreement_label']}"
        if isinstance(cons, dict) and cons.get("repeats", 1) > 1
        else ""
    )
    ax.set_xlim(0.0, span_ms)
    ax.set_ylim(-0.55, 1.55)
    ax.set_yticks([0, 1])
    ax.set_yticklabels([f"CPU {v_cpu} (Victim)", f"CPU {o_cpu} (Observer)"], fontsize=9)
    ax.set_title(
        f"{panel_title} — Overlap: {ov_pct:.4f}% | Forced-Idle: {fi_pct:.2f}% | Case D: {case_d_n}{r_note} ({verdict}{cons_note})",
        fontsize=9.8,
        fontweight="bold",
    )
    ax.grid(axis="x", alpha=0.25)


def run_timeline_comparison(
    broken_intervals_csv: pathlib.Path,
    broken_report_json: pathlib.Path,
    isolated_intervals_csv: pathlib.Path,
    isolated_report_json: pathlib.Path,
    window_ms: float,
    broken_title: str,
    isolated_title: str,
    out_pdf: Optional[pathlib.Path],
    out_svg: Optional[pathlib.Path],
) -> int:
    """Render 2x1 stacked timeline comparing H1 (--scope thread) against enforced --scope thread-group."""
    for p in (broken_intervals_csv, broken_report_json, isolated_intervals_csv, isolated_report_json):
        if not p.exists():
            print(f"ERROR: Missing timeline input file: {p}", file=sys.stderr)
            return EXIT_INCONCLUSIVE

    broken_ivs = _load_intervals_csv(broken_intervals_csv)
    isolated_ivs = _load_intervals_csv(isolated_intervals_csv)
    broken_rep = json.loads(broken_report_json.read_text(encoding="utf-8"))
    isolated_rep = json.loads(isolated_report_json.read_text(encoding="utf-8"))

    domain_specs = (
        ("victim", "#2563eb", "Victim Domain"),
        ("observer", "#dc2626", "Observer Domain"),
        ("idle_swapper", "#9ca3af", "Forced-Idle (swapper)"),
        ("other", "#d97706", "Other Kernel/User"),
    )

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.patches as mpatches
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 1, figsize=(11.8, 6.2), sharex=False)
    seen_domains: set[str] = set()

    for ax, ivs, rep, panel_title in (
        (axes[0], broken_ivs, broken_rep, broken_title),
        (axes[1], isolated_ivs, isolated_rep, isolated_title),
    ):
        _render_timeline_panel(ax, ivs, rep, panel_title, window_ms, domain_specs, seen_domains)

    axes[1].set_xlabel(f"Elapsed Time Within {window_ms:.0f} ms Steady-State Window (ms, x86-tsc)")
    handles = [
        mpatches.Patch(color=colour, label=label)
        for dom_key, colour, label in domain_specs
        if dom_key in seen_domains
    ]
    if handles:
        fig.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, 0.945), ncol=len(handles), fontsize=8.5, frameon=True)
    fig.suptitle(
        "H1 Scope-Failure Control vs. Enforced Thread-Group Core Scheduling (x86-tsc)",
        fontsize=12.0,
        fontweight="bold",
    )
    fig.tight_layout(rect=(0, 0, 1, 0.89))
    _save_figure(fig, out_pdf, out_svg)
    plt.close(fig)
    return EXIT_PASS


_MODE_COLOR_MAP = {
    "unisolated": COLOR_UNISOLATED,
    "isolated": COLOR_ISOLATED,
    "control": COLOR_CONTROL,
}


def _mode_color(mode: str) -> str:
    return _MODE_COLOR_MAP.get(mode, COLOR_NEUTRAL)


def _parse_label_path(spec: str) -> tuple[str, pathlib.Path]:
    if "=" not in spec:
        raise ValueError(f"Expected LABEL=PATH specification, got {spec!r}")
    label, raw_path = spec.split("=", 1)
    label = label.strip()
    raw_path = raw_path.strip()
    if not label or not raw_path:
        raise ValueError(f"Empty label or path in specification {spec!r}")
    return label, _resolve_safe_path(raw_path)


def _parse_opt_float(raw: object) -> Optional[float]:
    if raw is None or raw == "":
        return None
    return float(raw)


def _read_csv_rows(path: pathlib.Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def _read_json(path: pathlib.Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _check_required_files(paths: tuple[pathlib.Path, ...], kind: str) -> bool:
    for p in paths:
        if not p.exists():
            print(f"ERROR: Missing {kind} input file: {p}", file=sys.stderr)
            return False
    return True


def _compute_xerr_bounds(
    vals: list[float],
    mins: list[Optional[float]],
    maxs: list[Optional[float]],
) -> Optional[list[list[float]]]:
    has_spread = any(
        lo is not None and hi is not None and hi > lo
        for lo, hi in zip(mins, maxs)
    )
    if not has_spread:
        return None
    err_lo = [max(0.0, v - (lo if lo is not None else v)) for v, lo in zip(vals, mins)]
    err_hi = [max(0.0, (hi if hi is not None else v) - v) for v, hi in zip(vals, maxs)]
    return [err_lo, err_hi]


def _find_sched_value(
    sched_rows: list[dict],
    source_sub: str,
    target_sub: str,
    field: str = "metric_value",
) -> Optional[float]:
    for r in sched_rows:
        if source_sub in r.get("source_apa", "") and target_sub in r.get("target_or_structure", ""):
            return _parse_opt_float(r.get(field))
    return None


def _build_tri_panel_a_items(cal: dict, sched_rows: list[dict]) -> list[tuple[str, float, str, str]]:
    b1_knee = float(cal.get("detected_knee_n_muls") or 0.0)
    b1_jump = float(cal.get("knee_jump_cycles") or 0.0)
    b1_cons = cal.get("consensus")
    b1_note = (
        f"N={int(b1_knee)} (+{b1_jump:.0f} cyc, {b1_cons['agreement_label']})"
        if isinstance(b1_cons, dict) and b1_cons.get("repeats", 1) > 1
        else f"N={int(b1_knee)} (+{b1_jump:.0f} cyc)"
    )
    specs = (
        ("Gast (2023) Zen 3 ALU0 (div)", _find_sched_value(sched_rows, SRC_GAST_2023, "ALU0 (div)"), COLOR_SLATE, "22 uops"),
        ("Gast (2023) Zen 3 ALU1 Knee", _find_sched_value(sched_rows, SRC_GAST_2023, "ALU1 (imul)", "secondary_value"), COLOR_SECONDARY, "23 uops"),
        ("Primary B1: Zen 3 5955WX ALU1", b1_knee, COLOR_ISOLATED, b1_note),
        ("Gast (2025) Zen 3/4 Sched 1", _find_sched_value(sched_rows, SRC_GAST_2025, "Scheduler 1"), COLOR_SECONDARY, "24 uops"),
        ("Gast (2023) Zen 3 ALU0+ALU1", _find_sched_value(sched_rows, SRC_GAST_2023, "ALU0+ALU1"), COLOR_SLATE, "44 uops"),
        ("Gast (2023) Apple M1 Firestorm", _find_sched_value(sched_rows, SRC_GAST_2023, "Apple M1") or _find_sched_value(sched_rows, SRC_GAST_2023, "Integer Multiplier"), COLOR_NEUTRAL, "68 uops"),
        ("Gast (2025) Zen 4 All-ALU (bsr)", _find_sched_value(sched_rows, SRC_GAST_2025, "Zen 3 vs Zen 4", "secondary_value") or _find_sched_value(sched_rows, SRC_GAST_2025, "All ALUs", "secondary_value"), COLOR_NEUTRAL, "89 uops"),
    )
    return [(lbl, float(val), col, note) for lbl, val, col, note in specs if val is not None]


def _plot_tri_panel_a_queue_geometry(ax, cal: dict, sched_rows: list[dict]) -> None:
    items = _build_tri_panel_a_items(cal, sched_rows)
    ys = list(range(len(items)))
    vals = [it[1] for it in items]
    max_v = max(vals, default=90.0)
    ax.barh(ys, vals, color=[it[2] for it in items], height=0.62)
    b1_knee = float(cal.get("detected_knee_n_muls") or 0.0)
    if b1_knee > 0:
        ax.axvline(b1_knee, color=COLOR_ISOLATED, linestyle="--", linewidth=1.2, alpha=0.85, label=f"Primary B1 Knee (N={int(b1_knee)})")
    for y_idx, (_lbl, val, _col, note) in enumerate(items):
        ax.text(val + max_v * 0.018, y_idx, note, va="center", ha="left", fontsize=8, color=COLOR_DARK)
    ax.set_yticks(ys)
    ax.set_yticklabels([it[0] for it in items], fontsize=8)
    ax.invert_yaxis()
    ax.set_xlim(0.0, max_v * 1.32)
    ax.set_xlabel("Scheduler Queue Capacity / Stall Knee (uops / imulq N)")
    ax.set_title("A. Hardware ALU1 Calibration (B1) vs. Literature", fontsize=10, fontweight="bold")
    ax.legend(fontsize=7.8, loc=LOC_LOWER_RIGHT)
    ax.grid(axis="x", alpha=0.25)


def _build_tri_panel_b_items(
    full_rows: list[dict],
    div_smt: dict,
    sched_rows: list[dict],
) -> tuple[list[dict], float, float]:
    portprint_acc = _find_sched_value(sched_rows, "Hornetz", STRUCT_EXEC_PORTS)
    portsmash_acc = _find_sched_value(sched_rows, "Cabrera", STRUCT_EXEC_PORTS)
    div_bal = float(div_smt["heldout_classification"]["balanced_accuracy"]) * 100.0
    pb = div_smt["permutation_baseline"]
    ci_lo = float(pb["perm_bal_acc_ci95_low"]) * 100.0
    ci_hi = float(pb["perm_bal_acc_ci95_high"]) * 100.0

    items: list[dict] = []
    if portprint_acc is not None:
        items.append({"label": "PortPrint XOM/TEE (Hornetz 2025)", "val": portprint_acc, "min": None, "max": None, "color": COLOR_SECONDARY})
    if portsmash_acc is not None:
        items.append({"label": "PortSmash RSA (Aldaya 2019)", "val": portsmash_acc, "min": None, "max": None, "color": COLOR_SECONDARY})
    items.append({"label": "DIV-SMT 10k Ref (Schröder 2024)", "val": div_bal, "min": None, "max": None, "color": COLOR_SECONDARY})

    for r in full_rows:
        bal = float(r["balanced_accuracy"]) * 100.0
        lo = _parse_opt_float(r.get("balanced_accuracy_min"))
        hi = _parse_opt_float(r.get("balanced_accuracy_max"))
        items.append(
            {
                "label": r["label"],
                "val": bal,
                "min": lo * 100.0 if lo is not None else None,
                "max": hi * 100.0 if hi is not None else None,
                "color": _mode_color(r.get("mode", "")),
            }
        )
    return items, ci_lo, ci_hi


def _plot_tri_panel_b_distinguisher_bridge(
    ax,
    full_rows: list[dict],
    div_smt: dict,
    sched_rows: list[dict],
    mpatches,
) -> None:
    items, ci_lo, ci_hi = _build_tri_panel_b_items(full_rows, div_smt, sched_rows)
    ys = list(range(len(items)))
    vals = [it["val"] for it in items]
    xerr = _compute_xerr_bounds(vals, [it["min"] for it in items], [it["max"] for it in items])
    bar_kw: dict = {"color": [it["color"] for it in items], "height": 0.64}
    if xerr is not None:
        bar_kw["xerr"] = xerr
        bar_kw["capsize"] = 2.5
    ax.axvspan(ci_lo, ci_hi, color=COLOR_NEUTRAL, alpha=0.18, label=f"DIV-SMT Null CI95 ([{ci_lo:.1f}–{ci_hi:.1f}%])")
    ax.axvline(50.0, color=COLOR_DARK, linestyle="--", linewidth=1.1, label="Chance (50%)")
    ax.barh(ys, vals, **bar_kw)
    for y_idx, it in enumerate(items):
        offset = max(it["val"], it["max"] or it["val"]) + 1.5
        ax.text(offset, y_idx, f"{it['val']:.1f}%", va="center", ha="left", fontsize=7.6, color=COLOR_DARK)
    ax.set_yticks(ys)
    ax.set_yticklabels([it["label"] for it in items], fontsize=7.6)
    ax.invert_yaxis()
    ax.set_xlim(0.0, 118.0)
    ax.set_xlabel("Held-Out Balanced / Classification Accuracy (%)")
    ax.set_title("B. Distinguisher Bridge: Secondary vs. Primary (B2–B8b)", fontsize=10, fontweight="bold")
    handles = [
        mpatches.Patch(color=COLOR_SECONDARY, label="Secondary Ref"),
        mpatches.Patch(color=COLOR_UNISOLATED, label="Primary Unisolated"),
        mpatches.Patch(color=COLOR_ISOLATED, label="Primary PR_SCHED_CORE"),
        mpatches.Patch(color=COLOR_CONTROL, label="Spatial Control"),
    ]
    ax.legend(handles=handles, fontsize=7.2, loc=LOC_LOWER_RIGHT)
    ax.grid(axis="x", alpha=0.25)


def _collect_secondary_overhead_items(ovh_rows: list[dict]) -> list[dict]:
    items: list[dict] = []
    for r in ovh_rows:
        if r.get("workload") == "SPEC CPU2017":
            short_m = r["mitigation_mechanism"].replace("SecSMT Full Pipeline ", PREFIX_SECSMT)
            val = float(r["overhead_mean_pct"])
            items.append({"label": f"Taram (2022) {short_m}", "val": val, "lo": None, "hi": None, "color": COLOR_SECONDARY})
        elif r.get("source_apa") == "Faggioli (2019)":
            lo = float(r["overhead_min_pct"])
            hi = float(r["overhead_max_pct"])
            short_m = "PR_SCHED_CORE" if "PR_SCHED_CORE" in r["mitigation_mechanism"] else "nosmt"
            items.append({"label": f"Faggioli (2019) {r['workload']} ({short_m})", "val": (lo + hi) / 2.0, "lo": lo, "hi": hi, "color": COLOR_SLATE})
    return items


def _build_tri_panel_c_items(perf_rows: list[dict], ovh_rows: list[dict]) -> list[dict]:
    lbl_map = {
        "different_core": "Primary B9: different_core (No SMT)",
        "same_cookie": "Primary B9: same_cookie (Unisolated)",
        "distinct_cookies": "Primary B9: distinct_cookies (Light)",
    }
    items: list[dict] = []
    for pname in ("different_core", "same_cookie", "distinct_cookies"):
        match = next((r for r in perf_rows if r.get("policy") == pname), None)
        if match is not None:
            pct = float(match["overhead_vs_baseline_pct"])
            col = COLOR_ISOLATED if pname == "distinct_cookies" else COLOR_CONTROL
            items.append({"label": lbl_map[pname], "val": pct, "lo": None, "hi": None, "color": col})
    items.extend(_collect_secondary_overhead_items(ovh_rows))
    return items


def _plot_tri_overhead_bar(ax, y_idx: int, it: dict) -> None:
    if it["lo"] is not None and it["hi"] is not None:
        span = it["hi"] - it["lo"]
        ax.barh([y_idx], [span], left=[it["lo"]], height=0.45, color=it["color"], alpha=0.42, edgecolor=it["color"], linewidth=1.2)
        ax.scatter([it["val"]], [y_idx], color=it["color"], zorder=4, s=38)
        ax.text(it["hi"] + 2.0, y_idx, f"{it['lo']:.0f}–{it['hi']:.0f}%", va="center", ha="left", fontsize=7.6, color=COLOR_DARK)
        return
    ax.barh([y_idx], [it["val"]], height=0.56, color=it["color"])
    x_txt = it["val"] + 2.0 if it["val"] >= 0 else it["val"] - 2.0
    ha = "left" if it["val"] >= 0 else "right"
    sign = "+" if it["val"] >= 0 else ""
    ax.text(x_txt, y_idx, f"{sign}{it['val']:.2f}%", va="center", ha=ha, fontsize=7.6, fontweight="bold", color=COLOR_DARK)


def _plot_tri_panel_c_overhead_reconciliation(
    ax,
    perf_rows: list[dict],
    ovh_rows: list[dict],
) -> None:
    items = _build_tri_panel_c_items(perf_rows, ovh_rows)
    ys = list(range(len(items)))
    ax.axvline(0.0, color=COLOR_DARK, linewidth=1.0)
    for y_idx, it in enumerate(items):
        _plot_tri_overhead_bar(ax, y_idx, it)
    ax.set_yticks(ys)
    ax.set_yticklabels([it["label"] for it in items], fontsize=7.6)
    ax.invert_yaxis()
    ax.set_xlim(-78.0, 112.0)
    ax.set_xlabel("Throughput / Runtime Overhead (%) — Negative = Speed-up")
    ax.set_title("C. Overhead Regime: Light-Load B9 vs. Overcommitted KVM", fontsize=10, fontweight="bold")
    ax.grid(axis="x", alpha=0.25)


def _lookup_row(full_rows: list[dict], token: str) -> Optional[dict]:
    return next((r for r in full_rows if token in r.get("label", "")), None)


def _build_tri_panel_d_entries(
    full_rows: list[dict],
    sched_rows: list[dict],
    chan_rows: list[dict],
) -> list[tuple[str, str, str, str]]:
    b3 = _lookup_row(full_rows, "B3")
    b5 = _lookup_row(full_rows, "B5")
    b6 = _lookup_row(full_rows, "B6")
    b7 = _lookup_row(full_rows, "B7")
    b8a = _lookup_row(full_rows, "B8a")
    b8b = _lookup_row(full_rows, "B8b")
    pmc = _find_sched_value(sched_rows, "Weissteiner", "Malicious Hypervisor")
    ipi = next((float(r["throughput_kbit_s"]) for r in chan_rows if "Rauscher" in r.get("source_apa", "") and "KVM" in r.get("microarchitecture", "")), None)
    eevdf = _find_sched_value(sched_rows, "Zhu", "EEVDF")
    wasm = _find_sched_value(sched_rows, "Rokicki", "Port Contention")

    return [
        ("Primary B3: Native PR_SCHED_CORE", f"|t|={b3['max_abs_welch_t']} | I_corr={b3['mi_corrected_bits']} b" if b3 else "Verified", "ELIMINATED", COLOR_CONTROL),
        ("Primary B6: KVM 1-vCPU PR_SCHED_CORE", f"ov={b6['overlap_pct']}{OV_WELCH_FMT_SEP}{b6['max_abs_welch_t']}" if b6 else "Verified", "ELIMINATED", COLOR_CONTROL),
        ("Primary B7: KVM 2-vCPU PR_SCHED_CORE", f"ov={b7['overlap_pct']}{OV_WELCH_FMT_SEP}{b7['max_abs_welch_t']}" if b7 else "Verified", "ELIMINATED", COLOR_CONTROL),
        ("Primary B5: H1 (--scope thread)", f"ov={b5['overlap_pct']}{OV_WELCH_FMT_SEP}{b5['max_abs_welch_t']}" if b5 else "Caught", "H1 CAUGHT", COLOR_SECONDARY),
        ("Primary B8a/B8b: Same-L3 / Cross-CCX", f"|t|={b8a['max_abs_welch_t']} / {b8b['max_abs_welch_t']}" if (b8a and b8b) else "No signal", "NO SIGNAL", COLOR_ISOLATED),
        ("Boundary #1: Hypervisor PMCs (NDSS 25)", f"RSA-4096 / HQC oracle {pmc or 99.5:.1f}%", "RESIDUAL", COLOR_RESIDUAL),
        ("Boundary #2: Cross-Core KVM IPI (USENIX 24)", f"Virtualised IPI {ipi or 3.45:.2f} kbit/s", "RESIDUAL", COLOR_RESIDUAL),
        ("Boundary #3/#4: EEVDF & 1T Port (ASP25/ESO22)", f"EEVDF {int(eevdf or 5)}-run / 1T {wasm or 95.0:.0f}%", "RESIDUAL", COLOR_RESIDUAL),
    ]


def _plot_tri_panel_d_threat_boundary_map(
    ax,
    full_rows: list[dict],
    sched_rows: list[dict],
    chan_rows: list[dict],
) -> None:
    entries = _build_tri_panel_d_entries(full_rows, sched_rows, chan_rows)
    for y_idx, (title, detail, badge, col) in enumerate(entries):
        ax.barh([y_idx], [0.98], left=[0.01], height=0.72, color=col, alpha=0.10, edgecolor=col, linewidth=1.0)
        ax.text(0.025, y_idx - 0.12, title, va="center", ha="left", fontsize=8.0, fontweight="bold", color=COLOR_DARK)
        ax.text(0.025, y_idx + 0.18, detail, va="center", ha="left", fontsize=7.4, color=COLOR_SLATE)
        ax.barh([y_idx], [0.19], left=[0.79], height=0.46, color=col, alpha=0.88)
        ax.text(0.885, y_idx, badge, va="center", ha="center", fontsize=7.3, fontweight="bold", color="white")
    ax.set_xlim(0.0, 1.0)
    ax.set_ylim(-0.6, len(entries) - 0.4)
    ax.invert_yaxis()
    ax.set_axis_off()
    ax.set_title("D. Threat Scope: Eliminated ALU1 vs. Residual Boundaries", fontsize=10, fontweight="bold")


def run_triangulation_dashboard(
    secondary_dir: pathlib.Path,
    div_smt_json: pathlib.Path,
    calibration_json: pathlib.Path,
    full_metrics_csv: pathlib.Path,
    perf_summary_csv: pathlib.Path,
    out_pdf: Optional[pathlib.Path],
    out_svg: Optional[pathlib.Path],
) -> int:
    """Render 2x2 primary bare-metal vs. reference literature triangulation dashboard."""
    ca.verify_secondary_manifest(secondary_dir)
    if not _check_required_files(
        (div_smt_json, calibration_json, full_metrics_csv, perf_summary_csv),
        "triangulation",
    ):
        return EXIT_INCONCLUSIVE

    sched_rows = _read_csv_rows(secondary_dir / "scheduler_and_methodology_benchmarks.csv")
    ovh_rows = _read_csv_rows(secondary_dir / "mitigation_overheads.csv")
    chan_rows = _read_csv_rows(secondary_dir / "squip_and_smt_channels.csv")
    div_smt = _read_json(div_smt_json)
    cal = _read_json(calibration_json)
    full_rows = _read_csv_rows(full_metrics_csv)
    perf_rows = _read_csv_rows(perf_summary_csv)

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.patches as mpatches
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 2, figsize=(15.4, 10.2))
    fig.suptitle(
        "CoreSched-SQUIP-Auditor — Primary Bare-Metal vs. Reference Literature Triangulation",
        fontsize=13,
        fontweight="bold",
    )

    _plot_tri_panel_a_queue_geometry(axes[0][0], cal, sched_rows)
    _plot_tri_panel_b_distinguisher_bridge(axes[0][1], full_rows, div_smt, sched_rows, mpatches)
    _plot_tri_panel_c_overhead_reconciliation(axes[1][0], perf_rows, ovh_rows)
    _plot_tri_panel_d_threat_boundary_map(axes[1][1], full_rows, sched_rows, chan_rows)

    fig.tight_layout(rect=(0, 0, 1, 0.96))
    _save_figure(fig, out_pdf, out_svg)
    plt.close(fig)
    return EXIT_PASS


def _extract_matrix_series(
    rows: list[dict],
    key: str,
    scale: float = 1.0,
) -> tuple[list[float], list[Optional[float]], list[Optional[float]]]:
    vals = [float(r[key]) * scale for r in rows]
    mins: list[Optional[float]] = []
    maxs: list[Optional[float]] = []
    for r in rows:
        lo = _parse_opt_float(r.get(f"{key}_min"))
        hi = _parse_opt_float(r.get(f"{key}_max"))
        mins.append(lo * scale if lo is not None else None)
        maxs.append(hi * scale if hi is not None else None)
    return vals, mins, maxs


def _plot_matrix_panel_a_welch(ax, rows: list[dict], mpatches) -> None:
    ys = list(range(len(rows)))
    vals, mins, maxs = _extract_matrix_series(rows, "max_abs_welch_t")
    colors = [_mode_color(r.get("mode", "")) for r in rows]
    bar_kw: dict = {"color": colors, "height": 0.62}
    xerr = _compute_xerr_bounds(vals, mins, maxs)
    if xerr is not None:
        bar_kw["xerr"] = xerr
        bar_kw["capsize"] = 2.5
    ax.barh(ys, vals, **bar_kw)
    ax.axvline(WELCH_THRESHOLD, color=COLOR_DARK, linestyle="--", linewidth=1.2, label=LABEL_WELCH_THRESHOLD)
    peak_x = max([hi if hi is not None else v for v, hi in zip(vals, maxs)], default=10.0)
    if peak_x > 50.0:
        ax.set_xscale("symlog", linthresh=5.0)
        ax.set_xlim(0.0, max(peak_x * 3.8, 20.0))
    else:
        ax.set_xlim(0.0, max(peak_x * 1.35, 8.0))
    for y_idx, (v, hi) in enumerate(zip(vals, maxs)):
        anchor = hi if (hi is not None and hi > v) else v
        ax.text(anchor * 1.08 + 0.15, y_idx, f"{v:.2f}", va="center", ha="left", fontsize=7.8, fontweight="bold", color=COLOR_DARK)
    ax.set_yticks(ys)
    ax.set_yticklabels([r["label"] for r in rows], fontsize=8)
    ax.invert_yaxis()
    ax.set_xlabel("max |Welch's t| (symlog scale)")
    ax.set_title("A. dudect Statistical Distinguisher (max |t|)", fontsize=10, fontweight="bold")
    handles = [
        mpatches.Patch(color=COLOR_UNISOLATED, label="Unisolated / H1"),
        mpatches.Patch(color=COLOR_ISOLATED, label="PR_SCHED_CORE"),
        mpatches.Patch(color=COLOR_CONTROL, label="Spatial Control"),
    ]
    ax.legend(handles=handles, fontsize=7.4, loc=LOC_LOWER_RIGHT)
    ax.grid(axis="x", alpha=0.25)


def _plot_matrix_panel_b_classifier(ax, rows: list[dict]) -> None:
    ys = list(range(len(rows)))
    bal_vals, bal_mins, bal_maxs = _extract_matrix_series(rows, "balanced_accuracy", scale=100.0)
    auc_vals = [float(r["roc_auc"]) * 100.0 for r in rows]
    ci_los = [float(r["perm_ci95_low"]) * 100.0 for r in rows]
    ci_his = [float(r["perm_ci95_high"]) * 100.0 for r in rows]
    ax.axvline(50.0, color=COLOR_DARK, linestyle="--", linewidth=1.1, label="Random Chance (50%)")
    ax.barh(ys, [hi - lo for lo, hi in zip(ci_los, ci_his)], left=ci_los, height=0.42, color=COLOR_LIGHT_GRAY, alpha=0.85, label="1,000-Perm Null 95% CI")
    xerr = _compute_xerr_bounds(bal_vals, bal_mins, bal_maxs)
    if xerr is not None:
        ax.errorbar(bal_vals, ys, xerr=xerr, fmt="none", ecolor=COLOR_DARK, elinewidth=1.1, capsize=2.5, zorder=3)
    ax.scatter(bal_vals, ys, c=[_mode_color(r.get("mode", "")) for r in rows], s=48, zorder=4, label="Held-Out Bal. Acc (%)")
    ax.scatter(auc_vals, ys, facecolors="none", edgecolors=COLOR_SECONDARY, marker="D", s=46, linewidths=1.4, zorder=5, label="ROC-AUC (%)")
    for y_idx, (bal, auc) in enumerate(zip(bal_vals, auc_vals)):
        right_edge = max(bal, auc, ci_his[y_idx])
        ax.text(right_edge + 1.5, y_idx, f"{bal:.1f}%", va="center", ha="left", fontsize=7.6, color=COLOR_DARK)
    ax.set_yticks(ys)
    ax.set_yticklabels([r["label"] for r in rows], fontsize=8)
    ax.invert_yaxis()
    ax.set_xlim(18.0, 114.0)
    ax.set_xlabel("Held-Out Classification Performance (%)")
    ax.set_title("B. Held-Out Accuracy & ROC-AUC vs. Null CI", fontsize=10, fontweight="bold")
    ax.legend(fontsize=7.3, loc="lower left")
    ax.grid(axis="x", alpha=0.25)


def _plot_matrix_panel_c_mi(ax, rows: list[dict]) -> None:
    ys = list(range(len(rows)))
    vals, mins, maxs = _extract_matrix_series(rows, "mi_corrected_bits")
    biases = [float(r["mi_miller_madow_bias_bits"]) for r in rows]
    mean_bias = float(np.mean(biases)) if biases else 0.02
    bar_kw: dict = {"color": [_mode_color(r.get("mode", "")) for r in rows], "height": 0.62}
    xerr = _compute_xerr_bounds(vals, mins, maxs)
    if xerr is not None:
        bar_kw["xerr"] = xerr
        bar_kw["capsize"] = 2.5
    ax.barh(ys, vals, **bar_kw)
    ax.axvline(mean_bias, color=COLOR_SECONDARY, linestyle="--", linewidth=1.2, label=f"Mean MM Bias (~{mean_bias:.3f} bits)")
    for y_idx, v in enumerate(vals):
        ax.text(
            v + 0.028,
            y_idx,
            f"{v:.4f}",
            va="center",
            ha="left",
            fontsize=7.6,
            color=COLOR_DARK,
            bbox={"facecolor": "white", "edgecolor": "none", "alpha": 0.78, "pad": 0.8},
        )
    ax.set_yticks(ys)
    ax.set_yticklabels([r["label"] for r in rows], fontsize=8)
    ax.invert_yaxis()
    ax.set_xlim(0.0, max(max(vals, default=1.0) * 1.24, 0.15))
    ax.set_xlabel("Bias-Corrected Mutual Information I_corr(X;Y) (bits)")
    ax.set_title("C. Information Leakage (I_corr vs. Miller–Madow Bias)", fontsize=10, fontweight="bold")
    ax.legend(fontsize=7.6, loc=LOC_LOWER_RIGHT)
    ax.grid(axis="x", alpha=0.25)


def _plot_matrix_panel_d_temporal(ax, rows: list[dict]) -> None:
    trace_rows = [r for r in rows if r.get("overlap_pct", "") != ""]
    if not trace_rows:
        ys = list(range(len(rows)))
        ks_vals = [float(r["ks_statistic"]) for r in rows]
        ax.barh(ys, ks_vals, color=[_mode_color(r.get("mode", "")) for r in rows], height=0.6)
        ax.set_yticks(ys)
        ax.set_yticklabels([r["label"] for r in rows], fontsize=8)
        ax.invert_yaxis()
        ax.set_xlim(0.0, 1.15)
        ax.set_xlabel("Two-Sample Kolmogorov–Smirnov D")
        ax.set_title("D. Empirical Distribution Divergence (KS D)", fontsize=10, fontweight="bold")
        ax.grid(axis="x", alpha=0.25)
        return

    ys = list(range(len(trace_rows)))
    h = 0.34
    ov_vals = [float(r["overlap_pct"]) for r in trace_rows]
    fi_vals = [float(r["forced_idle_pct"]) for r in trace_rows]
    ax.barh([y - h / 2 for y in ys], ov_vals, height=h, color=COLOR_UNISOLATED, label="Concurrent Overlap %")
    ax.barh([y + h / 2 for y in ys], fi_vals, height=h, color=COLOR_CONTROL, label="Forced-Idle swapper %")
    for y_idx, r in enumerate(trace_rows):
        cd = r.get("case_d_transitions", "0")
        r_sw = r.get("runnable_preemptions_to_idle", "0")
        note = f"ov={float(r['overlap_pct']):.4f}% | fi={float(r['forced_idle_pct']):.1f}%\n(Case D={cd}, R={r_sw})"
        x_pos = max(ov_vals[y_idx], fi_vals[y_idx]) + 2.0
        ax.text(x_pos, y_idx, note, va="center", ha="left", fontsize=7.5, color=COLOR_DARK)
    ax.set_yticks(ys)
    ax.set_yticklabels([r["label"] for r in trace_rows], fontsize=8)
    ax.set_ylim(len(trace_rows) + 0.35, -0.55)
    ax.set_xlim(0.0, 158.0)
    ax.set_xlabel("Share of Observation Window (%)")
    ax.set_title("D. KVM x86-tsc Temporal Audit & Case D Preemptions", fontsize=10, fontweight="bold")
    ax.legend(fontsize=7.5, loc=LOC_LOWER_RIGHT)
    ax.grid(axis="x", alpha=0.25)


def run_matrix_scorecard(
    full_metrics_csv: pathlib.Path,
    out_pdf: Optional[pathlib.Path],
    out_svg: Optional[pathlib.Path],
) -> int:
    """Render 2x2 full B2–B8b empirical verification matrix scorecard."""
    if not _check_required_files((full_metrics_csv,), "matrix"):
        return EXIT_INCONCLUSIVE
    rows = _read_csv_rows(full_metrics_csv)
    if not rows:
        print(f"ERROR: No rows found in {full_metrics_csv}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.patches as mpatches
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 2, figsize=(15.4, 10.2))
    fig.suptitle(
        "CoreSched-SQUIP-Auditor — Full B2–B8b Empirical Verification Matrix",
        fontsize=13,
        fontweight="bold",
    )

    _plot_matrix_panel_a_welch(axes[0][0], rows, mpatches)
    _plot_matrix_panel_b_classifier(axes[0][1], rows)
    _plot_matrix_panel_c_mi(axes[1][0], rows)
    _plot_matrix_panel_d_temporal(axes[1][1], rows)

    fig.tight_layout(rect=(0, 0, 1, 0.96))
    _save_figure(fig, out_pdf, out_svg)
    plt.close(fig)
    return EXIT_PASS


def _ordered_perf_policies(by_pol: dict[str, list[dict]]) -> list[str]:
    ordered = [p for p in PERF_POLICY_ORDER if p in by_pol]
    extras = [p for p in by_pol if p not in PERF_POLICY_ORDER]
    return ordered + extras


def _summarize_perf_policies(perf_rows: list[dict]) -> list[dict]:
    by_pol: dict[str, list[dict]] = {}
    for r in perf_rows:
        by_pol.setdefault(r["policy"], []).append(r)

    stats_list: list[dict] = []
    for pol in _ordered_perf_policies(by_pol):
        grp = by_pol[pol]
        durs = [float(r["duration_ms"]) for r in grp]
        tclk = [float(r["task_clock_ms"]) for r in grp]
        cycs = [float(r["cycles"]) for r in grp]
        insts = [float(r["instructions"]) for r in grp]
        ctxs = [float(r["context_switches"]) for r in grp]
        ipcs = [i / c if c > 0 else 0.0 for i, c in zip(insts, cycs)]
        utils = [(t / d) * 100.0 if d > 0 else 0.0 for t, d in zip(tclk, durs)]
        stats_list.append(
            {
                "policy": pol,
                "label": PERF_POLICY_LABELS.get(pol, pol.replace("_", "\n")),
                "durs": durs,
                "tclk": tclk,
                "cycs": cycs,
                "insts": insts,
                "ctxs": ctxs,
                "med_dur": float(np.median(durs)),
                "med_tclk": float(np.median(tclk)),
                "med_cyc_b": float(np.median(cycs)) / 1e9,
                "med_inst_b": float(np.median(insts)) / 1e9,
                "med_ipc": float(np.median(ipcs)),
                "med_util": float(np.median(utils)),
                "med_ctx": float(np.median(ctxs)),
                "q25_ctx": float(np.percentile(ctxs, 25.0)),
                "q75_ctx": float(np.percentile(ctxs, 75.0)),
            }
        )
    return stats_list


def _plot_perf_panel_a_duration(ax, pol_stats: list[dict]) -> None:
    xs = list(range(len(pol_stats)))
    w = 0.36
    durs = [s["med_dur"] for s in pol_stats]
    tclks = [s["med_tclk"] for s in pol_stats]
    base_dur = next((s["med_dur"] for s in pol_stats if s["policy"] == "baseline_cookie0"), durs[0])
    ax.bar([x - w / 2 for x in xs], durs, width=w, color=COLOR_CONTROL, label="Wall Duration (ms)")
    ax.bar([x + w / 2 for x in xs], tclks, width=w, color=COLOR_LIGHT_BLUE, edgecolor=COLOR_ISOLATED, label="CPU Task-Clock (ms)")
    rng = np.random.default_rng(42)
    for x_idx, s in enumerate(pol_stats):
        jit = rng.uniform(-0.07, 0.07, size=len(s["durs"]))
        ax.scatter([x_idx - w / 2 + j for j in jit], s["durs"], color=COLOR_DARK, s=11, alpha=0.55, zorder=4)
        pct = (s["med_dur"] - base_dur) / base_dur * 100.0 if base_dur > 0 else 0.0
        sign = "+" if pct >= 0 else ""
        lbl = f"{s['med_dur']:.1f} ms\n(Base)" if s["policy"] == "baseline_cookie0" else f"{s['med_dur']:.1f} ms\n({sign}{pct:.2f}%)"
        ax.text(x_idx - w / 2, max(s["med_dur"], s["med_tclk"]) + max(durs) * 0.03, lbl, ha="center", va="bottom", fontsize=7.6, fontweight="bold", color=COLOR_DARK)
    ax.set_xticks(xs)
    ax.set_xticklabels([s["label"] for s in pol_stats], fontsize=8.3)
    ax.set_ylim(0.0, max(durs, default=1.0) * 1.24)
    ax.set_ylabel("Milliseconds (ms)")
    ax.set_title("A. Wall Duration vs. Active CPU Task-Clock", fontsize=10, fontweight="bold")
    ax.legend(fontsize=7.6, loc="upper right")
    ax.grid(axis="y", alpha=0.25)


def _plot_perf_panel_b_ipc_util(ax, pol_stats: list[dict]) -> None:
    xs = list(range(len(pol_stats)))
    ipcs = [s["med_ipc"] for s in pol_stats]
    utils = [s["med_util"] for s in pol_stats]
    w = 0.36
    ax.bar([x - w / 2 for x in xs], ipcs, width=w, color=COLOR_ISOLATED, label="Median IPC (left)")
    ax_r = ax.twinx()
    ax_r.bar([x + w / 2 for x in xs], utils, width=w, color=COLOR_SECONDARY, alpha=0.85, label="CPU Util % (right)")
    for x_idx, (ipc, util) in enumerate(zip(ipcs, utils)):
        eff = ipc * (util / 100.0)
        ax.text(x_idx - w / 2, ipc + 0.06, f"{ipc:.2f}", ha="center", va="bottom", fontsize=7.8, fontweight="bold", color=COLOR_PRIMARY_ACCENT)
        ax_r.text(x_idx + w / 2, util + 2.5, f"{util:.1f}%\n(eff={eff:.2f})", ha="center", va="bottom", fontsize=7.2, color=COLOR_DARK)
    ax.set_xticks(xs)
    ax.set_xticklabels([s["label"] for s in pol_stats], fontsize=8.3)
    ax.set_ylim(0.0, max(ipcs, default=2.0) * 1.28)
    ax_r.set_ylim(0.0, 128.0)
    ax.set_ylabel("Instructions per Cycle (IPC)")
    ax_r.set_ylabel("CPU Utilization Ratio (%)")
    ax.set_title("B. Contention Relief Doubles IPC (IPC × Util ≈ Const.)", fontsize=10, fontweight="bold")
    ax.grid(axis="y", alpha=0.25)
    h1, l1 = ax.get_legend_handles_labels()
    h2, l2 = ax_r.get_legend_handles_labels()
    if h1 or h2:
        ax.legend(h1 + h2, l1 + l2, fontsize=7.5, loc=LOC_UPPER_LEFT)


def _plot_perf_panel_c_cycles_inst(ax, pol_stats: list[dict]) -> None:
    xs = list(range(len(pol_stats)))
    w = 0.36
    cycs_b = [s["med_cyc_b"] for s in pol_stats]
    insts_b = [s["med_inst_b"] for s in pol_stats]
    base_cyc = next((s["med_cyc_b"] for s in pol_stats if s["policy"] == "baseline_cookie0"), cycs_b[0])
    ax.bar([x - w / 2 for x in xs], cycs_b, width=w, color=COLOR_UNISOLATED, alpha=0.85, label="Median Cycles (×10⁹)")
    ax.bar([x + w / 2 for x in xs], insts_b, width=w, color=COLOR_SLATE, alpha=0.85, label="Retired Instructions (×10⁹)")
    max_y = max(cycs_b + insts_b, default=1.0)
    for x_idx, (c_b, i_b) in enumerate(zip(cycs_b, insts_b)):
        delta = (c_b - base_cyc) / base_cyc * 100.0 if base_cyc > 0 else 0.0
        note = f"{c_b:.2f}B" if abs(delta) < 1.0 else f"{c_b:.2f}B\n({delta:+.0f}%)"
        ax.text(x_idx - w / 2, c_b + max_y * 0.025, note, ha="center", va="bottom", fontsize=7.4, fontweight="bold", color=COLOR_DARK)
        ax.text(x_idx + w / 2, i_b + max_y * 0.025, f"{i_b:.2f}B", ha="center", va="bottom", fontsize=7.4, color=COLOR_DARK)
    ax.set_xticks(xs)
    ax.set_xticklabels([s["label"] for s in pol_stats], fontsize=8.3)
    ax.set_ylim(0.0, max_y * 1.24)
    ax.set_ylabel("Count (Billions, ×10⁹)")
    ax.set_title("C. Constant Work (~3.24B Inst) at Half the Cycles", fontsize=10, fontweight="bold")
    ax.legend(fontsize=7.6, loc="upper right")
    ax.grid(axis="y", alpha=0.25)


def _plot_perf_panel_d_ctx_switches(ax, pol_stats: list[dict]) -> None:
    xs = list(range(len(pol_stats)))
    meds = [s["med_ctx"] for s in pol_stats]
    yerr_lo = [max(0.0, s["med_ctx"] - s["q25_ctx"]) for s in pol_stats]
    yerr_hi = [max(0.0, s["q75_ctx"] - s["med_ctx"]) for s in pol_stats]
    ax.bar(xs, meds, yerr=[yerr_lo, yerr_hi], capsize=4, width=0.52, color=[COLOR_ISOLATED if s["policy"] == "distinct_cookies" else COLOR_NEUTRAL for s in pol_stats], alpha=0.78, label="Median ± IQR")
    rng = np.random.default_rng(7)
    max_y = max(meds, default=10.0)
    for x_idx, s in enumerate(pol_stats):
        jit = rng.uniform(-0.10, 0.10, size=len(s["ctxs"]))
        ax.scatter([x_idx + j for j in jit], s["ctxs"], color=COLOR_DARK, s=14, alpha=0.65, zorder=4)
        max_y = max(max_y, max(s["ctxs"], default=0.0))
        ax.text(x_idx, max(s["q75_ctx"], s["med_ctx"]) + 4.0, f"{s['med_ctx']:.0f}", ha="center", va="bottom", fontsize=8.2, fontweight="bold", color=COLOR_DARK)
    ax.set_xticks(xs)
    ax.set_xticklabels([s["label"] for s in pol_stats], fontsize=8.3)
    ax.set_ylim(0.0, max_y * 1.22)
    ax.set_ylabel("Context Switches (count)")
    ax.set_title("D. Forced-Idle Scheduling Tax Across 30 Repeats", fontsize=10, fontweight="bold")
    ax.legend(fontsize=7.6, loc=LOC_UPPER_LEFT)
    ax.grid(axis="y", alpha=0.25)


def run_perf_mechanism(
    perf_csv: pathlib.Path,
    perf_summary_csv: Optional[pathlib.Path],
    out_pdf: Optional[pathlib.Path],
    out_svg: Optional[pathlib.Path],
) -> int:
    """Render 2x2 B9 forced-idle IPC x utilization microarchitectural breakdown."""
    req = (perf_csv, perf_summary_csv) if perf_summary_csv is not None else (perf_csv,)
    if not _check_required_files(req, "perf"):
        return EXIT_INCONCLUSIVE
    perf_rows = _read_csv_rows(perf_csv)
    if not perf_rows:
        print(f"ERROR: No rows found in {perf_csv}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    pol_stats = _summarize_perf_policies(perf_rows)
    base_s = next((s for s in pol_stats if s["policy"] == "baseline_cookie0"), pol_stats[0])
    dist_s = next((s for s in pol_stats if s["policy"] == "distinct_cookies"), None)
    if dist_s is not None and base_s["med_dur"] > 0:
        oh_pct = (dist_s["med_dur"] - base_s["med_dur"]) / base_s["med_dur"] * 100.0
        suptitle = f"B9 Forced-Idle Microarchitectural Mechanism: Why {oh_pct:+.2f}% Overhead Instead of +100%"
    else:
        suptitle = "B9 Four-Policy Forced-Idle Microarchitectural Decomposition"

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 2, figsize=(14.8, 9.8))
    fig.suptitle(suptitle, fontsize=13, fontweight="bold")

    _plot_perf_panel_a_duration(axes[0][0], pol_stats)
    _plot_perf_panel_b_ipc_util(axes[0][1], pol_stats)
    _plot_perf_panel_c_cycles_inst(axes[1][0], pol_stats)
    _plot_perf_panel_d_ctx_switches(axes[1][1], pol_stats)

    fig.tight_layout(rect=(0, 0, 1, 0.96))
    _save_figure(fig, out_pdf, out_svg)
    plt.close(fig)
    return EXIT_PASS


def _extract_eval_repeat_series(label: str, ev: dict) -> dict:
    cons = ev.get("consensus")
    if isinstance(cons, dict) and cons.get("per_repeat"):
        reps = cons["per_repeat"]
        t_vals = [float(r["max_abs_welch_t"]) for r in reps if r.get("max_abs_welch_t") is not None]
        mi_vals = [float(r["mi_corrected_bits"]) for r in reps if r.get("mi_corrected_bits") is not None]
        ba_vals = [float(r["balanced_accuracy"]) * 100.0 for r in reps if r.get("balanced_accuracy") is not None]
        n_rep = int(cons.get("repeats", len(reps)))
        agree = str(cons.get("agreement_label", f"{n_rep}/{n_rep}"))
        agree_cnt = int(cons.get("agreement_count", n_rep))
    else:
        t_vals = [float(ev["welch_dudect"]["max_abs_welch_t"])]
        mi_vals = [float(ev["permutation_baseline"]["mi_corrected_bits"])]
        ba_vals = [float(ev["heldout_classification"]["balanced_accuracy"]) * 100.0]
        n_rep = 1
        agree = "1/1"
        agree_cnt = 1
    return {
        "label": label,
        "mode": str(ev.get("mode", "")),
        "color": _mode_color(str(ev.get("mode", ""))),
        "repeats": n_rep,
        "agreement_label": agree,
        "agreement_pct": (agree_cnt / n_rep * 100.0) if n_rep > 0 else 0.0,
        "max_abs_welch_t": t_vals,
        "mi_corrected_bits": mi_vals,
        "balanced_accuracy_pct": ba_vals,
    }


def _extract_overlap_repeat_series(label: str, ov: dict) -> dict:
    cons = ov.get("consensus")
    if isinstance(cons, dict) and cons.get("per_repeat"):
        reps = cons["per_repeat"]
        ov_vals = [float(r["concurrent_overlap_pct"]) for r in reps if r.get("concurrent_overlap_pct") is not None]
        cd_vals = [float(r["total_transitions"]) for r in reps if r.get("total_transitions") is not None]
        n_rep = int(cons.get("repeats", len(reps)))
        agree = str(cons.get("agreement_label", f"{n_rep}/{n_rep}"))
    else:
        ov_vals = [float(ov["overlap"]["concurrent_overlap_pct"])]
        cd_vals = [float(ov["case_d"]["total_transitions"])]
        n_rep = 1
        agree = "1/1"
    is_violation = ov.get("verdict") == "OVERLAP_VIOLATION"
    return {
        "label": label,
        "color": COLOR_UNISOLATED if is_violation else COLOR_CONTROL,
        "repeats": n_rep,
        "agreement_label": agree,
        "concurrent_overlap_pct": ov_vals,
        "med_case_d": float(np.median(cd_vals)) if cd_vals else 0.0,
    }


def _compute_stab_label_x(
    ent: dict,
    peak_x: float,
    log_scale: bool,
    threshold: Optional[float],
) -> float:
    if log_scale and peak_x > 50.0:
        return ent["_max"] * 1.12 + 0.25
    x_pos = ent["_max"] + max(peak_x * 0.032, 0.015)
    if threshold is not None and ent["_max"] < threshold:
        return max(x_pos, threshold + max(peak_x * 0.022, 0.015))
    return x_pos


def _plot_stab_horizontal_distro(
    ax,
    entries: list[dict],
    value_key: str,
    xlabel: str,
    title: str,
    log_scale: bool = False,
    threshold: Optional[float] = None,
    threshold_lbl: Optional[str] = None,
) -> None:
    rng = np.random.default_rng(19)
    ys = list(range(len(entries)))
    peak_x = 0.0
    for y_idx, ent in enumerate(entries):
        vals = ent.get(value_key) or [0.0]
        med = float(np.median(vals))
        q25, q75 = (float(v) for v in np.percentile(vals, [25.0, 75.0]))
        peak_x = max(peak_x, max(vals))
        col = ent["color"]
        jit = rng.uniform(-0.16, 0.16, size=len(vals))
        ax.barh([y_idx], [max(q75 - q25, 1e-9)], left=[q25], height=0.34, color=col, alpha=0.28)
        ax.scatter(vals, [y_idx + j for j in jit], color=col, s=22, alpha=0.72, zorder=3)
        ax.scatter([med], [y_idx], color=COLOR_DARK, marker="D", s=42, zorder=5)
        ent["_med"] = med
        ent["_max"] = max(vals)

    if threshold is not None:
        ax.axvline(threshold, color=COLOR_DARK, linestyle="--", linewidth=1.2, label=threshold_lbl)
        ax.legend(fontsize=7.6, loc=LOC_LOWER_RIGHT)
    if log_scale and peak_x > 50.0:
        ax.set_xscale("symlog", linthresh=5.0)
        ax.set_xlim(0.0, max(peak_x * 6.5, 25.0))
    else:
        span_x = max(peak_x, 0.05)
        ax.set_xlim(-span_x * 0.035, span_x * 1.36)
    for y_idx, ent in enumerate(entries):
        note = f"med={ent['_med']:.3g} ({ent['agreement_label']})"
        x_pos = _compute_stab_label_x(ent, peak_x, log_scale, threshold)
        ax.text(
            x_pos,
            y_idx,
            note,
            va="center",
            ha="left",
            fontsize=7.5,
            color=COLOR_DARK,
            bbox={"facecolor": "white", "edgecolor": "none", "alpha": 0.78, "pad": 0.8},
        )
    ax.set_yticks(ys)
    ax.set_yticklabels([ent["label"] for ent in entries], fontsize=8)
    ax.invert_yaxis()
    ax.set_xlabel(xlabel)
    ax.set_title(title, fontsize=10, fontweight="bold")
    ax.grid(axis="x", alpha=0.25)


def _plot_stab_panel_d_cal_or_agreement(
    ax,
    cal_data: Optional[dict],
    eval_entries: list[dict],
) -> None:
    if cal_data is not None:
        cons = cal_data.get("consensus")
        reps = cons.get("per_repeat", []) if isinstance(cons, dict) else []
        if not reps:
            reps = [{"repeat_id": "r01", "detected_knee_n_muls": cal_data.get("detected_knee_n_muls"), "knee_jump_cycles": cal_data.get("knee_jump_cycles", 0.0)}]
        xs = list(range(len(reps)))
        knees = [float(r.get("detected_knee_n_muls") or 0) for r in reps]
        ax.axhspan(21.0, 24.0, color=COLOR_CONTROL, alpha=0.14, label="Expected Zen 3 Knee [21–24]")
        ax.plot(xs, knees, marker="o", linewidth=1.6, color=COLOR_ISOLATED, label="Detected Stall Knee N")
        for x_idx, r in enumerate(reps):
            jmp = float(r.get("knee_jump_cycles") or 0.0)
            ax.text(x_idx, knees[x_idx] + 0.35, f"N={int(knees[x_idx])}\n(+{jmp:.0f})", ha="center", va="bottom", fontsize=7.2, color=COLOR_DARK)
        agree = cons.get("agreement_label", "1/1") if isinstance(cons, dict) else "1/1"
        ax.set_xticks(xs)
        ax.set_xticklabels([str(r.get("repeat_id", f"r{i + 1:02d}"))[-3:] for i, r in enumerate(reps)], fontsize=8)
        ax.set_ylim(18.0, 27.5)
        ax.set_ylabel("Detected imulq Stall Knee (N)")
        ax.set_title(f"D. B1 Hardware Knee Repeatability ({agree})", fontsize=10, fontweight="bold")
        ax.legend(fontsize=7.5, loc=LOC_LOWER_RIGHT)
        ax.grid(alpha=0.25)
        return

    ys = list(range(len(eval_entries)))
    agrees = [ent["agreement_pct"] for ent in eval_entries]
    ax.barh(ys, agrees, color=[ent["color"] for ent in eval_entries], height=0.6)
    for y_idx, ent in enumerate(eval_entries):
        ax.text(agrees[y_idx] + 1.5, y_idx, f"{ent['agreement_label']} ({agrees[y_idx]:.0f}%)", va="center", ha="left", fontsize=7.8, color=COLOR_DARK)
    ax.set_yticks(ys)
    ax.set_yticklabels([ent["label"] for ent in eval_entries], fontsize=8)
    ax.invert_yaxis()
    ax.set_xlim(0.0, 122.0)
    ax.set_xlabel("Per-Repeat Verdict Agreement (%)")
    ax.set_title("D. Fail-Closed Consensus Verdict Agreement", fontsize=10, fontweight="bold")
    ax.grid(axis="x", alpha=0.25)


def run_repeat_stability(
    eval_specs: list[str],
    overlap_specs: list[str],
    calibration_json: Optional[pathlib.Path],
    out_pdf: Optional[pathlib.Path],
    out_svg: Optional[pathlib.Path],
) -> int:
    """Render 2x2 multi-repeat consensus stability & reproducibility figure."""
    if not eval_specs:
        print("ERROR: At least one --eval-json LABEL=PATH is required.", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    eval_entries: list[dict] = []
    for spec in eval_specs:
        label, path = _parse_label_path(spec)
        if not path.is_file():
            print(f"ERROR: Eval JSON not found for {label!r}: {path}", file=sys.stderr)
            return EXIT_INCONCLUSIVE
        eval_entries.append(_extract_eval_repeat_series(label, _read_json(path)))

    overlap_entries: list[dict] = []
    for spec in overlap_specs:
        label, path = _parse_label_path(spec)
        if not path.is_file():
            print(f"ERROR: Overlap JSON not found for {label!r}: {path}", file=sys.stderr)
            return EXIT_INCONCLUSIVE
        overlap_entries.append(_extract_overlap_repeat_series(label, _read_json(path)))

    cal_data: Optional[dict] = None
    if calibration_json is not None:
        if not calibration_json.is_file():
            print(f"ERROR: Calibration JSON not found: {calibration_json}", file=sys.stderr)
            return EXIT_INCONCLUSIVE
        cal_data = _read_json(calibration_json)

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 2, figsize=(15.4, 10.2))
    fig.suptitle(
        "CoreSched-SQUIP-Auditor — Multi-Repeat Consensus Stability & Reproducibility",
        fontsize=13,
        fontweight="bold",
    )

    _plot_stab_horizontal_distro(
        axes[0][0],
        eval_entries,
        "max_abs_welch_t",
        "max |Welch's t| Across Repeats (symlog)",
        "A. Per-Repeat dudect |t| Spread (Median Diamond + IQR)",
        log_scale=True,
        threshold=WELCH_THRESHOLD,
        threshold_lbl=LABEL_WELCH_THRESHOLD,
    )
    _plot_stab_horizontal_distro(
        axes[0][1],
        eval_entries,
        "mi_corrected_bits",
        "Bias-Corrected Mutual Information I_corr(X;Y) (bits)",
        "B. Per-Repeat Information Leakage Spread",
    )
    if overlap_entries:
        _plot_stab_horizontal_distro(
            axes[1][0],
            overlap_entries,
            "concurrent_overlap_pct",
            "Concurrent Execution Overlap (%)",
            "C. Per-Repeat x86-tsc Trace Overlap Spread",
            threshold=0.5,
            threshold_lbl="Max Allowed Overlap = 0.5%",
        )
    else:
        _plot_stab_horizontal_distro(
            axes[1][0],
            eval_entries,
            "balanced_accuracy_pct",
            "Held-Out Balanced Accuracy (%)",
            "C. Per-Repeat Held-Out Accuracy Spread",
            threshold=50.0,
            threshold_lbl="Chance (50%)",
        )
    _plot_stab_panel_d_cal_or_agreement(axes[1][1], cal_data, eval_entries)

    fig.tight_layout(rect=(0, 0, 1, 0.96))
    _save_figure(fig, out_pdf, out_svg)
    plt.close(fig)
    return EXIT_PASS


_GALLERY_ENTRIES = (
    (
        "secondary_dashboard.svg",
        "1. Reference Microarchitectural Threat & Mitigation Synthesis",
        "Literature channel magnitudes, DIV-SMT single-trace Welch's t sweep, empirical classifier accuracy curve, and published mitigation overheads.",
    ),
    (
        "triangulation_dashboard.svg",
        "2. Literature-to-Primary Empirical Triangulation",
        "Direct comparison of secondary reference benchmarks against primary bare-metal Zen 3 captures across timing separation, throughput, and mutual information.",
    ),
    (
        "experiment_dashboard.svg",
        "3. Bare-Metal Zen 3 Verification Summary (B1, B4, B6, B9)",
        "ALU1 saturation calibration knee, Case D forced-idle verification, dudect/Welch's t comparison, and 4-policy perf overhead.",
    ),
    (
        "matrix_scorecard.svg",
        "4. Full B2-B8b Empirical Verification Matrix",
        "Peak Welch's |t|, Miller-Madow-corrected mutual information, held-out permutation test accuracy, and Victim Class 0/1 timing balance.",
    ),
    (
        "h1_vs_isolated_timeline.svg",
        "5. H1 (--scope thread) Failure vs. Enforced PR_SCHED_CORE Timeline",
        "Real x86-tsc sched_switch intervals contrasting shared-core cookie leakage against enforced SMT forced-idle isolation.",
    ),
    (
        "distribution_before_after.svg",
        "6. Before vs. After Core Scheduling Timing Distributions (B4 vs. B6)",
        "Windowed ECDF and trimmed timing histograms illustrating elimination of Class 0 vs. Class 1 divergence under distinct cookies.",
    ),
    (
        "perf_mechanism.svg",
        "7. B9 Forced-Idle Microarchitectural Mechanism",
        "Four-policy breakdown of wall duration, instructions per cycle, CPU utilization ratio, and core-scheduling context-switch cost.",
    ),
    (
        "repeat_stability.svg",
        "8. Multi-Repeat Consensus Stability & Reproducibility (B1-B8b)",
        "Per-repeat spread of dudect |t|, corrected mutual information, x86-tsc trace overlap, and B1 calibration knee agreement.",
    ),
)

_GALLERY_CSS = """
body { font-family: system-ui, -apple-system, sans-serif; margin: 0; background: #f8fafc; color: #0f172a; line-height: 1.5; }
header { background: #0f172a; color: #f8fafc; padding: 1.6rem 2rem; }
header h1 { margin: 0 0 0.35rem 0; font-size: 1.45rem; }
header p { margin: 0; color: #cbd5e1; font-size: 0.92rem; }
main { max-width: 1420px; margin: 0 auto; padding: 1.5rem 2rem 3rem 2rem; }
.card { background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 1.2rem 1.4rem; margin-bottom: 1.5rem; box-shadow: 0 1px 3px rgba(15, 23, 42, 0.06); }
.card h2 { margin: 0 0 0.35rem 0; font-size: 1.12rem; color: #1e293b; }
.card p.cap { margin: 0 0 0.9rem 0; color: #475569; font-size: 0.9rem; }
.card img { width: 100%; height: auto; display: block; border: 1px solid #f1f5f9; border-radius: 6px; }
table { width: 100%; border-collapse: collapse; font-size: 0.85rem; margin-top: 0.5rem; overflow-x: auto; display: block; }
th, td { border-bottom: 1px solid #e2e8f0; padding: 0.45rem 0.65rem; text-align: left; white-space: nowrap; }
th { background: #f1f5f9; color: #1e293b; font-weight: 600; }
"""


def _render_csv_html_table(csv_path: Optional[pathlib.Path], heading: str) -> str:
    if csv_path is None or not csv_path.is_file():
        return ""
    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    if not rows:
        return ""
    head_cells = "".join(f"<th>{html.escape(cell)}</th>" for cell in rows[0])
    body_rows = "".join(
        "<tr>" + "".join(f"<td>{html.escape(cell)}</td>" for cell in row) + "</tr>"
        for row in rows[1:]
    )
    return (
        f'<section class="card"><h2>{html.escape(heading)}</h2>'
        f"<table><thead><tr>{head_cells}</tr></thead><tbody>{body_rows}</tbody></table></section>"
    )


def _render_svg_card(svg_path: pathlib.Path, heading: str, caption: str) -> str:
    encoded = base64.b64encode(svg_path.read_bytes()).decode("ascii")
    esc_head = html.escape(heading)
    esc_cap = html.escape(caption)
    return (
        f'<section class="card"><h2>{esc_head}</h2>'
        f'<p class="cap">{esc_cap}</p>'
        f'<img src="data:image/svg+xml;base64,{encoded}" alt="{esc_head}" /></section>'
    )


def run_build_gallery(
    figures_dir: pathlib.Path,
    summary_csv: Optional[pathlib.Path],
    perf_summary_csv: Optional[pathlib.Path],
    out_html: pathlib.Path,
    title: str,
) -> int:
    """Package rendered vector SVG infographics and summary CSV tables into a standalone HTML gallery."""
    if not figures_dir.is_dir():
        print(f"ERROR: Figures directory not found: {figures_dir}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    cards = [
        _render_svg_card(figures_dir / fname, heading, caption)
        for fname, heading, caption in _GALLERY_ENTRIES
        if (figures_dir / fname).is_file()
    ]
    if not cards:
        print(f"ERROR: No matching SVG infographics found in {figures_dir}.", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    tables = [
        tbl
        for tbl in (
            _render_csv_html_table(summary_csv, "Experiment Consensus Matrix Summary"),
            _render_csv_html_table(perf_summary_csv, "B9 4-Policy Forced-Idle Performance Summary"),
        )
        if tbl
    ]
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    esc_title = html.escape(title)
    doc = (
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\" />\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />\n"
        f"<title>{esc_title}</title>\n<style>{_GALLERY_CSS}</style>\n</head>\n<body>\n"
        f"<header><h1>{esc_title}</h1>"
        f"<p>Generated {html.escape(stamp)} | Embedded figures: {len(cards)}</p></header>\n"
        "<main>\n" + "\n".join(tables + cards) + "\n</main>\n</body>\n</html>\n"
    )
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(doc, encoding="utf-8")
    return EXIT_PASS


def _add_output_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--out-pdf", required=True)
    sp.add_argument("--out-svg")


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Publication-grade multi-panel vector figure generator.")
    sub = p.add_subparsers(dest="cmd", required=True)

    pa = sub.add_parser("secondary-dashboard", help="Render 2x2 reference secondary & DIV-SMT synthesis figure.")
    pa.add_argument("--secondary-dir", default="data/raw/secondary")
    pa.add_argument("--div-smt-json", default="data/processed/div_smt_welch_t_results.json")
    pa.add_argument("--out-pdf", required=True)
    pa.add_argument("--out-svg")

    pb = sub.add_parser("experiment-dashboard", help="Render 2x2 bare-metal empirical verification summary figure.")
    pb.add_argument(FLAG_CALIBRATION_JSON, required=True)
    pb.add_argument("--overlap-json", required=True)
    pb.add_argument("--unisolated-json", required=True)
    pb.add_argument("--isolated-json", required=True)
    pb.add_argument("--perf-csv", required=True)
    pb.add_argument("--out-pdf", required=True)
    pb.add_argument("--out-svg")

    pd = sub.add_parser("distribution-panel", help="Render 1x2 ECDF + histogram distribution comparison.")
    pd.add_argument("--samples-csv", action="append", required=True, help="Samples CSV (repeatable across runs).")
    pd.add_argument("--labels-csv", action="append", default=[], help="Matching victim labels CSV (repeatable).")
    pd.add_argument("--guard-frac", type=float, default=0.0)
    pd.add_argument(
        "--window-agg",
        choices=["median", "mean"],
        default="median",
        help="Aggregation across observer probes within each victim window (default: median).",
    )
    pd.add_argument("--title", default="Timing Distribution Comparison")
    pd.add_argument("--out-pdf", required=True)
    pd.add_argument("--out-svg")

    pdc = sub.add_parser(
        "distribution-comparison",
        help="Render 2x2 paired Before vs. After PR_SCHED_CORE ECDF + histogram comparison.",
    )
    pdc.add_argument("--unisolated-samples", action="append", required=True, help="Unisolated samples CSV (repeatable).")
    pdc.add_argument("--unisolated-labels", action="append", default=[], help="Unisolated labels CSV (repeatable).")
    pdc.add_argument("--isolated-samples", action="append", required=True, help="Isolated samples CSV (repeatable).")
    pdc.add_argument("--isolated-labels", action="append", default=[], help="Isolated labels CSV (repeatable).")
    pdc.add_argument("--guard-frac", type=float, default=0.10)
    pdc.add_argument("--window-agg", choices=["median", "mean"], default="mean")
    pdc.add_argument("--unisolated-title", default="A. KVM Unisolated Control (B4)")
    pdc.add_argument("--isolated-title", default="B. KVM PR_SCHED_CORE Distinct Cookies (B6)")
    pdc.add_argument("--out-pdf", required=True)
    pdc.add_argument("--out-svg")

    ptc = sub.add_parser(
        "timeline-comparison",
        help="Render 2x1 H1 (--scope thread) vs. enforced (--scope thread-group) timeline.",
    )
    ptc.add_argument("--broken-intervals", required=True)
    ptc.add_argument("--broken-report", required=True)
    ptc.add_argument("--isolated-intervals", required=True)
    ptc.add_argument("--isolated-report", required=True)
    ptc.add_argument("--window-ms", type=float, default=120.0)
    ptc.add_argument("--broken-title", default="A. H1 Scope Failure Control — --scope thread (B5)")
    ptc.add_argument("--isolated-title", default="B. Enforced Thread-Group Isolation — --scope thread-group (B6)")
    ptc.add_argument("--out-pdf", required=True)
    ptc.add_argument("--out-svg")

    ptri = sub.add_parser(
        "triangulation-dashboard",
        help="Render 2x2 primary bare-metal vs. reference literature triangulation figure.",
    )
    ptri.add_argument("--secondary-dir", default="data/raw/secondary")
    ptri.add_argument("--div-smt-json", default="data/processed/div_smt_welch_t_results.json")
    ptri.add_argument(FLAG_CALIBRATION_JSON, required=True)
    ptri.add_argument("--full-metrics-csv", required=True)
    ptri.add_argument(FLAG_PERF_SUMMARY_CSV, required=True)
    _add_output_args(ptri)

    pms = sub.add_parser(
        "matrix-scorecard",
        help="Render 2x2 full B2–B8b empirical verification matrix scorecard.",
    )
    pms.add_argument("--full-metrics-csv", required=True)
    _add_output_args(pms)

    ppm = sub.add_parser(
        "perf-mechanism",
        help="Render 2x2 B9 forced-idle IPC x utilization microarchitectural breakdown.",
    )
    ppm.add_argument("--perf-csv", required=True)
    ppm.add_argument(FLAG_PERF_SUMMARY_CSV)
    _add_output_args(ppm)

    prs = sub.add_parser(
        "repeat-stability",
        help="Render 2x2 multi-repeat consensus stability & reproducibility figure.",
    )
    prs.add_argument("--eval-json", action="append", required=True, help="LABEL=PATH to eval.json (repeatable).")
    prs.add_argument("--overlap-json", action="append", default=[], help="LABEL=PATH to overlap_report.json (optional).")
    prs.add_argument(FLAG_CALIBRATION_JSON, help="Optional B1 consensus calibration_summary.json.")
    _add_output_args(prs)

    pbg = sub.add_parser(
        "build-gallery",
        help="Bundle rendered SVG infographics and summary CSV tables into a self-contained HTML viewer.",
    )
    pbg.add_argument("--figures-dir", default="docs/figures")
    pbg.add_argument("--summary-csv")
    pbg.add_argument(FLAG_PERF_SUMMARY_CSV)
    pbg.add_argument("--out-html", required=True)
    pbg.add_argument(
        "--title",
        default="CoreSched-SQUIP-Auditor - Automated Benchmark & Infographic Report",
    )
    return p


def _cmd_secondary_dashboard(args: argparse.Namespace) -> int:
    return run_secondary_dashboard(
        _resolve_safe_path(args.secondary_dir),
        _resolve_safe_path(args.div_smt_json),
        _resolve_safe_path(args.out_pdf),
        _resolve_opt_path(args.out_svg),
    )


def _cmd_experiment_dashboard(args: argparse.Namespace) -> int:
    return run_experiment_dashboard(
        _resolve_safe_path(args.calibration_json),
        _resolve_safe_path(args.overlap_json),
        _resolve_safe_path(args.unisolated_json),
        _resolve_safe_path(args.isolated_json),
        _resolve_safe_path(args.perf_csv),
        _resolve_safe_path(args.out_pdf),
        _resolve_opt_path(args.out_svg),
    )


def _cmd_distribution_comparison(args: argparse.Namespace) -> int:
    return run_distribution_comparison(
        [_resolve_safe_path(p) for p in args.unisolated_samples],
        [_resolve_safe_path(p) for p in args.unisolated_labels] if args.unisolated_labels else None,
        [_resolve_safe_path(p) for p in args.isolated_samples],
        [_resolve_safe_path(p) for p in args.isolated_labels] if args.isolated_labels else None,
        args.guard_frac,
        args.window_agg,
        args.unisolated_title,
        args.isolated_title,
        _resolve_safe_path(args.out_pdf),
        _resolve_opt_path(args.out_svg),
    )


def _cmd_timeline_comparison(args: argparse.Namespace) -> int:
    return run_timeline_comparison(
        _resolve_safe_path(args.broken_intervals),
        _resolve_safe_path(args.broken_report),
        _resolve_safe_path(args.isolated_intervals),
        _resolve_safe_path(args.isolated_report),
        args.window_ms,
        args.broken_title,
        args.isolated_title,
        _resolve_safe_path(args.out_pdf),
        _resolve_opt_path(args.out_svg),
    )


def _cmd_distribution_panel(args: argparse.Namespace) -> int:
    return run_distribution_panel(
        [_resolve_safe_path(p) for p in args.samples_csv],
        [_resolve_safe_path(p) for p in args.labels_csv] if args.labels_csv else None,
        args.guard_frac,
        args.title,
        _resolve_safe_path(args.out_pdf),
        _resolve_opt_path(args.out_svg),
        window_agg=args.window_agg,
    )


def _cmd_triangulation_dashboard(args: argparse.Namespace) -> int:
    return run_triangulation_dashboard(
        _resolve_safe_path(args.secondary_dir),
        _resolve_safe_path(args.div_smt_json),
        _resolve_safe_path(args.calibration_json),
        _resolve_safe_path(args.full_metrics_csv),
        _resolve_safe_path(args.perf_summary_csv),
        _resolve_safe_path(args.out_pdf),
        _resolve_opt_path(args.out_svg),
    )


def _cmd_matrix_scorecard(args: argparse.Namespace) -> int:
    return run_matrix_scorecard(
        _resolve_safe_path(args.full_metrics_csv),
        _resolve_safe_path(args.out_pdf),
        _resolve_opt_path(args.out_svg),
    )


def _cmd_perf_mechanism(args: argparse.Namespace) -> int:
    return run_perf_mechanism(
        _resolve_safe_path(args.perf_csv),
        _resolve_opt_path(args.perf_summary_csv),
        _resolve_safe_path(args.out_pdf),
        _resolve_opt_path(args.out_svg),
    )


def _cmd_repeat_stability(args: argparse.Namespace) -> int:
    return run_repeat_stability(
        args.eval_json,
        args.overlap_json,
        _resolve_opt_path(args.calibration_json),
        _resolve_safe_path(args.out_pdf),
        _resolve_opt_path(args.out_svg),
    )


def _cmd_build_gallery(args: argparse.Namespace) -> int:
    return run_build_gallery(
        _resolve_safe_path(args.figures_dir),
        _resolve_opt_path(args.summary_csv),
        _resolve_opt_path(args.perf_summary_csv),
        _resolve_safe_path(args.out_html),
        args.title,
    )


_CLI_DISPATCH = {
    "secondary-dashboard": _cmd_secondary_dashboard,
    "experiment-dashboard": _cmd_experiment_dashboard,
    "distribution-comparison": _cmd_distribution_comparison,
    "timeline-comparison": _cmd_timeline_comparison,
    "distribution-panel": _cmd_distribution_panel,
    "triangulation-dashboard": _cmd_triangulation_dashboard,
    "matrix-scorecard": _cmd_matrix_scorecard,
    "perf-mechanism": _cmd_perf_mechanism,
    "repeat-stability": _cmd_repeat_stability,
    "build-gallery": _cmd_build_gallery,
}


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    handler = _CLI_DISPATCH[args.cmd]
    try:
        return handler(args)
    except (FileNotFoundError, ValueError, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE


if __name__ == "__main__":
    raise SystemExit(main())
