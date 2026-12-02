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
"""

from __future__ import annotations

import argparse
import csv
import json
import pathlib
import sys
from typing import Optional

import numpy as np

ANALYSIS_DIR = pathlib.Path(__file__).resolve().parent
if str(ANALYSIS_DIR) not in sys.path:
    sys.path.insert(0, str(ANALYSIS_DIR))

import contention_analyzer as ca  # noqa: E402

EXIT_PASS = 0
EXIT_INCONCLUSIVE = 2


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

    # Panel A: Matched Taram et al. (2022) Table 1 AMD Zen 2 vs Intel Skylake shared pipeline channels.
    zen_map: dict[str, float] = {}
    intel_map: dict[str, float] = {}
    for r in chan_rows:
        if r["source_apa"] != "Taram et al. (2022)":
            continue
        struct = r["channel_type"].replace("SecSMT ", "").replace(" Bandwidth", "")
        val = float(r["throughput_kbit_s"]) if r["throughput_kbit_s"] else 0.0
        if "AMD Zen 2" in r["microarchitecture"]:
            zen_map[struct] = val
        elif "Intel Skylake" in r["microarchitecture"]:
            intel_map[struct] = val
    matched_structs = [
        ("L1d Read BW", "L1d Read BW", "L1d Read BW"),
        ("L1 dCache", "L1 dCache", "L1 dCache"),
        ("L1 iCache", "L1 iCache", "L1 iCache"),
        ("Decode/Issue", "Decode/Issue", "Decode/Issue"),
        ("dTLB", "dTLB", "dTLB"),
        ("Fetch", "Fetch", "Fetch"),
        ("Exec Ports", "Execution Ports", "Execution Ports"),
        ("BTB", "BTB", "BTB"),
    ]

    # Panel B: Cross-VM covert channels & residual IPI boundary (log kbit/s).
    panel_b_items: list[tuple[str, float, str]] = []
    for r in chan_rows:
        u = r["microarchitecture"]
        tp_raw = r["throughput_kbit_s"]
        if not tp_raw:
            continue
        tp = float(tp_raw)
        if "Gast et al." in r["source_apa"] and "KVM" in u and "True Capacity" not in u:
            panel_b_items.append((u.replace("AMD ", ""), tp, "#1d4ed8"))
        elif "Rauscher" in r["source_apa"] and "KVM" in u:
            panel_b_items.append(("Sapphire Rapids KVM IPI", tp, "#dc2626"))
        elif "Liu et al." in u:
            panel_b_items.append(("LLC Prime+Probe (Cross-VM)", tp, "#475569"))
        elif "Pessl et al." in u:
            panel_b_items.append(("DRAMA Row-Buffer (Cross-VM)", tp, "#475569"))
    panel_b_items.sort(key=lambda it: it[1])

    # Panel C: DIV-SMT accuracy curve vs 10k reference balanced accuracy + permutation 95% null band.
    main_rows = [r for r in acc_rows if int(r["n_traces"]) < 100]
    sweep_100 = [r for r in acc_rows if int(r["n_traces"]) == 100]
    ns = [int(r["n_traces"]) for r in main_rows]
    med_accs = [float(r["median_accuracy_pct"]) for r in main_rows]
    p95_accs = [float(r["p95_accuracy_pct"]) for r in main_rows]
    ta_bal = t_a["heldout_classification"]["balanced_accuracy"] * 100.0
    ci_lo = t_a["permutation_baseline"]["perm_bal_acc_ci95_low"] * 100.0
    ci_hi = t_a["permutation_baseline"]["perm_bal_acc_ci95_high"] * 100.0
    ta_t = t_a["welch_dudect"]["max_abs_welch_t"]

    # Panel D: Mitigation overhead benchmarks (Faggioli STREAM/sysbench midpoints + SecSMT SPEC2017).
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
            short_m = r["mitigation_mechanism"].replace("SecSMT Full Pipeline ", "SecSMT ")
            ovh_labels.append(short_m)
            ovh_vals.append(float(r["overhead_mean_pct"]))
            ovh_colours.append("#d97706")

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
        loc="lower right",
        fontsize=7.5,
    )
    ax_b.grid(axis="x", alpha=0.25)

    # Panel C
    ax_c = axes[1][0]
    ax_c.plot(ns, med_accs, marker="o", linewidth=1.8, color="#1d4ed8", label="DIV-SMT Median Accuracy (%)")
    ax_c.fill_between(ns, med_accs, p95_accs, color="#93c5fd", alpha=0.35, label="Median–P95 Band")
    if sweep_100:
        acc_100 = float(sweep_100[0]["median_accuracy_pct"])
        ax_c.scatter(
            [100],
            [acc_100],
            marker="D",
            color="#d97706",
            zorder=5,
            s=45,
            label=f"n=100 sweep agg. ({acc_100:.1f}%)",
        )
    ax_c.axhspan(ci_lo, ci_hi, color="#64748b", alpha=0.18, label=f"10k Reference Null CI95 ([{ci_lo:.1f}%, {ci_hi:.1f}%])")
    ax_c.scatter([1], [ta_bal], color="#dc2626", zorder=5, s=55, label=f"Reference 10k Held-Out ({ta_bal:.2f}%, |t|={ta_t:.1f})")
    ax_c.set_xlabel("Aggregated Traces (n_traces)")
    ax_c.set_ylabel("Oracle Balanced Accuracy (%)")
    ax_c.set_title("C. DIV-SMT Multi-Trace Scaling (Schröder et al., 2024)", fontsize=10, fontweight="bold")
    ax_c.legend(fontsize=7.5, loc="lower right")
    ax_c.grid(alpha=0.25)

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
    pol_names = list(by_pol.keys())
    pol_meds = [float(np.median(by_pol[p])) for p in pol_names]

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 2, figsize=(13.8, 9.0))
    fig.suptitle(
        "CoreSched-SQUIP-Auditor — Bare-Metal Zen 3 Verification Summary",
        fontsize=13,
        fontweight="bold",
    )

    # Panel A: Calibration knee
    ax_a = axes[0][0]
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

    # Panel B: Case D overlap & forced idle breakdown
    ax_b = axes[0][1]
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

    # Panel C: dudect |t| suppression curve
    ax_c = axes[1][0]
    peak_y = 0.0
    for lbl, ev, col in (
        ("Unisolated Control", uniso, "#dc2626"),
        ("PR_SCHED_CORE (Distinct)", iso, "#2563eb"),
    ):
        curve = ev.get("welch_dudect", {}).get("curve", [])
        if curve:
            xs_c = [pt["percentile"] * 100.0 for pt in curve]
            ys = [pt.get("median_abs_welch_t", abs(pt["welch_t"])) for pt in curve]
            peak_y = max(peak_y, max(ys))
            ev_cons = ev.get("consensus")
            max_t = ev["welch_dudect"]["max_abs_welch_t"]
            if isinstance(ev_cons, dict) and ev_cons.get("repeats", 1) > 1:
                t_stat = ev_cons.get("metrics", {}).get("max_abs_welch_t", {})
                t_lo = t_stat.get("min", max_t)
                t_hi = t_stat.get("max", max_t)
                c_lbl = f"{lbl} (med |t|={max_t:.2f} [{t_lo:.2f}–{t_hi:.2f}], n={ev_cons['repeats']})"
            else:
                c_lbl = f"{lbl} (max |t|={max_t:.2f})"
            ax_c.plot(
                xs_c,
                ys,
                linewidth=1.8,
                color=col,
                label=c_lbl,
            )
            if all("min_abs_welch_t" in pt and "max_abs_welch_t" in pt for pt in curve):
                mins_c = [float(pt["min_abs_welch_t"]) for pt in curve]
                maxs_c = [float(pt["max_abs_welch_t"]) for pt in curve]
                peak_y = max(peak_y, max(maxs_c, default=0.0))
                if any(hi > lo for lo, hi in zip(mins_c, maxs_c)):
                    ax_c.fill_between(xs_c, mins_c, maxs_c, color=col, alpha=0.16)
    ax_c.axhline(4.5, color="#111827", linestyle="--", linewidth=1.2, label="Threshold |t| = 4.5")
    if peak_y > 50.0 and hasattr(ax_c, "set_yscale"):
        ax_c.set_yscale("symlog", linthresh=5.0)
        ax_c.set_ylim(0.0, max(peak_y * 2.5, 10.0))
    else:
        ax_c.set_ylim(0.0, max(peak_y * 1.25, 6.0))
    ax_c.set_xlabel("Upper-Tail Crop Percentile (%)")
    ax_c.set_ylabel("|Welch's t|")
    ax_c.set_title("C. Leakage Suppression (dudect Sweep)", fontsize=10, fontweight="bold")
    ax_c.legend(fontsize=8, loc="upper left")
    ax_c.grid(alpha=0.25)

    # Panel D: 4-policy latency
    ax_d = axes[1][1]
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
    ecdf_title = (
        f"{prefix_label} ECDF (KS D={diag['ks_statistic']:.4f}{run_tag})"
        if prefix_label
        else (
            f"Empirical Cumulative Distribution (1st–99th pct, n={n_runs} runs)"
            if n_runs > 1
            else "Empirical Cumulative Distribution (1st–99th pct)"
        )
    )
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
    hist_title = (
        f"{prefix_label} Density (Cohen's d={diag['cohens_d']:.4f}, Δmed={diag['median_shift']:+.2f}{run_tag})"
        if prefix_label
        else (
            f"Tail-Trimmed Class Distributions (1st–99th pct, n={n_runs} runs)"
            if n_runs > 1
            else "Tail-Trimmed Class Distributions (1st–99th pct)"
        )
    )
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
        v_cpu = int(rep["victim_cpu"])
        o_cpu = int(rep["observer_cpu"])
        win_start_ms, win_end_ms = _select_steady_window_ms(ivs, window_ms)
        span_ms = max(win_end_ms - win_start_ms, 1.0)
        for y_idx, cpu in enumerate([v_cpu, o_cpu]):
            by_dom: dict[str, list[tuple[float, float]]] = {}
            for iv in ivs:
                if iv["cpu"] != cpu:
                    continue
                s_ms = max(iv["t_in_ns"] / 1_000_000.0, win_start_ms)
                e_ms = min(iv["t_out_ns"] / 1_000_000.0, win_end_ms)
                if e_ms > s_ms:
                    by_dom.setdefault(iv["domain"], []).append((s_ms - win_start_ms, e_ms - s_ms))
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


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Publication-grade multi-panel vector figure generator.")
    sub = p.add_subparsers(dest="cmd", required=True)

    pa = sub.add_parser("secondary-dashboard", help="Render 2x2 reference secondary & DIV-SMT synthesis figure.")
    pa.add_argument("--secondary-dir", default="data/raw/secondary")
    pa.add_argument("--div-smt-json", default="data/processed/div_smt_welch_t_results.json")
    pa.add_argument("--out-pdf", required=True)
    pa.add_argument("--out-svg")

    pb = sub.add_parser("experiment-dashboard", help="Render 2x2 bare-metal empirical verification summary figure.")
    pb.add_argument("--calibration-json", required=True)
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
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.cmd == "secondary-dashboard":
        try:
            return run_secondary_dashboard(
                pathlib.Path(args.secondary_dir),
                pathlib.Path(args.div_smt_json),
                pathlib.Path(args.out_pdf),
                pathlib.Path(args.out_svg) if args.out_svg else None,
            )
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_INCONCLUSIVE

    if args.cmd == "experiment-dashboard":
        try:
            return run_experiment_dashboard(
                pathlib.Path(args.calibration_json),
                pathlib.Path(args.overlap_json),
                pathlib.Path(args.unisolated_json),
                pathlib.Path(args.isolated_json),
                pathlib.Path(args.perf_csv),
                pathlib.Path(args.out_pdf),
                pathlib.Path(args.out_svg) if args.out_svg else None,
            )
        except (FileNotFoundError, ValueError, KeyError, json.JSONDecodeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_INCONCLUSIVE

    if args.cmd == "distribution-comparison":
        try:
            return run_distribution_comparison(
                [pathlib.Path(p) for p in args.unisolated_samples],
                [pathlib.Path(p) for p in args.unisolated_labels] if args.unisolated_labels else None,
                [pathlib.Path(p) for p in args.isolated_samples],
                [pathlib.Path(p) for p in args.isolated_labels] if args.isolated_labels else None,
                args.guard_frac,
                args.window_agg,
                args.unisolated_title,
                args.isolated_title,
                pathlib.Path(args.out_pdf),
                pathlib.Path(args.out_svg) if args.out_svg else None,
            )
        except (FileNotFoundError, ValueError, KeyError, json.JSONDecodeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_INCONCLUSIVE

    if args.cmd == "timeline-comparison":
        try:
            return run_timeline_comparison(
                pathlib.Path(args.broken_intervals),
                pathlib.Path(args.broken_report),
                pathlib.Path(args.isolated_intervals),
                pathlib.Path(args.isolated_report),
                args.window_ms,
                args.broken_title,
                args.isolated_title,
                pathlib.Path(args.out_pdf),
                pathlib.Path(args.out_svg) if args.out_svg else None,
            )
        except (FileNotFoundError, ValueError, KeyError, json.JSONDecodeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_INCONCLUSIVE

    try:
        return run_distribution_panel(
            [pathlib.Path(p) for p in args.samples_csv],
            [pathlib.Path(p) for p in args.labels_csv] if args.labels_csv else None,
            args.guard_frac,
            args.title,
            pathlib.Path(args.out_pdf),
            pathlib.Path(args.out_svg) if args.out_svg else None,
            window_agg=args.window_agg,
        )
    except (FileNotFoundError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE


if __name__ == "__main__":
    raise SystemExit(main())
