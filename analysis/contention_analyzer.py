#!/usr/bin/env python3
"""Module 3A: Unified Scientific Python statistical leakage & secondary meta-analysis engine.

Supports both published reference datasets and local rdpru/rdtsc/perf
measurements directly on the APT-pinned Debian 13.8.0 scientific Python stack
(`numpy`, `scipy.stats`, `pandas` with explicit `int64` nanosecond timestamp preservation,
and `scikit-learn`, plus lazy `matplotlib` vector PDF rendering). Supports transparent
`.csv`/`.csv.gz`/`.csv.xz` streaming (`analyze-run --max-rows-per-class`, `O(1)`-memory
`inspect-csv`), eliminating Fayolle et al. (2026) flaws A1, B1-B3, and C4-C7:
  1. Two-sample Welch's t-test with dudect multi-threshold upper-tail percentile
     cropping and median-shifted vectorised prefix sums (Reparaz et al., 2017).
  2. Strict held-out 50/50 stratified split (`Balanced Accuracy`, `F1`, `BER`,
     `ROC-AUC`, `Cohen's d`, two-sample `KS D`, tie-corrected `Mann-Whitney U`)
     plus automatic `victim_equal_time_check` (`|t| <= 4.5` on `duration_ns`).
  3. 1,000-iteration permuted-label baseline (empirical 95% confidence interval).
  4. Permutation-bias-corrected I_corr(X;Y) & Miller-Madow diagnostic (Cock et al., 2014).

Exit codes (3-state contract for `analyze-run`):
  0 = Expected outcome verified (`|t| > 4.5` in `unisolated`, `|t| <= 4.5` in `isolated`/`control`)
  1 = Isolation failure (`|t| > 4.5` detected under `isolated` or `control` mode)
  2 = Inconclusive / cannot tell (failed positive control, insufficient trials, malformed CSV)
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import lzma
import math
import os
import pathlib
import sys
import tempfile
from typing import Optional

import numpy as np
import pandas as pd
import scipy
import sklearn
from scipy import stats
from sklearn.metrics import balanced_accuracy_score, f1_score, roc_auc_score
from sklearn.model_selection import train_test_split

EXIT_PASS = 0
EXIT_VIOLATION = 1
EXIT_INCONCLUSIVE = 2

WELCH_THRESHOLD = 4.5
STRONG_LEAK_THRESHOLD = 10.0
VICTIM_EQUAL_TIME_REL_TOL_PCT = 0.5

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
XLABEL_CROP_PERCENTILE = "Upper-Tail Crop Percentile (%)"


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


def _serialize_path(path: pathlib.Path | str) -> str:
    """Format a path relative to REPO_ROOT when inside the repo so outputs never leak host home paths."""
    p = pathlib.Path(path)
    try:
        resolved = p.resolve()
        return resolved.relative_to(REPO_ROOT.resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)


def scientific_stack_versions() -> dict[str, str]:
    """Return pinned runtime versions of the scientific Python stack."""
    return {
        "numpy": str(np.__version__),
        "scipy": str(scipy.__version__),
        "pandas": str(pd.__version__),
        "sklearn": str(sklearn.__version__),
    }


def _open_csv_text(path: pathlib.Path):
    """Open plain `.csv`, `.csv.gz`, or `.csv.xz` as UTF-8 text for O(1) CSV inspection."""
    name = path.name.lower()
    if name.endswith(".xz"):
        return lzma.open(path, mode="rt", encoding="utf-8", newline="")
    if name.endswith(".gz"):
        return gzip.open(path, mode="rt", encoding="utf-8", newline="")
    return path.open("r", encoding="utf-8", newline="")


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def welch_t_statistic(class0, class1) -> float:
    """Compute Welch's unequal-variance t-statistic (Class 1 - Class 0) in float64."""
    a0 = np.asarray(class0, dtype=np.float64)
    a1 = np.asarray(class1, dtype=np.float64)
    if a0.size < 2 or a1.size < 2:
        return 0.0
    var0 = float(np.var(a0, ddof=1))
    var1 = float(np.var(a1, ddof=1))
    se2 = (var1 / a1.size) + (var0 / a0.size)
    if not math.isfinite(se2) or se2 <= 0.0:
        return 0.0
    return float((np.mean(a1) - np.mean(a0)) / math.sqrt(se2))


def dudect_percentile_thresholds(num_thresholds: int = 40) -> list[float]:
    """Generate inverse-exponential upper-tail percentile thresholds p_i = 1 - 0.5^(10*i/N)."""
    if num_thresholds <= 0:
        return []
    return [1.0 - (0.5 ** (10.0 * i / num_thresholds)) for i in range(1, num_thresholds + 1)]


def dudect_welch_sweep(class0, class1, num_thresholds: int = 40) -> dict:
    """Run raw + vectorised O(N log N) prefix-sum dudect Welch's t-test sweep (Reparaz et al., 2017)."""
    a0 = np.asarray(class0, dtype=np.float64)
    a1 = np.asarray(class1, dtype=np.float64)
    if a0.size == 0 or a1.size == 0:
        return {
            "raw_welch_t": 0.0,
            "max_abs_welch_t": 0.0,
            "signed_max_welch_t": 0.0,
            "best_crop_percentile": 1.0,
            "leak_detected": False,
            "strong_leak": False,
            "curve": [],
        }

    s0 = np.sort(a0)
    s1 = np.sort(a1)
    raw_t = welch_t_statistic(s0, s1)
    pooled_sorted = np.sort(np.concatenate([s0, s1]))

    m0 = float(s0[s0.size // 2])
    m1 = float(s1[s1.size // 2])
    d0 = s0 - m0
    d1 = s1 - m1

    p0_sum = np.empty(s0.size + 1, dtype=np.float64)
    p0_sq = np.empty(s0.size + 1, dtype=np.float64)
    p1_sum = np.empty(s1.size + 1, dtype=np.float64)
    p1_sq = np.empty(s1.size + 1, dtype=np.float64)
    p0_sum[0] = p0_sq[0] = p1_sum[0] = p1_sq[0] = 0.0
    np.cumsum(d0, out=p0_sum[1:])
    np.cumsum(d0 * d0, out=p0_sq[1:])
    np.cumsum(d1, out=p1_sum[1:])
    np.cumsum(d1 * d1, out=p1_sq[1:])

    min_crop_n = 30 if min(s0.size, s1.size) >= 60 else 10
    sweep: list[dict] = []
    best_abs_t = abs(raw_t)
    best_t = raw_t
    best_pct = 1.0

    for pct in dudect_percentile_thresholds(num_thresholds):
        idx_q = min(max(int(math.floor(pct * (pooled_sorted.size - 1))), 0), pooled_sorted.size - 1)
        cutoff = float(pooled_sorted[idx_q])
        n0 = int(np.searchsorted(s0, cutoff, side="right"))
        n1 = int(np.searchsorted(s1, cutoff, side="right"))
        if n0 < min_crop_n or n1 < min_crop_n:
            continue

        s0_1, s0_2 = float(p0_sum[n0]), float(p0_sq[n0])
        s1_1, s1_2 = float(p1_sum[n1]), float(p1_sq[n1])
        mean0 = m0 + (s0_1 / n0)
        mean1 = m1 + (s1_1 / n1)
        var0 = max(0.0, (s0_2 - (s0_1 * s0_1) / n0) / (n0 - 1))
        var1 = max(0.0, (s1_2 - (s1_1 * s1_1) / n1) / (n1 - 1))
        se2 = (var1 / n1) + (var0 / n0)
        t_val = ((mean1 - mean0) / math.sqrt(se2)) if se2 > 0.0 else 0.0

        sweep.append(
            {
                "percentile": round(pct, 6),
                "cutoff_value": cutoff,
                "n0": n0,
                "n1": n1,
                "welch_t": round(t_val, 6),
            }
        )
        if abs(t_val) > best_abs_t:
            best_abs_t = abs(t_val)
            best_t = t_val
            best_pct = pct

    sweep.append(
        {
            "percentile": 1.0,
            "cutoff_value": float(pooled_sorted[-1]),
            "n0": int(s0.size),
            "n1": int(s1.size),
            "welch_t": round(raw_t, 6),
        }
    )
    sweep.sort(key=lambda pt: pt["percentile"])

    return {
        "raw_welch_t": round(raw_t, 6),
        "max_abs_welch_t": round(best_abs_t, 6),
        "signed_max_welch_t": round(best_t, 6),
        "best_crop_percentile": round(best_pct, 6),
        "leak_detected": best_abs_t > WELCH_THRESHOLD,
        "strong_leak": best_abs_t > STRONG_LEAK_THRESHOLD,
        "curve": sweep,
    }


def _class_summary(arr: np.ndarray) -> dict:
    med = float(np.median(arr))
    q25, q75, p95 = (float(v) for v in np.percentile(arr, [25.0, 75.0, 95.0], method="linear"))
    mean_v = float(np.mean(arr))
    var_v = float(np.var(arr, ddof=1)) if arr.size >= 2 else 0.0
    return {
        "n": int(arr.size),
        "mean": round(mean_v, 6),
        "std": round(math.sqrt(var_v), 6),
        "median": round(med, 6),
        "q25": round(q25, 6),
        "q75": round(q75, 6),
        "iqr": round(q75 - q25, 6),
        "p95": round(p95, 6),
        "_raw_mean": mean_v,
        "_raw_var": var_v,
        "_raw_med": med,
    }


def compute_distribution_diagnostics(class0, class1) -> dict:
    """Compute location/spread, Cohen's d, Welch df, SciPy KS D, and Mann-Whitney U."""
    a0 = np.asarray(class0, dtype=np.float64)
    a1 = np.asarray(class1, dtype=np.float64)
    st0 = _class_summary(a0)
    st1 = _class_summary(a1)
    n0 = int(a0.size)
    n1 = int(a1.size)
    var0 = float(st0.pop("_raw_var"))
    var1 = float(st1.pop("_raw_var"))
    mean0 = float(st0.pop("_raw_mean"))
    mean1 = float(st1.pop("_raw_mean"))
    med0 = float(st0.pop("_raw_med"))
    med1 = float(st1.pop("_raw_med"))

    pooled_var = ((max(n0 - 1, 0) * var0) + (max(n1 - 1, 0) * var1)) / max(n0 + n1 - 2, 1)
    cohens_d = ((mean1 - mean0) / math.sqrt(pooled_var)) if pooled_var > 0.0 else 0.0

    se0 = (var0 / n0) if n0 > 0 else 0.0
    se1 = (var1 / n1) if n1 > 0 else 0.0
    se2 = se0 + se1
    denom = ((se1 * se1) / (n1 - 1) if n1 > 1 else 0.0) + ((se0 * se0) / (n0 - 1) if n0 > 1 else 0.0)
    welch_df = ((se2 * se2) / denom) if denom > 0.0 else float(max(n0 + n1 - 2, 1))

    if n0 > 0 and n1 > 0:
        ks_res = stats.ks_2samp(a0, a1)
        mw_res = stats.mannwhitneyu(a1, a0, alternative="two-sided")
        ks_d = float(ks_res.statistic)
        ks_p = float(ks_res.pvalue) if math.isfinite(float(ks_res.pvalue)) else 1.0
        mw_u = float(mw_res.statistic)
        mw_p = float(mw_res.pvalue) if math.isfinite(float(mw_res.pvalue)) else 1.0
    else:
        ks_d, ks_p = 0.0, 1.0
        mw_u, mw_p = 0.0, 1.0

    return {
        "class0": st0,
        "class1": st1,
        "median_shift": round(med1 - med0, 6),
        "cohens_d": round(cohens_d, 6),
        "welch_df": round(welch_df, 3),
        "ks_statistic": round(ks_d, 6),
        "ks_approx_p_value": round(ks_p, 6),
        "mannwhitney_u": round(mw_u, 3),
        "mannwhitney_p_value": round(mw_p, 6),
    }


def compute_victim_equal_time_audit(d0, d1) -> dict:
    """Verify equal-time victim invariant: macro-trial duration_ns shows no meaningful class leak.

    Passes when dudect |t|_max <= 4.5, OR when both classes match within the
    practical equivalence bound (<= 0.5% median difference AND either uncropped
    |raw_t| <= 4.5 or <= 0.5% mean difference) so discrete OS forced-idle bands
    cannot trigger false positives on sub-0.01% shifts.
    """
    a0 = np.asarray(d0, dtype=np.float64)
    a1 = np.asarray(d1, dtype=np.float64)
    if a0.size < 20 or a1.size < 20:
        return {
            "checked": False,
            "reason": f"insufficient_victim_trials (class0={a0.size}, class1={a1.size}, min=20)",
        }
    sweep = dudect_welch_sweep(a0, a1)
    med0 = float(np.median(a0))
    med1 = float(np.median(a1))
    mean0 = float(np.mean(a0))
    mean1 = float(np.mean(a1))
    median_rel_diff_pct = abs(med1 - med0) / max(abs(med0), abs(med1), 1.0) * 100.0
    mean_rel_diff_pct = abs(mean1 - mean0) / max(abs(mean0), abs(mean1), 1.0) * 100.0
    raw_welch_t = float(sweep["raw_welch_t"])
    practically_equal = (
        median_rel_diff_pct <= VICTIM_EQUAL_TIME_REL_TOL_PCT
        and (abs(raw_welch_t) <= WELCH_THRESHOLD or mean_rel_diff_pct <= VICTIM_EQUAL_TIME_REL_TOL_PCT)
    )
    equal_time_passed = bool(sweep["max_abs_welch_t"] <= WELCH_THRESHOLD or practically_equal)
    return {
        "checked": True,
        "class0_median_ns": round(med0, 2),
        "class1_median_ns": round(med1, 2),
        "max_abs_welch_t": sweep["max_abs_welch_t"],
        "raw_welch_t": round(raw_welch_t, 6),
        "median_rel_diff_pct": round(median_rel_diff_pct, 6),
        "mean_rel_diff_pct": round(mean_rel_diff_pct, 6),
        "rel_tol_pct": VICTIM_EQUAL_TIME_REL_TOL_PCT,
        "equal_time_passed": equal_time_passed,
    }


def _confusion_metrics(y_true: np.ndarray, y_pred: np.ndarray) -> dict:
    codes = np.bincount(y_true * 2 + y_pred, minlength=4)
    tn, fp, fn, tp = int(codes[0]), int(codes[1]), int(codes[2]), int(codes[3])
    bal_acc = float(balanced_accuracy_score(y_true, y_pred))
    f1_val = float(f1_score(y_true, y_pred, zero_division=0))
    return {
        "tp": tp,
        "tn": tn,
        "fp": fp,
        "fn": fn,
        "balanced_accuracy": bal_acc,
        "f1_score": f1_val,
        "ber": 1.0 - bal_acc,
    }


def fit_best_1d_threshold(x_train, y_train) -> tuple[float, int]:
    """Vectorised O(N log N) sweep for optimal 1D threshold and polarity (+1/-1) on train."""
    x_arr = np.asarray(x_train, dtype=np.float64)
    y_arr = np.asarray(y_train, dtype=np.int64)
    if x_arr.size == 0:
        return 0.0, 1
    order = np.argsort(x_arr, kind="mergesort")
    xs = x_arr[order]
    ys = y_arr[order]
    total_1 = int(np.sum(ys == 1))
    total_0 = int(ys.size - total_1)
    if total_0 == 0 or total_1 == 0 or xs[0] == xs[-1]:
        return float(xs[0]), 1

    split_idx = np.flatnonzero(xs[:-1] < xs[1:])
    if split_idx.size == 0:
        return float(xs[0]), 1

    cum1 = np.cumsum(ys == 1)
    left_1 = cum1[split_idx]
    left_0 = (split_idx + 1) - left_1
    right_1 = total_1 - left_1
    right_0 = total_0 - left_0
    thrs = (xs[split_idx] + xs[split_idx + 1]) * 0.5

    bal_pos = 0.5 * ((right_1 / total_1) + (left_0 / total_0))
    bal_neg = 0.5 * ((left_1 / total_1) + (right_0 / total_0))
    best_pos_i = int(np.argmax(bal_pos))
    best_neg_i = int(np.argmax(bal_neg))
    if bal_pos[best_pos_i] >= bal_neg[best_neg_i]:
        return float(thrs[best_pos_i]), 1
    return float(thrs[best_neg_i]), -1


def evaluate_heldout_classifier(
    x_all,
    y_all,
    train_fraction: float = 0.5,
    seed: int = 42,
) -> dict:
    """Stratified held-out evaluation via sklearn train_test_split and exact sklearn metrics."""
    x_arr = np.asarray(x_all, dtype=np.float64)
    y_arr = np.asarray(y_all, dtype=np.int64)
    n0 = int(np.sum(y_arr == 0))
    n1 = int(np.sum(y_arr == 1))
    if n0 >= 2 and n1 >= 2 and 0 < int(round(y_arr.size * train_fraction)) < y_arr.size:
        x_train, x_test, y_train, y_test = train_test_split(
            x_arr,
            y_arr,
            train_size=train_fraction,
            stratify=y_arr,
            random_state=seed,
        )
    else:
        x_train, x_test, y_train, y_test = x_arr, x_arr, y_arr, y_arr

    thr, pol = fit_best_1d_threshold(x_train, y_train)
    y_pred_test = ((x_test >= thr) if pol == 1 else (x_test <= thr)).astype(np.int64)
    metrics = _confusion_metrics(y_test, y_pred_test)
    scores = x_test if pol == 1 else -x_test
    roc_auc = float(roc_auc_score(y_test, scores)) if np.unique(y_test).size == 2 else 0.5
    metrics["roc_auc"] = roc_auc

    return {
        "train_n": int(x_train.size),
        "test_n": int(x_test.size),
        "threshold": thr,
        "polarity": ">=" if pol == 1 else "<=",
        "y_test": y_test,
        "y_pred_test": y_pred_test,
        "x_test": x_test,
        "metrics": metrics,
    }


def shannon_mi_bits(bins_x, y_labels) -> float:
    """Vectorised empirical Shannon mutual information I(X_binned; Y) in bits per trial."""
    bx = np.asarray(bins_x, dtype=np.int64)
    yl = np.asarray(y_labels, dtype=np.int64)
    n = int(bx.size)
    if n == 0:
        return 0.0
    _, x_idx = np.unique(bx, return_inverse=True)
    b_eff = int(np.max(x_idx)) + 1
    joint = np.bincount(x_idx * 2 + yl, minlength=b_eff * 2).reshape(b_eff, 2).astype(np.float64)
    px = joint.sum(axis=1, keepdims=True)
    py = joint.sum(axis=0, keepdims=True)
    denom = px * py
    mask = (joint > 0.0) & (denom > 0.0)
    return float(np.sum((joint[mask] / n) * np.log2((joint[mask] * n) / denom[mask])))


def permutation_baseline(
    x_test,
    y_test,
    y_pred_test,
    observed_bal_acc: float,
    permutations: int = 1000,
    num_bins: int = 16,
    seed: int = 42,
) -> dict:
    """Permuted-label null CI, empirical permutation-bias I_corr(X;Y), and Miller-Madow reference."""
    permutations = max(1, permutations)
    x_arr = np.asarray(x_test, dtype=np.float64)
    y_arr = np.asarray(y_test, dtype=np.int64)
    yp_arr = np.asarray(y_pred_test, dtype=np.int64)

    n_test = int(x_arr.size)
    if n_test > 0:
        probs = np.linspace(0.0, 1.0, num_bins + 1)[1:-1]
        edges = np.unique(np.quantile(x_arr, probs, method="lower"))
        x_bins = np.searchsorted(edges, x_arr, side="right").astype(np.int64)
        _, x_idx = np.unique(x_bins, return_inverse=True)
        b_eff = int(np.max(x_idx)) + 1
    else:
        x_idx = np.empty(0, dtype=np.int64)
        b_eff = 0

    mi_raw = shannon_mi_bits(x_idx, y_arr)
    mm_bias = ((b_eff - 1) / (2.0 * n_test * math.log(2.0))) if (n_test > 0 and b_eff > 1) else 0.0

    rng = np.random.default_rng(seed)
    perm_bal_accs = np.empty(permutations, dtype=np.float64)
    perm_mis = np.empty(permutations, dtype=np.float64)

    for k in range(permutations):
        y_perm = rng.permutation(y_arr)
        codes = np.bincount(y_perm * 2 + yp_arr, minlength=4)
        tn_k, fp_k, fn_k, tp_k = int(codes[0]), int(codes[1]), int(codes[2]), int(codes[3])
        tpr_k = tp_k / (tp_k + fn_k) if (tp_k + fn_k) > 0 else 0.0
        tnr_k = tn_k / (tn_k + fp_k) if (tn_k + fp_k) > 0 else 0.0
        perm_bal_accs[k] = 0.5 * (tpr_k + tnr_k)
        perm_mis[k] = shannon_mi_bits(x_idx, y_perm)

    ge_count = int(np.sum(perm_bal_accs >= observed_bal_acc))
    mi_ge_count = int(np.sum(perm_mis >= mi_raw))
    ci95_low, ci95_high = (float(v) for v in np.percentile(perm_bal_accs, [2.5, 97.5], method="lower"))
    mi_perm_mean = float(np.mean(perm_mis))
    mi_perm_ci95_high = float(np.percentile(perm_mis, 97.5, method="lower"))
    mi_corr = max(0.0, mi_raw - mi_perm_mean)

    return {
        "permutations": permutations,
        "perm_bal_acc_mean": round(float(np.mean(perm_bal_accs)), 6),
        "perm_bal_acc_ci95_low": round(ci95_low, 6),
        "perm_bal_acc_ci95_high": round(ci95_high, 6),
        "perm_p_value": round((ge_count + 1) / (permutations + 1), 6),
        "mi_effective_bins": b_eff,
        "mi_raw_bits": round(mi_raw, 6),
        "mi_miller_madow_bias_bits": round(mm_bias, 6),
        "mi_perm_mean_bits": round(mi_perm_mean, 6),
        "mi_perm_ci95_high_bits": round(mi_perm_ci95_high, 6),
        "mi_perm_p_value": round((mi_ge_count + 1) / (permutations + 1), 6),
        "mi_corrected_bits": round(mi_corr, 6),
    }


def _parse_scientific_label_series(series: pd.Series, context_name: str) -> np.ndarray:
    """Strictly parse binary 0/1 numeric labels without bool acceptance or float truncation."""
    if pd.api.types.is_bool_dtype(series.dtype):
        raise ValueError(f"Non-integer boolean label in {context_name}")
    try:
        arr = pd.to_numeric(series, errors="raise").to_numpy(dtype=np.float64)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Non-integer label in {context_name}") from exc
    if not np.all(np.isfinite(arr) & ((arr == 0.0) | (arr == 1.0))):
        raise ValueError(f"Non-binary label in {context_name}")
    return arr.astype(np.int64)


def _extract_label_array(df: pd.DataFrame, csv_path: pathlib.Path) -> np.ndarray:
    if "label" in df.columns:
        return _parse_scientific_label_series(df["label"], csv_path.name)
    if "ty" in df.columns:
        raw_ty = df["ty"].astype(str).str.strip().str.lower()
        mapped = raw_ty.map({"fast": 0, "0": 0, "rand": 1, "slow": 1, "1": 1})
        if mapped.isna().any():
            raise ValueError(f"Unrecognised 'ty' class label in {csv_path.name}")
        return mapped.to_numpy(dtype=np.int64)
    raise ValueError(f"{csv_path} must contain 'label' or 'ty' column; found {sorted(df.columns)}")


def _read_csv_safe(csv_path: pathlib.Path, **kwargs) -> pd.DataFrame:
    try:
        return pd.read_csv(csv_path, compression="infer", **kwargs)
    except (pd.errors.EmptyDataError, pd.errors.ParserError, lzma.LZMAError, OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Failed to parse CSV {csv_path}: {exc}") from exc


def _load_single_csv(
    samples_csv: pathlib.Path,
    max_rows_per_class: Optional[int],
) -> tuple[list[float], list[int], dict]:
    header_cols = list(_read_csv_safe(samples_csv, nrows=0).columns)
    val_col = next(
        (c for c in ("delta_aperf", "cycles", "timing", "time", "duration_ns") if c in header_cols),
        None,
    )
    if val_col is None:
        raise ValueError(
            f"No timing column (delta_aperf/cycles/timing/time/duration_ns) found in {samples_csv}; "
            f"found {sorted(header_cols)}"
        )
    lbl_col = "label" if "label" in header_cols else ("ty" if "ty" in header_cols else None)
    if lbl_col is None:
        raise ValueError(f"{samples_csv} must contain 'label' or 'ty'; found {sorted(header_cols)}")

    x_parts: list[np.ndarray] = []
    y_parts: list[np.ndarray] = []
    c0_seen = 0
    c1_seen = 0
    try:
        with pd.read_csv(
            samples_csv,
            compression="infer",
            usecols=[val_col, lbl_col],
            chunksize=250_000,
        ) as reader:
            for chunk in reader:
                try:
                    vals = pd.to_numeric(chunk[val_col], errors="raise").to_numpy(dtype=np.float64)
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Non-numeric timing value in {samples_csv.name}") from exc
                if not np.all(np.isfinite(vals)):
                    raise ValueError(f"Non-finite timing value in {samples_csv.name}")
                ys = _extract_label_array(chunk, samples_csv)

                if max_rows_per_class is not None:
                    take0 = max(0, max_rows_per_class - c0_seen)
                    take1 = max(0, max_rows_per_class - c1_seen)
                    idx0 = np.flatnonzero(ys == 0)[:take0]
                    idx1 = np.flatnonzero(ys == 1)[:take1]
                    keep = np.sort(np.concatenate([idx0, idx1]))
                    if keep.size > 0:
                        x_parts.append(vals[keep])
                        y_parts.append(ys[keep])
                        c0_seen += int(idx0.size)
                        c1_seen += int(idx1.size)
                    if c0_seen >= max_rows_per_class and c1_seen >= max_rows_per_class:
                        break
                else:
                    x_parts.append(vals)
                    y_parts.append(ys)
    except (pd.errors.EmptyDataError, pd.errors.ParserError, lzma.LZMAError, OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Failed to stream CSV {samples_csv}: {exc}") from exc

    x_vals = np.concatenate(x_parts).tolist() if x_parts else []
    y_vals = np.concatenate(y_parts).tolist() if y_parts else []
    diag: dict = {"join_mode": "single_csv", "matched_trials": len(x_vals)}
    if max_rows_per_class is not None:
        diag["max_rows_per_class"] = max_rows_per_class
    return x_vals, y_vals, diag


def _load_paired_csv(
    samples_csv: pathlib.Path,
    labels_csv: pathlib.Path,
    guard_frac: float,
    max_rows_per_class: Optional[int],
    window_agg: str = "median",
) -> tuple[list[float], list[int], dict]:
    s_cols = list(_read_csv_safe(samples_csv, nrows=0).columns)
    val_col = next(
        (c for c in ("delta_aperf", "cycles", "timing", "time", "duration_ns") if c in s_cols),
        None,
    )
    if val_col is None:
        raise ValueError(
            f"No timing column (delta_aperf/cycles/timing/time/duration_ns) found in {samples_csv}; "
            f"found {sorted(s_cols)}"
        )

    l_cols = list(_read_csv_safe(labels_csv, nrows=0).columns)
    l_dtype_map: dict[str, object] = {}
    for ts_col in ("t_start_ns", "t_end_ns"):
        if ts_col in l_cols:
            l_dtype_map[ts_col] = np.int64
    if "duration_ns" in l_cols:
        l_dtype_map["duration_ns"] = np.float64
    if "trial_id" in l_cols:
        l_dtype_map["trial_id"] = str
    l_df = _read_csv_safe(labels_csv, dtype=l_dtype_map or None)
    if l_df.empty:
        raise ValueError(f"Empty CSV header/rows in {labels_csv}")
    y_all = _extract_label_array(l_df, labels_csv)

    victim_audit: Optional[dict] = None
    if "duration_ns" in l_df.columns:
        durs = pd.to_numeric(l_df["duration_ns"], errors="coerce").to_numpy(dtype=np.float64)
        if not np.all(np.isfinite(durs)):
            raise ValueError(f"Non-finite duration_ns in {labels_csv.name}")
        victim_audit = compute_victim_equal_time_audit(durs[y_all == 0], durs[y_all == 1])

    s_dtype_map: dict[str, object] = {val_col: np.float64}
    if "t_ns" in s_cols:
        s_dtype_map["t_ns"] = np.int64
    if "trial_id" in s_cols:
        s_dtype_map["trial_id"] = str
    s_df = _read_csv_safe(samples_csv, dtype=s_dtype_map)
    s_vals = pd.to_numeric(s_df[val_col], errors="coerce").to_numpy(dtype=np.float64)
    if not np.all(np.isfinite(s_vals)):
        raise ValueError(f"Non-finite timing value in {samples_csv.name}")

    # Mode 1: explicit `trial_id` join via pandas groupby.
    if "trial_id" in s_df.columns and "trial_id" in l_df.columns:
        s_tids = s_df["trial_id"].astype(str)
        l_tids = l_df["trial_id"].astype(str)
        means = s_df.groupby(s_tids, sort=False)[val_col].mean()
        matched_series = l_tids.map(means)
        mask = ~matched_series.isna()
        x_arr = matched_series[mask].to_numpy(dtype=np.float64)
        y_arr = y_all[mask.to_numpy()]
        diag: dict = {
            "join_mode": "trial_id",
            "total_victim_trials": int(len(l_df)),
            "matched_trials": int(x_arr.size),
            "dropped_trials": int(len(l_df)) - int(x_arr.size),
        }
    # Mode 2: vectorised int64 timestamp-window bucketing via np.searchsorted (+ median or cumsum mean).
    elif "t_ns" in s_df.columns and "t_start_ns" in l_df.columns and "t_end_ns" in l_df.columns:
        obs_ts = s_df["t_ns"].to_numpy(dtype=np.int64)
        obs_vals = s_vals
        if obs_ts.size > 1 and np.any(obs_ts[1:] < obs_ts[:-1]):
            order = np.argsort(obs_ts, kind="mergesort")
            obs_ts = obs_ts[order]
            obs_vals = obs_vals[order]

        t_starts = l_df["t_start_ns"].to_numpy(dtype=np.int64)
        t_ends = l_df["t_end_ns"].to_numpy(dtype=np.int64)
        valid_win = t_ends >= t_starts
        spans = np.where(valid_win, t_ends - t_starts, 0)
        margins = (spans.astype(np.float64) * guard_frac).astype(np.int64)
        w_starts = t_starts + margins
        w_ends = t_ends - margins
        valid_win &= w_ends >= w_starts

        los = np.searchsorted(obs_ts, w_starts, side="left")
        his = np.searchsorted(obs_ts, w_ends, side="right")
        cnts = np.where(valid_win, his - los, 0)
        has_probes = cnts > 0
        if not np.any(has_probes):
            raise ValueError("Zero observer samples overlapped any victim [t_start_ns, t_end_ns] window.")
        if window_agg == "median":
            x_arr = np.array(
                [float(np.median(obs_vals[lo:hi])) for lo, hi in zip(los[has_probes], his[has_probes])],
                dtype=np.float64,
            )
        else:
            prefix = np.empty(obs_vals.size + 1, dtype=np.float64)
            prefix[0] = 0.0
            np.cumsum(obs_vals, out=prefix[1:])
            x_arr = (prefix[his[has_probes]] - prefix[los[has_probes]]) / cnts[has_probes]
        y_arr = y_all[has_probes]
        diag = {
            "join_mode": "timestamp_window",
            "window_agg": window_agg,
            "guard_frac": guard_frac,
            "total_victim_trials": int(len(l_df)),
            "matched_trials": int(x_arr.size),
            "dropped_trials": int(len(l_df)) - int(x_arr.size),
            "mean_probes_per_trial": round(float(np.mean(cnts[has_probes])), 3),
        }
    # Mode 3: exact 1-to-1 positional join.
    else:
        if len(s_df) != len(l_df):
            raise ValueError(
                f"Cannot align {samples_csv} ({len(s_df)} rows) with {labels_csv} ({len(l_df)} rows): "
                "provide matching 'trial_id' or observer 't_ns' + victim 't_start_ns,t_end_ns'."
            )
        x_arr = s_vals
        y_arr = y_all
        diag = {
            "join_mode": "positional_1to1",
            "total_victim_trials": int(len(l_df)),
            "matched_trials": int(x_arr.size),
            "dropped_trials": 0,
        }

    if max_rows_per_class is not None:
        idx0 = np.flatnonzero(y_arr == 0)[:max_rows_per_class]
        idx1 = np.flatnonzero(y_arr == 1)[:max_rows_per_class]
        keep = np.sort(np.concatenate([idx0, idx1]))
        x_arr = x_arr[keep]
        y_arr = y_arr[keep]
        diag["max_rows_per_class"] = max_rows_per_class
        diag["matched_trials"] = int(x_arr.size)

    if victim_audit is not None:
        diag["victim_equal_time_check"] = victim_audit
    return x_arr.tolist(), y_arr.tolist(), diag


def load_run_samples_with_diagnostics(
    samples_csv: pathlib.Path,
    labels_csv: Optional[pathlib.Path] = None,
    guard_frac: float = 0.0,
    max_rows_per_class: Optional[int] = None,
    window_agg: str = "median",
) -> tuple[list[float], list[int], dict]:
    """Stream timing samples (.csv/.csv.gz/.csv.xz) using chunked pandas & vectorised numpy."""
    if not (0.0 <= guard_frac < 0.45):
        raise ValueError(f"--guard-frac must satisfy 0.0 <= guard_frac < 0.45 (got {guard_frac})")
    if max_rows_per_class is not None and max_rows_per_class < 1:
        raise ValueError(f"--max-rows-per-class must be >= 1 (got {max_rows_per_class})")
    if window_agg not in {"median", "mean"}:
        raise ValueError(f"--window-agg must be 'median' or 'mean' (got {window_agg!r})")

    if labels_csv is None:
        return _load_single_csv(samples_csv, max_rows_per_class)
    return _load_paired_csv(samples_csv, labels_csv, guard_frac, max_rows_per_class, window_agg=window_agg)


def load_run_samples(
    samples_csv: pathlib.Path,
    labels_csv: Optional[pathlib.Path] = None,
    guard_frac: float = 0.0,
    window_agg: str = "median",
) -> tuple[list[float], list[int]]:
    """Backwards-compatible sample loader returning `(x_vals, y_vals)`."""
    x_vals, y_vals, _ = load_run_samples_with_diagnostics(
        samples_csv, labels_csv, guard_frac=guard_frac, window_agg=window_agg
    )
    return x_vals, y_vals


def analyze_binary_leakage(
    x_vals,
    y_vals,
    mode: str,
    permutations: int = 1000,
    num_thresholds: int = 40,
    seed: int = 42,
) -> dict:
    x_arr = np.asarray(x_vals, dtype=np.float64)
    y_arr = np.asarray(y_vals, dtype=np.int64)
    class0 = x_arr[y_arr == 0]
    class1 = x_arr[y_arr == 1]
    stack_info = scientific_stack_versions()

    if class0.size < 20 or class1.size < 20:
        return {
            "schema_version": 1,
            "mode": mode,
            "scientific_stack": stack_info,
            "verdict": "INCONCLUSIVE",
            "exit_code": EXIT_INCONCLUSIVE,
            "reason": f"Insufficient samples per class (class0={class0.size}, class1={class1.size}, min=20).",
        }

    welch = dudect_welch_sweep(class0, class1, num_thresholds=num_thresholds)
    if welch["max_abs_welch_t"] == 0.0 and float(np.var(x_arr)) == 0.0:
        return {
            "schema_version": 1,
            "mode": mode,
            "scientific_stack": stack_info,
            "verdict": "INCONCLUSIVE",
            "exit_code": EXIT_INCONCLUSIVE,
            "reason": "Zero timing variance across all samples.",
        }

    dist_diag = compute_distribution_diagnostics(class0, class1)
    if float(np.var(class0, ddof=1)) > 0.0 or float(np.var(class1, ddof=1)) > 0.0:
        raw_p = float(stats.ttest_ind(class1, class0, equal_var=False).pvalue)
        welch_p = raw_p if math.isfinite(raw_p) else 1.0
    else:
        welch_p = 1.0
    welch["welch_p_value"] = round(welch_p, 6)

    heldout = evaluate_heldout_classifier(x_arr, y_arr, train_fraction=0.5, seed=seed)
    metrics = heldout["metrics"]

    perm = permutation_baseline(
        heldout["x_test"],
        heldout["y_test"],
        heldout["y_pred_test"],
        observed_bal_acc=metrics["balanced_accuracy"],
        permutations=permutations,
        seed=seed,
    )

    leak = welch["leak_detected"]
    if mode == "unisolated":
        # Positive control: MUST detect |t| > 4.5; otherwise Risk R2 inconclusive!
        exit_code = EXIT_PASS if leak else EXIT_INCONCLUSIVE
        verdict = "POSITIVE_CONTROL_CONFIRMED" if leak else "INCONCLUSIVE_NO_SIGNAL_R2"
    else:
        # Isolated / negative control: |t| <= 4.5 passes, |t| > 4.5 indicates leakage!
        exit_code = EXIT_VIOLATION if leak else EXIT_PASS
        verdict = "LEAKAGE_DETECTED" if leak else "ISOLATION_VERIFIED"

    return {
        "schema_version": 1,
        "mode": mode,
        "scientific_stack": stack_info,
        "sample_counts": {"total": int(x_arr.size), "class0": int(class0.size), "class1": int(class1.size)},
        "welch_dudect": welch,
        "heldout_classification": {
            "train_n": heldout["train_n"],
            "test_n": heldout["test_n"],
            "threshold": heldout["threshold"],
            "polarity": heldout["polarity"],
            "tp": metrics["tp"],
            "tn": metrics["tn"],
            "fp": metrics["fp"],
            "fn": metrics["fn"],
            "balanced_accuracy": round(metrics["balanced_accuracy"], 6),
            "f1_score": round(metrics["f1_score"], 6),
            "ber": round(metrics["ber"], 6),
            "roc_auc": round(metrics["roc_auc"], 6),
        },
        "permutation_baseline": perm,
        "distribution_diagnostics": dist_diag,
        "verdict": verdict,
        "exit_code": exit_code,
    }


def render_welch_curve_plot(plot_path: pathlib.Path, result: dict) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    curve = result["welch_dudect"]["curve"]
    xs = [pt["percentile"] * 100.0 for pt in curve]
    ys = [abs(pt["welch_t"]) for pt in curve]

    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    ax.plot(xs, ys, marker="o", markersize=3, linewidth=1.8, color="#2563eb", label="|Welch's t|")
    ax.axhline(WELCH_THRESHOLD, color="#dc2626", linestyle="--", linewidth=1.3, label="Threshold |t| = 4.5")
    ax.set_ylim(0.0, max(max(ys, default=0.0) * 1.18, WELCH_THRESHOLD * 1.35))
    ax.set_xlabel(XLABEL_CROP_PERCENTILE)
    ax.set_ylabel("|Welch's t|")
    ax.set_title(
        f"dudect Welch's t Curve ({result['mode']}) — max |t| = {result['welch_dudect']['max_abs_welch_t']:.2f}"
    )
    ax.legend()
    ax.grid(alpha=0.25)
    fig.tight_layout()
    plot_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(plot_path, format="pdf")
    plt.close(fig)


def verify_secondary_manifest(secondary_dir: pathlib.Path) -> dict:
    manifest_path = secondary_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Missing manifest.json in {secondary_dir}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest.get("files", {})
    if not files:
        raise ValueError("manifest.json contains no file checksums.")
    for rel_name, expected_hash in files.items():
        target = secondary_dir / rel_name
        if not target.exists():
            raise FileNotFoundError(f"Manifest file missing: {target}")
        actual = sha256_file(target)
        if actual != expected_hash:
            raise ValueError(
                f"SHA-256 mismatch for {rel_name}: expected {expected_hash}, got {actual}"
            )
    return manifest


def run_meta_summary(
    secondary_dir: pathlib.Path,
    out_csv: pathlib.Path,
    plot_path: Optional[pathlib.Path] = None,
) -> int:
    verify_secondary_manifest(secondary_dir)
    channels_csv = secondary_dir / "squip_and_smt_channels.csv"
    overheads_csv = secondary_dir / "mitigation_overheads.csv"

    summary_rows: list[dict] = []
    chan_df = pd.read_csv(channels_csv, dtype=str, keep_default_na=False)
    for row in chan_df.to_dict(orient="records"):
        tp = float(row["throughput_kbit_s"]) if row["throughput_kbit_s"] else None
        err = float(row["error_rate_pct"]) if row["error_rate_pct"] else None
        summary_rows.append(
            {
                "category": "channel_leakage",
                "source_apa": row["source_apa"],
                "platform_or_mechanism": row["microarchitecture"],
                "metric_name": row["channel_type"],
                "primary_value": f"{tp:.4f}" if tp is not None else "",
                "unit": "kbit/s" if tp is not None else "",
                "secondary_value": f"{err:.2f}" if err is not None else "",
                "secondary_unit": "BER_pct" if err is not None else "",
                "notes": row["scope_note"],
            }
        )

    ovh_df = pd.read_csv(overheads_csv, dtype=str, keep_default_na=False)
    for row in ovh_df.to_dict(orient="records"):
        if row["overhead_mean_pct"]:
            val = row["overhead_mean_pct"]
            sec = ""
            sec_u = ""
        else:
            val = f"{row['overhead_min_pct']}..{row['overhead_max_pct']}"
            sec = row["evaluation_method"]
            sec_u = "evaluation"
        summary_rows.append(
            {
                "category": "mitigation_overhead",
                "source_apa": row["source_apa"],
                "platform_or_mechanism": row["mitigation_mechanism"],
                "metric_name": row["workload"],
                "primary_value": val,
                "unit": "pct_overhead",
                "secondary_value": sec,
                "secondary_unit": sec_u,
                "notes": row["notes"],
            }
        )

    acc_curve_csv = secondary_dir / "divide_and_surrender_accuracy_curve.csv"
    if acc_curve_csv.exists():
        acc_df = pd.read_csv(acc_curve_csv, dtype=str, keep_default_na=False)
        for row in acc_df.to_dict(orient="records"):
            summary_rows.append(
                {
                    "category": "multi_trace_scaling",
                    "source_apa": "Schröder et al. (2024)",
                    "platform_or_mechanism": "AMD Zen 2 (Ryzen 7 3700X DIV-SMT)",
                    "metric_name": f"DIV-SMT accuracy at n_traces={row['n_traces']}",
                    "primary_value": row["median_accuracy_pct"],
                    "unit": "median_accuracy_pct",
                    "secondary_value": row["p95_accuracy_pct"],
                    "secondary_unit": "p95_accuracy_pct",
                    "notes": f"runs={row['runs_count']}; mean={row['mean_accuracy_pct']}%; {row['source_note']}",
                }
            )

    bench_csv = secondary_dir / "scheduler_and_methodology_benchmarks.csv"
    if bench_csv.exists():
        bench_df = pd.read_csv(bench_csv, dtype=str, keep_default_na=False)
        for row in bench_df.to_dict(orient="records"):
            summary_rows.append(
                {
                    "category": row["category"],
                    "source_apa": row["source_apa"],
                    "platform_or_mechanism": row["architecture_or_scope"],
                    "metric_name": f"{row['target_or_structure']}: {row['metric_name']}",
                    "primary_value": row["metric_value"],
                    "unit": row["metric_unit"],
                    "secondary_value": row["secondary_value"],
                    "secondary_unit": row["secondary_unit"],
                    "notes": row["provenance_note"],
                }
            )

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        summary_rows,
        columns=[
            "category",
            "source_apa",
            "platform_or_mechanism",
            "metric_name",
            "primary_value",
            "unit",
            "secondary_value",
            "secondary_unit",
            "notes",
        ],
    ).to_csv(out_csv, index=False)

    if plot_path is not None:
        _render_fig1_channels(plot_path, summary_rows)

    return EXIT_PASS


_FIG1_METRIC_MAP = {
    "SQUIP ALU1 cross-process covert channel": "SQUIP ALU1 native",
    "SQUIP ALU1 cross-VM covert channel (true capacity)": "SQUIP ALU1 cross-VM (true cap.)",
    "SQUIP ALU1 cross-VM covert channel": "SQUIP ALU1 cross-VM",
    "JavaSQUIP remote scheduler contention": "JavaSQUIP JS",
    "Cross-core hardware IPI latency channel": "UINTR IPI latency",
    "Cross-core virtualised IPI latency cross-VM": "KVM vIPI latency",
    "SecSMT Partitioned Structures (uOp Cache/iTLB/PRF/LQ/SQ/ROB/LSD)": "Partitioned (uOp/iTLB/PRF/LQ/ROB)",
    "Cross-VM covert channel": "Generic cross-VM",
    "4K-aliasing cross-VM covert channel": "4K-aliasing",
    "LLC Prime+Probe cross-VM covert channel": "LLC Prime+Probe",
    "LLC cross-VM covert channel": "LLC cross-VM",
    "DRAM row-buffer cross-VM covert channel": "DRAMA row-buffer",
}

_FIG1_PLAT_MAP = {
    "AMD Zen 2 (Threadripper 3960X)": "Zen 2 3960X",
    "Intel Skylake (Core i7-6700K)": "Skylake i7-6700K",
    "AMD Zen 2 (Ryzen 7 3700X Native)": "Zen 2 3700X Native",
    "AMD Zen 3 (Ryzen 7 5800X Native)": "Zen 3 5800X Native",
    "AMD Zen 2 (Ryzen 7 3700X KVM)": "Zen 2 3700X KVM",
    "AMD Zen 3 (Ryzen 7 5800X KVM)": "Zen 3 5800X KVM",
    "AMD Zen 3 (Ryzen 7 5800X KVM True Capacity)": "Zen 3 5800X KVM",
    "AMD Zen 3 (EPYC 7443 KVM no SEV)": "Zen 3 EPYC no-SEV",
    "AMD Zen 3 (EPYC 7443 KVM with SEV)": "Zen 3 EPYC SEV",
    "AMD Zen 3 (Firefox 114)": "Zen 3 Firefox",
    "AMD Zen 4 (Firefox 114)": "Zen 4 Firefox",
    "Intel Sapphire Rapids (Native UINTR)": "Sapphire Rapids Native",
    "Intel Sapphire Rapids (KVM Virtualised IPI)": "Sapphire Rapids KVM",
    "Cross-VM Reference (Sullivan et al. in Table 2)": "Ref: Sullivan+",
    "Cross-VM Reference (Van Schaik et al. in Table 2)": "Ref: Van Schaik+",
    "Cross-VM Reference (Liu et al. in Table 2)": "Ref: Liu+",
    "Cross-VM Reference (Maurice et al. 2017 in Table 2)": "Ref: Maurice+17",
    "Cross-VM Reference (Pessl et al. DRAMA in Table 2)": "Ref: Pessl+ DRAMA",
}

_FIG1_SRC_MAP = {
    "Gast et al. (2023)": "Gast+23",
    "Gast, Juffinger, et al. (2025)": "Gast+25",
    "Taram et al. (2022)": "Taram+22",
    "Rauscher & Gruss (2024)": "Rauscher+24",
}


def _compact_fig1_label(row: dict) -> str:
    """Shorten secondary channel labels for legible plotting without sacrificing uniqueness."""
    metric = str(row["metric_name"])
    metric = _FIG1_METRIC_MAP.get(metric, metric.replace("SecSMT ", ""))
    plat = _FIG1_PLAT_MAP.get(str(row["platform_or_mechanism"]), str(row["platform_or_mechanism"]))
    src = _FIG1_SRC_MAP.get(str(row["source_apa"]), str(row["source_apa"]))
    return f"{metric} [{plat}] ({src})"


def _render_fig1_channels(plot_path: pathlib.Path, summary_rows: list[dict]) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.patches as mpatches
    import matplotlib.pyplot as plt

    chan = [
        r
        for r in summary_rows
        if r["category"] == "channel_leakage" and r["primary_value"] and float(r["primary_value"]) > 0
    ]
    if not chan:
        return

    chan.sort(key=lambda r: float(r["primary_value"]))
    labels = [_compact_fig1_label(r) for r in chan]
    if len(labels) != len(set(labels)):
        labels = [
            f"{r['metric_name']} [{r['platform_or_mechanism']}] ({r['source_apa']})"
            for r in chan
        ]
    vals = [float(r["primary_value"]) for r in chan]
    colours = []
    for r in chan:
        plat = r["platform_or_mechanism"]
        if "AMD" in plat:
            colours.append("#1d4ed8")
        elif "Intel" in plat:
            colours.append("#d97706")
        else:
            colours.append("#475569")

    y_pos = list(range(len(chan)))
    fig, ax = plt.subplots(figsize=(11.8, max(6.0, 0.27 * len(vals))))
    ax.barh(y_pos, vals, color=colours, height=0.72)
    for y_idx, val in zip(y_pos, vals):
        val_txt = f"{val:.2f}" if val < 10.0 else f"{val:,.0f}"
        ax.text(val * 1.12, y_idx, val_txt, va="center", ha="left", fontsize=7.2, color="#1f2937")
    ax.set_yticks(y_pos)
    ax.set_yticklabels(labels, fontsize=8)
    ax.set_xscale("log")
    ax.set_xlim(right=max(vals) * 4.2)
    ax.set_xlabel("Channel Throughput (kbit/s, log scale)")
    ax.set_title("Reference Literature Synthesis: SMT & Residual Channel Throughput", fontsize=10.5, pad=8)
    ax.legend(
        handles=[
            mpatches.Patch(color="#1d4ed8", label="AMD Zen 2/3/4"),
            mpatches.Patch(color="#d97706", label="Intel Skylake / Sapphire Rapids"),
            mpatches.Patch(color="#475569", label="Cross-Core Reference"),
        ],
        loc="lower right",
        fontsize=8,
        frameon=True,
    )
    ax.grid(axis="x", alpha=0.25)
    fig.tight_layout()
    plot_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(plot_path, format="pdf", bbox_inches="tight")
    plt.close(fig)


def run_calibrate_summary(
    calibrate_csv: pathlib.Path,
    out_json: Optional[pathlib.Path] = None,
    out_csv: Optional[pathlib.Path] = None,
    plot_path: Optional[pathlib.Path] = None,
) -> int:
    """Summarise `squip_probe --mode calibrate` (N=1..30) using pandas/numpy and detect Zen 3 ALU1 knee."""
    if not calibrate_csv.exists():
        print(f"ERROR: Calibration CSV not found: {calibrate_csv}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    try:
        df = _read_csv_safe(calibrate_csv)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    if "n_muls" not in df.columns or "delta_aperf" not in df.columns:
        print("ERROR: Calibration CSV requires 'n_muls' and 'delta_aperf' columns.", file=sys.stderr)
        return EXIT_INCONCLUSIVE
    if df.empty:
        print("ERROR: Calibration CSV contains no rows.", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    try:
        n_arr = pd.to_numeric(df["n_muls"], errors="raise").to_numpy(dtype=np.int64)
        d_arr = pd.to_numeric(df["delta_aperf"], errors="raise").to_numpy(dtype=np.float64)
    except (TypeError, ValueError) as exc:
        print(f"ERROR: Invalid calibration numeric value: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    if not np.all(np.isfinite(d_arr)):
        print("ERROR: Non-finite delta_aperf value in calibration CSV.", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    work_df = pd.DataFrame({"n_muls": n_arr, "delta_aperf": d_arr})
    points: list[dict] = []
    prev_n: Optional[int] = None
    prev_med: Optional[float] = None
    best_jump = -1e18
    knee_n: Optional[int] = None

    for n_key, grp in work_df.groupby("n_muls", sort=True):
        n_val = int(n_key)
        vals = grp["delta_aperf"].to_numpy(dtype=np.float64)
        med = float(np.median(vals))
        mean = float(np.mean(vals))
        q25, q75, p95 = (float(v) for v in np.percentile(vals, [25.0, 75.0, 95.0], method="linear"))
        adjacent = prev_n is not None and prev_med is not None and n_val == prev_n + 1
        jump = (med - prev_med) if adjacent else None
        if jump is not None and jump > best_jump:
            best_jump = jump
            knee_n = n_val
        points.append(
            {
                "n_muls": n_val,
                "count": int(vals.size),
                "median_aperf": round(med, 4),
                "mean_aperf": round(mean, 4),
                "p95_aperf": round(p95, 4),
                "q25_aperf": round(q25, 4),
                "q75_aperf": round(q75, 4),
                "iqr_aperf": round(q75 - q25, 4),
                "delta_from_prev_median": round(jump, 4) if jump is not None else "",
            }
        )
        prev_n = n_val
        prev_med = med

    expected_match = (knee_n is not None) and (21 <= knee_n <= 24)
    summary = {
        "schema_version": 1,
        "calibrate_csv": _serialize_path(calibrate_csv),
        "detected_knee_n_muls": knee_n,
        "knee_jump_cycles": round(best_jump, 4) if knee_n is not None else 0.0,
        "expected_zen3_knee_match": expected_match,
        "points": points,
    }

    if out_csv is not None:
        out_csv.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(points).to_csv(out_csv, index=False)

    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    else:
        print(json.dumps(summary, indent=2))

    if plot_path is not None:
        _render_calibration_plot(plot_path, points, knee_n)

    return EXIT_PASS


def _render_calibration_plot(
    plot_path: pathlib.Path,
    points: list[dict],
    knee_n: Optional[int],
    consensus_meta: Optional[dict] = None,
) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    xs = [pt["n_muls"] for pt in points]
    meds = [pt["median_aperf"] for pt in points]
    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    ax.plot(xs, meds, marker="o", markersize=4, linewidth=1.8, color="#1d4ed8", label="Median delta_aperf")
    if points and "min_median_aperf" in points[0] and "max_median_aperf" in points[0]:
        mins = [pt["min_median_aperf"] for pt in points]
        maxs = [pt["max_median_aperf"] for pt in points]
        n_rep = (consensus_meta or {}).get("repeats", 1)
        ax.fill_between(xs, mins, maxs, color="#93c5fd", alpha=0.35, label=f"Cross-run min–max (n={n_rep})")
    else:
        q25s = [pt["q25_aperf"] for pt in points]
        q75s = [pt["q75_aperf"] for pt in points]
        ax.fill_between(xs, q25s, q75s, color="#93c5fd", alpha=0.35, label="IQR (25th–75th)")
    if knee_n is not None:
        if consensus_meta and consensus_meta.get("repeats", 1) > 1:
            knee_lbl = f"Consensus knee N={knee_n} ({consensus_meta['agreement_label']})"
        else:
            knee_lbl = f"Detected knee N={knee_n}"
        ax.axvline(knee_n, color="#dc2626", linestyle="--", linewidth=1.3, label=knee_lbl)
    ax.set_xlabel("Dependent imulq Instructions (N)")
    ax.set_ylabel("Measured Cycles (delta_aperf)")
    if consensus_meta and consensus_meta.get("repeats", 1) > 1:
        ax.set_title(
            f"Zen 3 ALU1 Saturation Calibration Curve (n={consensus_meta['repeats']} runs)"
        )
    else:
        ax.set_title("Zen 3 ALU1 Scheduler Saturation Calibration Curve")
    ax.legend()
    ax.grid(alpha=0.25)
    fig.tight_layout()
    plot_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(plot_path, format="pdf")
    plt.close(fig)


def run_overhead_summary(
    perf_csv: pathlib.Path,
    out_csv: pathlib.Path,
    n_cpus: int = 32,
    plot_path: Optional[pathlib.Path] = None,
) -> int:
    try:
        df = _read_csv_safe(perf_csv)
    except ValueError:
        return EXIT_INCONCLUSIVE
    if df.empty or "policy" not in df.columns or "duration_ms" not in df.columns or "total_threads" not in df.columns:
        return EXIT_INCONCLUSIVE

    baseline_med: Optional[float] = None
    base_mask = df["policy"] == "baseline_cookie0"
    if base_mask.any():
        baseline_med = float(np.median(df.loc[base_mask, "duration_ms"].to_numpy(dtype=np.float64)))

    out_rows = []
    for policy, grp in df.groupby("policy", sort=False):
        durs = np.sort(grp["duration_ms"].to_numpy(dtype=np.float64))
        med = float(np.median(durs))
        p95 = float(np.percentile(durs, 95.0, method="linear"))
        max_threads = int(np.max(grp["total_threads"].to_numpy(dtype=np.int64)))
        rel_str = (
            f"{((med - baseline_med) / baseline_med * 100.0):.2f}"
            if baseline_med is not None and baseline_med > 0
            else ""
        )

        def _opt_med(col: str) -> Optional[float]:
            if col not in grp.columns:
                return None
            vals = pd.to_numeric(grp[col], errors="coerce").dropna().to_numpy(dtype=np.float64)
            return float(np.median(vals)) if vals.size > 0 else None

        tc_med = _opt_med("task_clock_ms")
        cs_med = _opt_med("context_switches")
        cm_med = _opt_med("cpu_migrations")
        cyc_med = _opt_med("cycles")
        ins_med = _opt_med("instructions")
        ipc = (ins_med / cyc_med) if (ins_med is not None and cyc_med and cyc_med > 0) else None
        util = (tc_med / med) if (tc_med is not None and med > 0) else None

        out_rows.append(
            {
                "policy": str(policy),
                "repeats": int(len(grp)),
                "total_threads": max_threads,
                "n_cpus": n_cpus,
                "light_load_regime": str(max_threads <= (n_cpus // 2)).lower(),
                "median_duration_ms": f"{med:.4f}",
                "p95_duration_ms": f"{p95:.4f}",
                "overhead_vs_baseline_pct": rel_str,
                "median_task_clock_ms": f"{tc_med:.4f}" if tc_med is not None else "",
                "median_context_switches": f"{cs_med:.1f}" if cs_med is not None else "",
                "median_cpu_migrations": f"{cm_med:.1f}" if cm_med is not None else "",
                "median_cycles": f"{cyc_med:.0f}" if cyc_med is not None else "",
                "median_instructions": f"{ins_med:.0f}" if ins_med is not None else "",
                "median_ipc": f"{ipc:.4f}" if ipc is not None else "",
                "cpu_utilization_ratio": f"{util:.4f}" if util is not None else "",
            }
        )

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(out_rows).to_csv(out_csv, index=False)

    if plot_path is not None:
        _render_fig4_overhead(plot_path, out_rows, n_cpus)

    return EXIT_PASS


def _render_fig4_overhead(plot_path: pathlib.Path, out_rows: list[dict], n_cpus: int) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    policies = [r["policy"] for r in out_rows]
    wrap_labels = [p.replace("_", "\n") for p in policies]
    meds = [float(r["median_duration_ms"]) for r in out_rows]
    p95s = [float(r["p95_duration_ms"]) for r in out_rows]
    xs = list(range(len(out_rows)))
    light_flag = any(r["light_load_regime"] == "true" for r in out_rows)
    has_eff = all(r.get("median_ipc") and r.get("cpu_utilization_ratio") for r in out_rows)
    max_dur = max(max(meds, default=1.0), max(p95s, default=1.0))

    if has_eff:
        fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12.2, 4.8))
    else:
        fig, ax1 = plt.subplots(figsize=(8.4, 4.6))
        ax2 = None

    bars = ax1.bar(xs, meds, color="#0f766e", width=0.56, label="Median Duration (ms)")
    ax1.scatter(xs, p95s, color="#dc2626", marker="D", s=45, zorder=5, label="95th Percentile (ms)")
    for idx, (bar, r) in enumerate(zip(bars, out_rows)):
        oh_str = r["overhead_vs_baseline_pct"]
        lbl = (
            "Baseline"
            if r["policy"] == "baseline_cookie0"
            else (f"+{oh_str}%" if oh_str and not oh_str.startswith("-") else (f"{oh_str}%" if oh_str else ""))
        )
        if lbl:
            ax1.text(
                bar.get_x() + bar.get_width() / 2.0,
                max(meds[idx], p95s[idx]) + max_dur * 0.03,
                lbl,
                ha="center",
                va="bottom",
                fontsize=8.5,
                fontweight="bold",
                color="#111827",
            )
    ax1.set_xticks(xs)
    ax1.set_xticklabels(wrap_labels, fontsize=8.5)
    ax1.set_ylabel("Execution Duration (ms)")
    ax1.set_ylim(0.0, max_dur * 1.28)
    ax1.set_title(
        "A. Wall-Clock Execution Duration (ms)"
        if has_eff
        else f"Scheduling Policy Performance Trade-off (n_cpus={n_cpus}, light_load={light_flag})",
        fontsize=10,
        fontweight="bold",
    )
    ax1.legend(fontsize=8, loc="upper right")
    ax1.grid(axis="y", alpha=0.25)

    if ax2 is not None:
        ipcs = [float(r["median_ipc"]) for r in out_rows]
        utils_pct = [float(r["cpu_utilization_ratio"]) * 100.0 for r in out_rows]
        w = 0.36
        xs_ipc = [x - w / 2.0 for x in xs]
        xs_util = [x + w / 2.0 for x in xs]
        bars_ipc = ax2.bar(xs_ipc, ipcs, width=w, color="#2563eb", label="Median IPC (ins/cyc)")
        ax2_r = ax2.twinx()
        bars_util = ax2_r.bar(xs_util, utils_pct, width=w, color="#d97706", label="Core Utilisation (%)")
        max_ipc = max(ipcs, default=1.0)
        for b, val in zip(bars_ipc, ipcs):
            ax2.text(b.get_x() + b.get_width() / 2.0, val + max_ipc * 0.03, f"{val:.2f}", ha="center", va="bottom", fontsize=8, color="#1d4ed8", fontweight="bold")
        for b, val in zip(bars_util, utils_pct):
            ax2_r.text(b.get_x() + b.get_width() / 2.0, val + 2.5, f"{val:.1f}%", ha="center", va="bottom", fontsize=8, color="#b45309", fontweight="bold")
        ax2.set_xticks(xs)
        ax2.set_xticklabels(wrap_labels, fontsize=8.5)
        ax2.set_ylabel("Instructions Per Cycle (IPC)", color="#1d4ed8")
        ax2_r.set_ylabel("CPU Core Utilisation (%)", color="#b45309")
        ax2.set_ylim(0.0, max_ipc * 1.28)
        ax2_r.set_ylim(0.0, 124.0)
        ax2.set_title("B. Hardware IPC vs. Core Utilisation (%)", fontsize=10, fontweight="bold")
        ax2.grid(axis="y", alpha=0.25)
        h1, l1 = ax2.get_legend_handles_labels()
        h2, l2 = ax2_r.get_legend_handles_labels()
        ax2.legend(h1 + h2, l1 + l2, fontsize=8, loc="upper center", frameon=True)
        fig.suptitle(
            f"Scheduling Policy Performance Trade-off (n_cpus={n_cpus}, light_load={light_flag})",
            fontsize=11.5,
            fontweight="bold",
        )
        fig.tight_layout(rect=(0, 0, 1, 0.92))
    else:
        fig.tight_layout()

    plot_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(plot_path, format="pdf", bbox_inches="tight")
    plt.close(fig)


def _parse_label_path(spec: str) -> tuple[str, pathlib.Path]:
    if "=" not in spec:
        raise ValueError(f"Expected LABEL=PATH specification, got {spec!r}")
    label, raw_path = spec.split("=", 1)
    label = label.strip()
    raw_path = raw_path.strip()
    if not label or not raw_path:
        raise ValueError(f"Empty label or path in specification {spec!r}")
    return label, _resolve_safe_path(raw_path)


def _fmt_cons_range(is_cons: bool, lo: object, hi: object, suffix: str = "") -> str:
    if is_cons and lo != "" and hi != "":
        return f" `[{lo}–{hi}{suffix}]`"
    return ""


def _format_summary_markdown_row(r: dict) -> str:
    repeats = int(r.get("repeats") or 1)
    is_cons = repeats > 1
    agree_str = f" {r['verdict_agreement']}" if is_cons and r.get("verdict_agreement") else ""
    verdict_col = f"`{r['mode']}` (`{r['verdict']}`{agree_str})"

    if r["overlap_pct"] != "":
        ov_range = _fmt_cons_range(is_cons, r.get("overlap_pct_min", ""), r.get("overlap_pct_max", ""), "%")
        cd_range = _fmt_cons_range(is_cons, r.get("case_d_min", ""), r.get("case_d_max", ""))
        ov_str = f"{r['overlap_pct']}%{ov_range} (`{r['case_d_transitions']}`{cd_range} Case D)"
    else:
        ov_str = "—"

    t_range = _fmt_cons_range(is_cons, r.get("max_abs_welch_t_min", ""), r.get("max_abs_welch_t_max", ""))
    t_str = f"`{r['max_abs_welch_t']}`{t_range}"

    ba_range = _fmt_cons_range(is_cons, r.get("balanced_accuracy_min", ""), r.get("balanced_accuracy_max", ""))
    ci_str = f"`{r['balanced_accuracy']}`{ba_range} / `[{r['perm_ci95_low']}, {r['perm_ci95_high']}]` ($p={r['perm_p_value']}$)"

    mi_range = _fmt_cons_range(is_cons, r.get("mi_corrected_bits_min", ""), r.get("mi_corrected_bits_max", ""))
    mi_str = f"`{r['mi_corrected_bits']}`{mi_range} (MM `{r['mi_miller_madow_bias_bits']}`)"

    return f"| **{r['label']}** | {verdict_col} | {ov_str} | {t_str} | {ci_str} | {mi_str} |"


def format_summary_markdown_table(summary_rows: list[dict]) -> str:
    """Format cross-run eval/overlap summaries into a Markdown summary table."""
    lines = [
        "| Experiment / Policy | Mode / Verdict | Overlap % (`Case D`) | `max |t|` (`dudect`) | Held-Out Bal. Acc / Null 95% CI | $I_{\\text{corr}}(X;Y)$ (bits) |",
        "| --- | --- | :---: | :---: | :---: | :---: |",
    ]
    lines.extend(_format_summary_markdown_row(r) for r in summary_rows)
    return "\n".join(lines) + "\n"


def _fmt_opt_float(val: object, digits: int = 4) -> str:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
        return f"{float(val):.{digits}f}"
    return ""


def _summarize_numeric_series(vals: list[float], digits: int = 6) -> dict:
    """Compute cross-run median, quartiles, IQR, min, max, mean, and sample SD."""
    if not vals:
        return {
            "n": 0,
            "median": 0.0,
            "q25": 0.0,
            "q75": 0.0,
            "iqr": 0.0,
            "min": 0.0,
            "max": 0.0,
            "mean": 0.0,
            "std": 0.0,
            "values": [],
        }
    arr = np.asarray(vals, dtype=np.float64)
    med = float(np.median(arr))
    q25, q75 = (float(v) for v in np.percentile(arr, [25.0, 75.0], method="linear"))
    std_v = float(np.std(arr, ddof=1)) if arr.size >= 2 else 0.0
    return {
        "n": int(arr.size),
        "median": round(med, digits),
        "q25": round(q25, digits),
        "q75": round(q75, digits),
        "iqr": round(q75 - q25, digits),
        "min": round(float(np.min(arr)), digits),
        "max": round(float(np.max(arr)), digits),
        "mean": round(float(np.mean(arr)), digits),
        "std": round(std_v, digits),
        "values": [round(float(v), digits) for v in vals],
    }


def _load_json_report_list(paths: list[pathlib.Path], label: str) -> list[dict]:
    reports: list[dict] = []
    for p in paths:
        if not p.is_file():
            raise FileNotFoundError(f"{label} not found: {p}")
        reports.append(json.loads(p.read_text(encoding="utf-8")))
    return reports


def _resolve_isolated_verdict(evals: list[dict]) -> tuple[str, int]:
    if any(int(ev.get("exit_code", 2)) == EXIT_VIOLATION for ev in evals):
        return "LEAKAGE_DETECTED", EXIT_VIOLATION
    if all(
        ev.get("verdict") == "ISOLATION_VERIFIED"
        and int(ev.get("exit_code", 2)) == EXIT_PASS
        for ev in evals
    ):
        return "ISOLATION_VERIFIED", EXIT_PASS
    return "INCONCLUSIVE", EXIT_INCONCLUSIVE


def _resolve_consensus_verdict(
    mode: str,
    evals: list[dict],
    exit_codes: list[int],
    missing_core: bool,
) -> tuple[str, int]:
    if missing_core or any(ec == EXIT_INCONCLUSIVE for ec in exit_codes):
        return "INCONCLUSIVE", EXIT_INCONCLUSIVE
    if mode == "unisolated":
        ok = all(
            ev.get("verdict") == "POSITIVE_CONTROL_CONFIRMED"
            and int(ev.get("exit_code", 2)) == EXIT_PASS
            for ev in evals
        )
        return ("POSITIVE_CONTROL_CONFIRMED", EXIT_PASS) if ok else ("INCONCLUSIVE_NO_SIGNAL_R2", EXIT_INCONCLUSIVE)
    return _resolve_isolated_verdict(evals)


def _build_incomplete_eval_consensus(
    mode: str,
    eval_paths: list[pathlib.Path],
    evals: list[dict],
    cons_verdict: str,
    cons_exit: int,
    verdict_counts: dict[str, int],
) -> tuple[dict, list[dict]]:
    k = len(evals)
    agree_count = verdict_counts.get(cons_verdict, 0)
    per_repeat_min = [
        {
            "repeat_id": p.parent.name,
            "eval_path": _serialize_path(p),
            "verdict": str(ev.get("verdict", "INCONCLUSIVE")),
            "exit_code": int(ev.get("exit_code", EXIT_INCONCLUSIVE)),
        }
        for p, ev in zip(eval_paths, evals)
    ]
    return {
        "schema_version": 2,
        "mode": mode,
        "scientific_stack": scientific_stack_versions(),
        "verdict": cons_verdict,
        "exit_code": cons_exit,
        "reason": "One or more repeat evaluations failed or lacked statistical metrics.",
        "consensus": {
            "repeats": k,
            "verdict_counts": verdict_counts,
            "unanimous": agree_count == k,
            "agreement_count": agree_count,
            "agreement_label": f"{agree_count}/{k}",
            "consensus_verdict": cons_verdict,
            "representative_repeat": eval_paths[0].parent.name,
            "representative_eval_path": _serialize_path(eval_paths[0]),
            "total_samples_across_repeats": sum(
                int(ev.get("sample_counts", {}).get("total", 0)) for ev in evals
            ),
            "metrics": {},
            "per_repeat": per_repeat_min,
        },
    }, per_repeat_min


def _extract_eval_raw_series(evals: list[dict]) -> tuple[dict[str, list[float]], dict]:
    raw_series: dict[str, list[float]] = {
        "max_abs_welch_t": [float(ev["welch_dudect"]["max_abs_welch_t"]) for ev in evals],
        "raw_welch_t": [float(ev["welch_dudect"]["raw_welch_t"]) for ev in evals],
        "welch_p_value": [float(ev["welch_dudect"].get("welch_p_value", 1.0)) for ev in evals],
        "balanced_accuracy": [float(ev["heldout_classification"]["balanced_accuracy"]) for ev in evals],
        "roc_auc": [float(ev["heldout_classification"]["roc_auc"]) for ev in evals],
        "f1_score": [float(ev["heldout_classification"]["f1_score"]) for ev in evals],
        "ber": [float(ev["heldout_classification"]["ber"]) for ev in evals],
        "perm_bal_acc_mean": [float(ev["permutation_baseline"]["perm_bal_acc_mean"]) for ev in evals],
        "perm_bal_acc_ci95_low": [float(ev["permutation_baseline"]["perm_bal_acc_ci95_low"]) for ev in evals],
        "perm_bal_acc_ci95_high": [float(ev["permutation_baseline"]["perm_bal_acc_ci95_high"]) for ev in evals],
        "perm_p_value": [float(ev["permutation_baseline"]["perm_p_value"]) for ev in evals],
        "mi_raw_bits": [float(ev["permutation_baseline"]["mi_raw_bits"]) for ev in evals],
        "mi_miller_madow_bias_bits": [float(ev["permutation_baseline"]["mi_miller_madow_bias_bits"]) for ev in evals],
        "mi_perm_mean_bits": [float(ev["permutation_baseline"]["mi_perm_mean_bits"]) for ev in evals],
        "mi_perm_ci95_high_bits": [float(ev["permutation_baseline"]["mi_perm_ci95_high_bits"]) for ev in evals],
        "mi_perm_p_value": [float(ev["permutation_baseline"]["mi_perm_p_value"]) for ev in evals],
        "mi_corrected_bits": [float(ev["permutation_baseline"]["mi_corrected_bits"]) for ev in evals],
        "ks_statistic": [float(ev["distribution_diagnostics"]["ks_statistic"]) for ev in evals],
        "ks_approx_p_value": [float(ev["distribution_diagnostics"].get("ks_approx_p_value", 1.0)) for ev in evals],
        "cohens_d": [float(ev["distribution_diagnostics"]["cohens_d"]) for ev in evals],
        "mannwhitney_u": [float(ev["distribution_diagnostics"].get("mannwhitney_u", 0.0)) for ev in evals],
        "mannwhitney_p_value": [float(ev["distribution_diagnostics"].get("mannwhitney_p_value", 1.0)) for ev in evals],
        "median_shift": [float(ev["distribution_diagnostics"]["median_shift"]) for ev in evals],
        "welch_df": [float(ev["distribution_diagnostics"].get("welch_df", 0.0)) for ev in evals],
    }

    vet_ts: list[float] = []
    vet_c0_ns: list[float] = []
    vet_c1_ns: list[float] = []
    vet_passed_flags: list[bool] = []
    for ev in evals:
        vet = ev.get("alignment_diagnostics", {}).get("victim_equal_time_check", {})
        if vet.get("checked"):
            vet_ts.append(float(vet["max_abs_welch_t"]))
            vet_c0_ns.append(float(vet["class0_median_ns"]))
            vet_c1_ns.append(float(vet["class1_median_ns"]))
            vet_passed_flags.append(bool(vet.get("equal_time_passed")))
    if vet_ts:
        raw_series["victim_equal_time_max_t"] = vet_ts

    vet_info = {
        "vet_ts": vet_ts,
        "vet_c0_ns": vet_c0_ns,
        "vet_c1_ns": vet_c1_ns,
        "vet_passed_flags": vet_passed_flags,
    }
    return raw_series, vet_info


def _build_consensus_welch_curve(evals: list[dict]) -> list[dict]:
    curve_by_pct: dict[float, list[dict]] = {}
    for ev in evals:
        for pt in ev["welch_dudect"].get("curve", []):
            pct_key = round(float(pt["percentile"]), 6)
            curve_by_pct.setdefault(pct_key, []).append(pt)

    consensus_curve: list[dict] = []
    for pct_key in sorted(curve_by_pct):
        pts = curve_by_pct[pct_key]
        ts = [float(p["welch_t"]) for p in pts]
        abs_ts = [abs(t) for t in ts]
        consensus_curve.append(
            {
                "percentile": pct_key,
                "cutoff_value": float(np.median([float(p["cutoff_value"]) for p in pts])),
                "n0": int(round(float(np.median([float(p["n0"]) for p in pts])))),
                "n1": int(round(float(np.median([float(p["n1"]) for p in pts])))),
                "welch_t": round(float(np.median(ts)), 6),
                "median_abs_welch_t": round(float(np.median(abs_ts)), 6),
                "min_abs_welch_t": round(float(min(abs_ts)), 6),
                "max_abs_welch_t": round(float(max(abs_ts)), 6),
            }
        )
    return consensus_curve


def _median_class_diagnostics(evals: list[dict], cls_key: str) -> dict:
    return {
        "n": int(round(float(np.median([float(ev["distribution_diagnostics"][cls_key]["n"]) for ev in evals])))),
        "mean": round(float(np.median([float(ev["distribution_diagnostics"][cls_key]["mean"]) for ev in evals])), 6),
        "std": round(float(np.median([float(ev["distribution_diagnostics"][cls_key]["std"]) for ev in evals])), 6),
        "median": round(float(np.median([float(ev["distribution_diagnostics"][cls_key]["median"]) for ev in evals])), 6),
        "q25": round(float(np.median([float(ev["distribution_diagnostics"][cls_key]["q25"]) for ev in evals])), 6),
        "q75": round(float(np.median([float(ev["distribution_diagnostics"][cls_key]["q75"]) for ev in evals])), 6),
        "iqr": round(float(np.median([float(ev["distribution_diagnostics"][cls_key]["iqr"]) for ev in evals])), 6),
        "p95": round(float(np.median([float(ev["distribution_diagnostics"][cls_key]["p95"]) for ev in evals])), 6),
    }


def _build_consensus_alignment(
    rep_eval: dict,
    evals: list[dict],
    metrics: dict,
    vet_info: dict,
) -> dict:
    rep_align = dict(rep_eval.get("alignment_diagnostics", {}))
    if not rep_align:
        return {}
    align_out: dict = {k: rep_align[k] for k in ("join_mode", "window_agg", "guard_frac") if k in rep_align}
    for key in ("total_victim_trials", "matched_trials", "dropped_trials"):
        vals = [float(ev.get("alignment_diagnostics", {}).get(key, 0)) for ev in evals if key in ev.get("alignment_diagnostics", {})]
        if vals:
            align_out[key] = int(round(float(np.median(vals))))
    probe_vals = [
        float(ev["alignment_diagnostics"]["mean_probes_per_trial"])
        for ev in evals
        if "mean_probes_per_trial" in ev.get("alignment_diagnostics", {})
    ]
    if probe_vals:
        align_out["mean_probes_per_trial"] = round(float(np.median(probe_vals)), 3)
    if vet_info["vet_ts"]:
        cons_c0_ns = round(float(np.median(vet_info["vet_c0_ns"])), 2)
        cons_c1_ns = round(float(np.median(vet_info["vet_c1_ns"])), 2)
        cons_med_rel_pct = round(
            abs(cons_c1_ns - cons_c0_ns) / max(abs(cons_c0_ns), abs(cons_c1_ns), 1.0) * 100.0,
            6,
        )
        align_out["victim_equal_time_check"] = {
            "checked": True,
            "class0_median_ns": cons_c0_ns,
            "class1_median_ns": cons_c1_ns,
            "max_abs_welch_t": metrics["victim_equal_time_max_t"]["median"],
            "median_rel_diff_pct": cons_med_rel_pct,
            "rel_tol_pct": VICTIM_EQUAL_TIME_REL_TOL_PCT,
            "equal_time_passed": all(vet_info["vet_passed_flags"]),
        }
    return align_out


def _build_eval_per_repeat_rows(
    eval_paths: list[pathlib.Path],
    evals: list[dict],
    overlaps: list[Optional[dict]],
) -> list[dict]:
    per_repeat: list[dict] = []
    for p, ev, ov in zip(eval_paths, evals, overlaps):
        vet_r = ev.get("alignment_diagnostics", {}).get("victim_equal_time_check", {})
        row: dict = {
            "repeat_id": p.parent.name,
            "eval_path": _serialize_path(p),
            "mode": str(ev["mode"]),
            "verdict": str(ev["verdict"]),
            "exit_code": int(ev["exit_code"]),
            "total_samples": int(ev["sample_counts"]["total"]),
            "max_abs_welch_t": float(ev["welch_dudect"]["max_abs_welch_t"]),
            "raw_welch_t": float(ev["welch_dudect"]["raw_welch_t"]),
            "balanced_accuracy": float(ev["heldout_classification"]["balanced_accuracy"]),
            "roc_auc": float(ev["heldout_classification"]["roc_auc"]),
            "perm_ci95_low": float(ev["permutation_baseline"]["perm_bal_acc_ci95_low"]),
            "perm_ci95_high": float(ev["permutation_baseline"]["perm_bal_acc_ci95_high"]),
            "perm_p_value": float(ev["permutation_baseline"]["perm_p_value"]),
            "mi_corrected_bits": float(ev["permutation_baseline"]["mi_corrected_bits"]),
            "ks_statistic": float(ev["distribution_diagnostics"]["ks_statistic"]),
            "cohens_d": float(ev["distribution_diagnostics"]["cohens_d"]),
            "victim_equal_time_max_t": vet_r.get("max_abs_welch_t", ""),
            "victim_equal_time_passed": vet_r.get("equal_time_passed", ""),
        }
        if ov is not None:
            row["overlap_verdict"] = ov.get("verdict", "")
            row["concurrent_overlap_pct"] = ov.get("overlap", {}).get("concurrent_overlap_pct", "")
            row["forced_idle_pct"] = ov.get("forced_idle", {}).get("forced_idle_pct", "")
            row["case_d_transitions"] = ov.get("case_d", {}).get("total_transitions", "")
            row["runnable_preemptions_to_idle"] = ov.get("case_d", {}).get("runnable_preemptions_to_idle", "")
            row["median_slice_ms"] = ov.get("cadence", {}).get("median_slice_ms", "")
        per_repeat.append(row)
    return per_repeat


def aggregate_eval_reports(
    eval_paths: list[pathlib.Path],
    overlap_paths: Optional[list[pathlib.Path]] = None,
) -> tuple[dict, list[dict]]:
    """Aggregate K repeat eval.json (+ optional overlap_report.json) into a consensus report."""
    if not eval_paths:
        raise ValueError("At least one eval.json path is required.")
    if overlap_paths and len(overlap_paths) != len(eval_paths):
        raise ValueError(
            f"Number of --overlap files ({len(overlap_paths)}) must match --eval files ({len(eval_paths)})."
        )

    evals = _load_json_report_list(eval_paths, "Eval JSON")
    overlaps: list[Optional[dict]] = (
        list(_load_json_report_list(overlap_paths, "Overlap JSON"))
        if overlap_paths
        else [None] * len(evals)
    )

    modes = {str(ev.get("mode", "")) for ev in evals}
    if len(modes) != 1:
        raise ValueError(f"All repeated evals must share the same mode; got {sorted(modes)}")
    mode = next(iter(modes))

    k = len(evals)
    verdict_counts: dict[str, int] = {}
    exit_codes: list[int] = []
    for ev in evals:
        v = str(ev.get("verdict", "INCONCLUSIVE"))
        verdict_counts[v] = verdict_counts.get(v, 0) + 1
        exit_codes.append(int(ev.get("exit_code", EXIT_INCONCLUSIVE)))

    core_keys = ("welch_dudect", "heldout_classification", "permutation_baseline", "distribution_diagnostics")
    missing_core = any(any(key not in ev for key in core_keys) for ev in evals)
    cons_verdict, cons_exit = _resolve_consensus_verdict(mode, evals, exit_codes, missing_core)

    if missing_core:
        return _build_incomplete_eval_consensus(
            mode, eval_paths, evals, cons_verdict, cons_exit, verdict_counts
        )

    agree_count = verdict_counts.get(cons_verdict, 0)
    agreement_label = f"{agree_count}/{k}"
    unanimous = agree_count == k

    raw_series, vet_info = _extract_eval_raw_series(evals)
    metrics = {name: _summarize_numeric_series(vals) for name, vals in raw_series.items()}
    consensus_curve = _build_consensus_welch_curve(evals)

    t_vals = raw_series["max_abs_welch_t"]
    med_t = metrics["max_abs_welch_t"]["median"]
    rep_idx = min(range(k), key=lambda idx: abs(t_vals[idx] - med_t))
    rep_path = eval_paths[rep_idx]
    rep_eval = evals[rep_idx]

    align_out = _build_consensus_alignment(rep_eval, evals, metrics, vet_info)
    per_repeat = _build_eval_per_repeat_rows(eval_paths, evals, overlaps)

    signed_med = float(np.median([float(ev["welch_dudect"]["signed_max_welch_t"]) for ev in evals]))
    best_pct_med = float(np.median([float(ev["welch_dudect"]["best_crop_percentile"]) for ev in evals]))

    consensus_eval: dict = {
        "schema_version": 2,
        "mode": mode,
        "scientific_stack": scientific_stack_versions(),
        "sample_counts": {
            "total": int(round(float(np.median([float(ev["sample_counts"]["total"]) for ev in evals])))),
            "class0": int(round(float(np.median([float(ev["sample_counts"]["class0"]) for ev in evals])))),
            "class1": int(round(float(np.median([float(ev["sample_counts"]["class1"]) for ev in evals])))),
        },
        "welch_dudect": {
            "raw_welch_t": metrics["raw_welch_t"]["median"],
            "max_abs_welch_t": metrics["max_abs_welch_t"]["median"],
            "signed_max_welch_t": round(signed_med, 6),
            "best_crop_percentile": round(best_pct_med, 6),
            "leak_detected": any(bool(ev["welch_dudect"]["leak_detected"]) for ev in evals)
            if mode != "unisolated"
            else all(bool(ev["welch_dudect"]["leak_detected"]) for ev in evals),
            "strong_leak": metrics["max_abs_welch_t"]["median"] > STRONG_LEAK_THRESHOLD,
            "curve": consensus_curve,
            "welch_p_value": metrics["welch_p_value"]["median"],
        },
        "heldout_classification": {
            "train_n": int(round(float(np.median([float(ev["heldout_classification"]["train_n"]) for ev in evals])))),
            "test_n": int(round(float(np.median([float(ev["heldout_classification"]["test_n"]) for ev in evals])))),
            "threshold": round(float(np.median([float(ev["heldout_classification"]["threshold"]) for ev in evals])), 6),
            "polarity": rep_eval["heldout_classification"]["polarity"],
            "tp": int(round(float(np.median([float(ev["heldout_classification"]["tp"]) for ev in evals])))),
            "tn": int(round(float(np.median([float(ev["heldout_classification"]["tn"]) for ev in evals])))),
            "fp": int(round(float(np.median([float(ev["heldout_classification"]["fp"]) for ev in evals])))),
            "fn": int(round(float(np.median([float(ev["heldout_classification"]["fn"]) for ev in evals])))),
            "balanced_accuracy": metrics["balanced_accuracy"]["median"],
            "f1_score": metrics["f1_score"]["median"],
            "ber": metrics["ber"]["median"],
            "roc_auc": metrics["roc_auc"]["median"],
        },
        "permutation_baseline": {
            "permutations": int(rep_eval["permutation_baseline"]["permutations"]),
            "perm_bal_acc_mean": metrics["perm_bal_acc_mean"]["median"],
            "perm_bal_acc_ci95_low": metrics["perm_bal_acc_ci95_low"]["median"],
            "perm_bal_acc_ci95_high": metrics["perm_bal_acc_ci95_high"]["median"],
            "perm_p_value": metrics["perm_p_value"]["median"],
            "mi_effective_bins": int(round(float(np.median([float(ev["permutation_baseline"]["mi_effective_bins"]) for ev in evals])))),
            "mi_raw_bits": metrics["mi_raw_bits"]["median"],
            "mi_miller_madow_bias_bits": metrics["mi_miller_madow_bias_bits"]["median"],
            "mi_perm_mean_bits": metrics["mi_perm_mean_bits"]["median"],
            "mi_perm_ci95_high_bits": metrics["mi_perm_ci95_high_bits"]["median"],
            "mi_perm_p_value": metrics["mi_perm_p_value"]["median"],
            "mi_corrected_bits": metrics["mi_corrected_bits"]["median"],
        },
        "distribution_diagnostics": {
            "class0": _median_class_diagnostics(evals, "class0"),
            "class1": _median_class_diagnostics(evals, "class1"),
            "median_shift": metrics["median_shift"]["median"],
            "cohens_d": metrics["cohens_d"]["median"],
            "welch_df": round(metrics["welch_df"]["median"], 3),
            "ks_statistic": metrics["ks_statistic"]["median"],
            "ks_approx_p_value": metrics["ks_approx_p_value"]["median"],
            "mannwhitney_u": round(metrics["mannwhitney_u"]["median"], 3),
            "mannwhitney_p_value": metrics["mannwhitney_p_value"]["median"],
        },
        "verdict": cons_verdict,
        "exit_code": cons_exit,
        "consensus": {
            "repeats": k,
            "verdict_counts": verdict_counts,
            "unanimous": unanimous,
            "agreement_count": agree_count,
            "agreement_label": agreement_label,
            "consensus_verdict": cons_verdict,
            "representative_repeat": rep_path.parent.name,
            "representative_eval_path": _serialize_path(rep_path),
            "total_samples_across_repeats": sum(int(ev["sample_counts"]["total"]) for ev in evals),
            "metrics": metrics,
            "per_repeat": per_repeat,
        },
    }
    if align_out:
        consensus_eval["alignment_diagnostics"] = align_out
    return consensus_eval, per_repeat


def render_consensus_welch_plot(plot_path: pathlib.Path, consensus_eval: dict) -> None:
    """Render consensus dudect Welch's |t| curve with cross-run [min, max] envelope."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    curve = consensus_eval["welch_dudect"]["curve"]
    xs = [pt["percentile"] * 100.0 for pt in curve]
    ys = [pt.get("median_abs_welch_t", abs(pt["welch_t"])) for pt in curve]
    mins = [pt.get("min_abs_welch_t", abs(pt["welch_t"])) for pt in curve]
    maxs = [pt.get("max_abs_welch_t", abs(pt["welch_t"])) for pt in curve]

    cons = consensus_eval.get("consensus", {})
    n_rep = cons.get("repeats", 1)
    agree = cons.get("agreement_label", "1/1")
    t_stats = cons.get("metrics", {}).get("max_abs_welch_t", {})
    t_med = t_stats.get("median", consensus_eval["welch_dudect"]["max_abs_welch_t"])
    t_min = t_stats.get("min", t_med)
    t_max = t_stats.get("max", t_med)

    fig, ax = plt.subplots(figsize=(7.5, 4.2))
    ax.plot(xs, ys, marker="o", markersize=3, linewidth=1.8, color="#2563eb", label=f"Median |Welch's t| (n={n_rep})")
    if any(hi > lo for lo, hi in zip(mins, maxs)):
        ax.fill_between(xs, mins, maxs, color="#93c5fd", alpha=0.28, label="Cross-run min–max")
    ax.axhline(WELCH_THRESHOLD, color="#dc2626", linestyle="--", linewidth=1.3, label="Threshold |t| = 4.5")
    peak_y = max(maxs, default=0.0)
    if peak_y > 50.0 and hasattr(ax, "set_yscale"):
        ax.set_yscale("symlog", linthresh=5.0)
        ax.set_ylim(0.0, max(peak_y * 2.5, 10.0))
    else:
        ax.set_ylim(0.0, max(peak_y * 1.18, WELCH_THRESHOLD * 1.35))
    ax.set_xlabel(XLABEL_CROP_PERCENTILE)
    ax.set_ylabel("|Welch's t|")
    ax.set_title(
        f"dudect Welch's |t| Consensus ({consensus_eval['mode']}, {agree}) — med {t_med:.2f} [{t_min:.2f}–{t_max:.2f}]"
    )
    ax.legend()
    ax.grid(alpha=0.25)
    fig.tight_layout()
    plot_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(plot_path, format="pdf")
    plt.close(fig)


def run_aggregate_evals(
    eval_paths: list[pathlib.Path],
    overlap_paths: Optional[list[pathlib.Path]] = None,
    out_json: Optional[pathlib.Path] = None,
    out_repeats_csv: Optional[pathlib.Path] = None,
    plot_path: Optional[pathlib.Path] = None,
) -> int:
    consensus_eval, per_repeat = aggregate_eval_reports(eval_paths, overlap_paths=overlap_paths)
    if out_repeats_csv is not None and per_repeat:
        out_repeats_csv.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(per_repeat).to_csv(out_repeats_csv, index=False)

    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(consensus_eval, indent=2) + "\n", encoding="utf-8")
    else:
        print(json.dumps(consensus_eval, indent=2))

    if plot_path is not None and consensus_eval["exit_code"] != EXIT_INCONCLUSIVE:
        render_consensus_welch_plot(plot_path, consensus_eval)

    return int(consensus_eval["exit_code"])


def _build_calibration_consensus_points(
    by_n: dict[int, list[dict]],
) -> tuple[list[dict], Optional[int], float]:
    points: list[dict] = []
    prev_n: Optional[int] = None
    prev_med: Optional[float] = None
    best_jump = -1e18
    knee_n: Optional[int] = None

    for n_val in sorted(by_n):
        pts = by_n[n_val]
        meds = [float(p["median_aperf"]) for p in pts]
        med = float(np.median(meds))
        q25_med, q75_med = (float(v) for v in np.percentile(meds, [25.0, 75.0], method="linear"))
        std_med = float(np.std(meds, ddof=1)) if len(meds) >= 2 else 0.0
        adjacent = prev_n is not None and prev_med is not None and n_val == prev_n + 1
        jump = (med - prev_med) if adjacent else None
        if jump is not None and jump > best_jump:
            best_jump = jump
            knee_n = n_val
        points.append(
            {
                "n_muls": n_val,
                "count": int(sum(int(p.get("count", 0)) for p in pts)),
                "median_aperf": round(med, 4),
                "min_median_aperf": round(float(min(meds)), 4),
                "max_median_aperf": round(float(max(meds)), 4),
                "iqr_median_aperf": round(q75_med - q25_med, 4),
                "mean_median_aperf": round(float(np.mean(meds)), 4),
                "std_median_aperf": round(std_med, 4),
                "mean_aperf": round(float(np.median([float(p["mean_aperf"]) for p in pts])), 4),
                "p95_aperf": round(float(np.median([float(p["p95_aperf"]) for p in pts])), 4),
                "q25_aperf": round(float(np.median([float(p["q25_aperf"]) for p in pts])), 4),
                "q75_aperf": round(float(np.median([float(p["q75_aperf"]) for p in pts])), 4),
                "iqr_aperf": round(float(np.median([float(p["iqr_aperf"]) for p in pts])), 4),
                "delta_from_prev_median": round(jump, 4) if jump is not None else "",
            }
        )
        prev_n = n_val
        prev_med = med
    return points, knee_n, best_jump


def _collect_calibration_repeat_summary(
    cal_paths: list[pathlib.Path],
    cals: list[dict],
) -> tuple[dict[str, int], list[float], list[dict], bool]:
    knee_counts: dict[str, int] = {}
    jumps: list[float] = []
    per_repeat: list[dict] = []
    all_zen3_match = True
    for p, cal in zip(cal_paths, cals):
        kn = cal.get("detected_knee_n_muls")
        kn_key = str(kn)
        knee_counts[kn_key] = knee_counts.get(kn_key, 0) + 1
        jmp = float(cal.get("knee_jump_cycles", 0.0))
        jumps.append(jmp)
        z_ok = bool(cal.get("expected_zen3_knee_match", False))
        all_zen3_match &= z_ok
        per_repeat.append(
            {
                "repeat_id": p.parent.name,
                "cal_json": _serialize_path(p),
                "detected_knee_n_muls": kn,
                "knee_jump_cycles": round(jmp, 4),
                "expected_zen3_knee_match": z_ok,
            }
        )
    return knee_counts, jumps, per_repeat, all_zen3_match


def aggregate_calibration_reports(cal_paths: list[pathlib.Path]) -> dict:
    """Aggregate K repeat calibration_summary.json outputs into a consensus ALU1 knee report."""
    if not cal_paths:
        raise ValueError("At least one calibration_summary.json path is required.")

    cals = _load_json_report_list(cal_paths, "Calibration summary JSON")

    k = len(cals)
    by_n: dict[int, list[dict]] = {}
    for cal in cals:
        for pt in cal.get("points", []):
            by_n.setdefault(int(pt["n_muls"]), []).append(pt)

    if not by_n:
        raise ValueError("Calibration reports contain no N points.")

    points, knee_n, best_jump = _build_calibration_consensus_points(by_n)
    knee_counts, jumps, per_repeat, all_zen3_match = _collect_calibration_repeat_summary(cal_paths, cals)

    agree_count = knee_counts.get(str(knee_n), 0)
    agreement_label = f"{agree_count}/{k}"
    expected_match = (knee_n is not None) and (21 <= knee_n <= 24) and all_zen3_match

    cal_csv_items = [
        _serialize_path(str(cal.get("calibrate_csv", "")))
        for cal in cals
        if str(cal.get("calibrate_csv", "")).strip()
    ]
    return {
        "schema_version": 2,
        "calibrate_csv": ", ".join(cal_csv_items),
        "detected_knee_n_muls": knee_n,
        "knee_jump_cycles": round(best_jump, 4) if knee_n is not None else 0.0,
        "expected_zen3_knee_match": expected_match,
        "points": points,
        "consensus": {
            "repeats": k,
            "knee_counts": knee_counts,
            "agreement_count": agree_count,
            "agreement_label": agreement_label,
            "unanimous": agree_count == k,
            "all_zen3_match": all_zen3_match,
            "knee_jump_cycles_stats": _summarize_numeric_series(jumps, digits=4),
            "per_repeat": per_repeat,
        },
    }


def run_aggregate_calibrations(
    cal_paths: list[pathlib.Path],
    out_json: Optional[pathlib.Path] = None,
    out_csv: Optional[pathlib.Path] = None,
    plot_path: Optional[pathlib.Path] = None,
) -> int:
    summary = aggregate_calibration_reports(cal_paths)
    if out_csv is not None:
        out_csv.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(summary["points"]).to_csv(out_csv, index=False)

    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    else:
        print(json.dumps(summary, indent=2))

    if plot_path is not None:
        _render_calibration_plot(
            plot_path,
            summary["points"],
            summary["detected_knee_n_muls"],
            consensus_meta=summary["consensus"],
        )
    return EXIT_PASS


def _plot_single_compare_run(
    ax,
    idx: int,
    label: str,
    eval_data: dict,
    palette: tuple[str, ...],
    markers: tuple[str, ...],
) -> float:
    curve = eval_data.get("welch_dudect", {}).get("curve", [])
    if not curve:
        return 0.0
    xs = [pt["percentile"] * 100.0 for pt in curve]
    ys = [pt.get("median_abs_welch_t", abs(pt["welch_t"])) for pt in curve]
    peak_y = max(ys)
    max_t = eval_data["welch_dudect"]["max_abs_welch_t"]
    cons = eval_data.get("consensus")
    col = palette[idx % len(palette)]
    if isinstance(cons, dict) and cons.get("repeats", 1) > 1:
        lbl = f"{label} (med |t|={max_t:.2f}, n={cons['repeats']})"
    else:
        lbl = f"{label} (max |t|={max_t:.2f})"
    ax.plot(
        xs,
        ys,
        marker=markers[idx % len(markers)],
        markersize=3,
        linewidth=1.8,
        color=col,
        label=lbl,
    )
    if all("min_abs_welch_t" in pt and "max_abs_welch_t" in pt for pt in curve):
        mins = [float(pt["min_abs_welch_t"]) for pt in curve]
        maxs = [float(pt["max_abs_welch_t"]) for pt in curve]
        peak_y = max(peak_y, max(maxs, default=0.0))
        if any(hi > lo for lo, hi in zip(mins, maxs)):
            ax.fill_between(xs, mins, maxs, color=col, alpha=0.14)
    return peak_y


def _apply_welch_y_scale(ax, peak_y: float) -> None:
    if peak_y > 50.0 and hasattr(ax, "set_yscale"):
        ax.set_yscale("symlog", linthresh=5.0)
        if hasattr(ax, "set_ylim"):
            ax.set_ylim(0.0, max(peak_y * 2.5, 10.0))
    elif hasattr(ax, "set_ylim"):
        ax.set_ylim(0.0, max(peak_y * 1.25, 6.0))


def render_compare_runs_plot(plot_path: pathlib.Path, runs: list[tuple[str, dict]]) -> None:
    """Render overlaid multi-run dudect Welch's |t| curves."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    palette = ("#dc2626", "#2563eb", "#0f766e", "#7c3aed", "#d97706", "#059669", "#0891b2", "#475569")
    markers = ("o", "s", "^", "D", "v", "P", "X", "*")

    fig, ax = plt.subplots(figsize=(9.2, 5.4))
    peak_y = 0.0
    for idx, (label, eval_data) in enumerate(runs):
        peak_y = max(peak_y, _plot_single_compare_run(ax, idx, label, eval_data, palette, markers))
    ax.axhline(WELCH_THRESHOLD, color="#111827", linestyle="--", linewidth=1.3, label="dudect Threshold |t| = 4.5")
    _apply_welch_y_scale(ax, peak_y)
    ax.set_xlabel(XLABEL_CROP_PERCENTILE)
    ax.set_ylabel("|Welch's t|")
    ax.set_title("dudect Welch's |t| Comparison Across Experimental Regimes")
    ax.legend(fontsize=7.8, ncol=2, loc="upper center", bbox_to_anchor=(0.5, -0.15), frameon=True)
    ax.grid(alpha=0.25)
    fig.tight_layout()
    plot_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(plot_path, format="pdf", bbox_inches="tight")
    plt.close(fig)


def run_compare_runs(
    run_specs: list[str],
    overlap_specs: list[str],
    out_csv: Optional[pathlib.Path] = None,
    out_md: Optional[pathlib.Path] = None,
    plot_path: Optional[pathlib.Path] = None,
    out_full_csv: Optional[pathlib.Path] = None,
) -> int:
    """Synthesise multiple eval.json + overlap_report.json outputs into summary tables and overlaid plots."""
    overlaps: dict[str, dict] = {}
    for spec in overlap_specs:
        label, path = _parse_label_path(spec)
        if not path.exists():
            print(f"ERROR: Overlap JSON not found for {label!r}: {path}", file=sys.stderr)
            return EXIT_INCONCLUSIVE
        overlaps[label] = json.loads(path.read_text(encoding="utf-8"))

    loaded_runs: list[tuple[str, dict]] = []
    summary_rows: list[dict] = []
    full_rows: list[dict] = []
    for spec in run_specs:
        label, path = _parse_label_path(spec)
        if not path.exists():
            print(f"ERROR: Eval JSON not found for {label!r}: {path}", file=sys.stderr)
            return EXIT_INCONCLUSIVE
        ev = json.loads(path.read_text(encoding="utf-8"))
        loaded_runs.append((label, ev))

        ov = overlaps.get(label)
        ov_pct = ov.get("overlap", {}).get("concurrent_overlap_pct", "") if ov else ""
        case_d_blk = ov.get("case_d", {}) if ov else {}
        case_d = case_d_blk.get("total_transitions", "") if ov else ""
        wd = ev["welch_dudect"]
        hc = ev["heldout_classification"]
        pb = ev["permutation_baseline"]
        base_row = {
            "label": label,
            "mode": ev["mode"],
            "verdict": ev["verdict"],
            "total_samples": ev["sample_counts"]["total"],
            "overlap_pct": f"{ov_pct:.4f}" if isinstance(ov_pct, (int, float)) else ov_pct,
            "case_d_transitions": case_d,
            "max_abs_welch_t": f"{wd['max_abs_welch_t']:.4f}",
            "balanced_accuracy": f"{hc['balanced_accuracy']:.4f}",
            "perm_ci95_low": f"{pb['perm_bal_acc_ci95_low']:.4f}",
            "perm_ci95_high": f"{pb['perm_bal_acc_ci95_high']:.4f}",
            "perm_p_value": f"{pb['perm_p_value']:.6f}",
            "mi_corrected_bits": f"{pb['mi_corrected_bits']:.6f}",
            "mi_miller_madow_bias_bits": f"{pb.get('mi_miller_madow_bias_bits', 0.0):.6f}",
        }
        summary_rows.append(base_row)

        dd = ev.get("distribution_diagnostics", {})
        vet = ev.get("alignment_diagnostics", {}).get("victim_equal_time_check", {})
        fi_pct = ov.get("forced_idle", {}).get("forced_idle_pct", "") if ov else ""
        med_slice = ov.get("cadence", {}).get("median_slice_ms", "") if ov else ""
        vet_passed = vet.get("equal_time_passed")
        ev_cons = ev.get("consensus") if isinstance(ev.get("consensus"), dict) else {}
        ov_cons = ov.get("consensus") if (ov and isinstance(ov.get("consensus"), dict)) else {}
        ev_metrics = ev_cons.get("metrics", {})
        ov_metrics = ov_cons.get("metrics", {})
        repeats_n = int(ev_cons.get("repeats") or 1)
        verdict_agree = ev_cons.get("agreement_label") or "1/1"

        def _cm(m_dict: dict, key: str, stat_key: str, digits: int) -> str:
            blk = m_dict.get(key)
            if not isinstance(blk, dict):
                return ""
            return _fmt_opt_float(blk.get(stat_key), digits)

        def _cm_int(m_dict: dict, key: str, stat_key: str) -> str:
            blk = m_dict.get(key)
            if not isinstance(blk, dict) or blk.get(stat_key) is None:
                return ""
            return str(int(round(float(blk[stat_key]))))

        full_rows.append(
            {
                **base_row,
                "repeats": repeats_n,
                "verdict_agreement": verdict_agree,
                "max_abs_welch_t_min": _cm(ev_metrics, "max_abs_welch_t", "min", 4),
                "max_abs_welch_t_max": _cm(ev_metrics, "max_abs_welch_t", "max", 4),
                "max_abs_welch_t_iqr": _cm(ev_metrics, "max_abs_welch_t", "iqr", 4),
                "balanced_accuracy_min": _cm(ev_metrics, "balanced_accuracy", "min", 4),
                "balanced_accuracy_max": _cm(ev_metrics, "balanced_accuracy", "max", 4),
                "balanced_accuracy_iqr": _cm(ev_metrics, "balanced_accuracy", "iqr", 4),
                "mi_corrected_bits_min": _cm(ev_metrics, "mi_corrected_bits", "min", 6),
                "mi_corrected_bits_max": _cm(ev_metrics, "mi_corrected_bits", "max", 6),
                "mi_corrected_bits_iqr": _cm(ev_metrics, "mi_corrected_bits", "iqr", 6),
                "overlap_pct_min": _cm(ov_metrics, "concurrent_overlap_pct", "min", 4),
                "overlap_pct_max": _cm(ov_metrics, "concurrent_overlap_pct", "max", 4),
                "case_d_min": _cm_int(ov_metrics, "total_transitions", "min"),
                "case_d_max": _cm_int(ov_metrics, "total_transitions", "max"),
                "roc_auc": _fmt_opt_float(hc.get("roc_auc"), 6),
                "f1_score": _fmt_opt_float(hc.get("f1_score"), 6),
                "ber": _fmt_opt_float(hc.get("ber"), 6),
                "ks_statistic": _fmt_opt_float(dd.get("ks_statistic"), 6),
                "cohens_d": _fmt_opt_float(dd.get("cohens_d"), 6),
                "mannwhitney_p_value": _fmt_opt_float(dd.get("mannwhitney_p_value"), 6),
                "median_shift": _fmt_opt_float(dd.get("median_shift"), 6),
                "forced_idle_pct": _fmt_opt_float(fi_pct, 4),
                "runnable_preemptions_to_idle": case_d_blk.get("runnable_preemptions_to_idle", "") if ov else "",
                "voluntary_sleep_to_idle": case_d_blk.get("voluntary_sleep_to_idle", "") if ov else "",
                "median_slice_ms": _fmt_opt_float(med_slice, 4),
                "victim_equal_time_max_t": _fmt_opt_float(vet.get("max_abs_welch_t"), 4),
                "victim_equal_time_passed": str(vet_passed).lower() if isinstance(vet_passed, bool) else "",
            }
        )

    if out_csv is not None:
        out_csv.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(summary_rows).to_csv(out_csv, index=False)

    if out_full_csv is not None:
        out_full_csv.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(full_rows).to_csv(out_full_csv, index=False)

    if out_md is not None:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(format_summary_markdown_table(full_rows), encoding="utf-8")

    if out_csv is None and out_md is None and out_full_csv is None:
        print(json.dumps({"runs": summary_rows}, indent=2))

    if plot_path is not None:
        render_compare_runs_plot(plot_path, loaded_runs)

    return EXIT_PASS


def run_inspect_csv(csv_path: pathlib.Path) -> int:
    if not csv_path.exists():
        print(f"ERROR: File not found: {csv_path}", file=sys.stderr)
        return EXIT_INCONCLUSIVE
    with _open_csv_text(csv_path) as fh:
        reader = csv.DictReader(fh)
        cols = reader.fieldnames or []
        first_row = next(reader, None)
        row_count = (1 + sum(1 for _ in reader)) if first_row is not None else 0
    info = {
        "path": _serialize_path(csv_path),
        "columns": cols,
        "row_count": row_count,
        "sample_first_row": first_row,
    }
    print(json.dumps(info, indent=2))
    return EXIT_PASS


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Module 3A: SQUIP contention scientific statistical analyzer.")
    sub = p.add_subparsers(dest="cmd", required=True)

    pa = sub.add_parser("analyze-run", help="Run dudect Welch's t, held-out classifier, and 1000-perm MI.")
    pa.add_argument("--samples-csv", required=True)
    pa.add_argument("--labels-csv")
    pa.add_argument("--mode", choices=["unisolated", "isolated", "control"], required=True)
    pa.add_argument("--permutations", type=int, default=1000)
    pa.add_argument("--num-thresholds", type=int, default=40)
    pa.add_argument("--guard-frac", type=float, default=0.0, help="Trim edge fraction [0, 0.45) of victim windows.")
    pa.add_argument(
        "--window-agg",
        choices=["median", "mean"],
        default="median",
        help="Aggregation across observer probes within each victim window (default: median).",
    )
    pa.add_argument(
        "--allow-unequal-victim-time",
        action="store_true",
        help="Diagnostic override: do not fail closed if victim_equal_time_check detects |t| > 4.5.",
    )
    pa.add_argument("--seed", type=int, default=42)
    pa.add_argument(
        "--max-rows-per-class",
        type=int,
        help="Optional balanced streaming cap per binary class (for multi-million-row .csv.xz inputs).",
    )
    pa.add_argument("--out-json")
    pa.add_argument("--plot")

    pm = sub.add_parser("meta-summary", help="Verify secondary manifest SHA-256 and write meta-summary CSV.")
    pm.add_argument("--secondary-dir", default="data/raw/secondary")
    pm.add_argument("--out-csv", default="data/processed/secondary_meta_summary.csv")
    pm.add_argument("--plot")

    po = sub.add_parser("overhead-summary", help="Summarise 4-policy perf stat benchmark CSV.")
    po.add_argument("--perf-csv", required=True)
    po.add_argument("--n-cpus", type=int, default=32)
    po.add_argument("--out-csv", default="data/processed/security_perf_summary.csv")
    po.add_argument("--plot")

    pc = sub.add_parser("calibrate-summary", help="Summarise N=1..30 calibration CSV and detect ALU1 stall knee.")
    pc.add_argument("--calibrate-csv", required=True)
    pc.add_argument("--out-json")
    pc.add_argument("--out-csv")
    pc.add_argument("--plot")

    pi = sub.add_parser("inspect-csv", help="Inspect CSV/.csv.xz headers in O(1) memory (prevents schema traps).")
    pi.add_argument("--csv", required=True)

    pcr = sub.add_parser("compare-runs", help="Synthesise multi-run eval/overlap JSONs into summary tables and plots.")
    pcr.add_argument("--run", action="append", required=True, help="LABEL=PATH to eval.json (repeatable).")
    pcr.add_argument("--overlap", action="append", default=[], help="LABEL=PATH to overlap_report.json (optional).")
    pcr.add_argument("--out-csv", help="Output summary CSV path.")
    pcr.add_argument("--out-full-csv", help="Output extended full-metrics CSV path.")
    pcr.add_argument("--out-md", help="Output Markdown summary table path.")
    pcr.add_argument("--plot", help="Output overlaid dudect Welch's |t| vector PDF path.")

    pae = sub.add_parser("aggregate-evals", help="Aggregate K repeat eval.json reports into consensus eval.json.")
    pae.add_argument("--eval", action="append", required=True, help="Path to a repeat eval.json (repeatable).")
    pae.add_argument("--overlap", action="append", default=[], help="Matching repeat overlap_report.json (optional).")
    pae.add_argument("--out-json", help="Output consensus eval.json path.")
    pae.add_argument("--out-repeats-csv", help="Optional CSV table of per-repeat metrics.")
    pae.add_argument("--plot", help="Optional consensus dudect Welch's |t| PDF path.")

    pac = sub.add_parser("aggregate-calibrations", help="Aggregate K repeat calibration_summary.json reports into consensus.")
    pac.add_argument("--cal-json", action="append", required=True, help="Path to a repeat calibration_summary.json (repeatable).")
    pac.add_argument("--out-json", help="Output consensus calibration_summary.json path.")
    pac.add_argument("--out-csv", help="Output consensus calibration_summary.csv path.")
    pac.add_argument("--plot", help="Optional consensus calibration curve PDF path.")
    return p


def _cmd_inspect_csv(args: argparse.Namespace) -> int:
    return run_inspect_csv(_resolve_safe_path(args.csv))


def _cmd_aggregate_evals(args: argparse.Namespace) -> int:
    return run_aggregate_evals(
        [_resolve_safe_path(p) for p in args.eval],
        overlap_paths=[_resolve_safe_path(p) for p in args.overlap] if args.overlap else None,
        out_json=_resolve_opt_path(args.out_json),
        out_repeats_csv=_resolve_opt_path(args.out_repeats_csv),
        plot_path=_resolve_opt_path(args.plot),
    )


def _cmd_aggregate_calibrations(args: argparse.Namespace) -> int:
    return run_aggregate_calibrations(
        [_resolve_safe_path(p) for p in args.cal_json],
        out_json=_resolve_opt_path(args.out_json),
        out_csv=_resolve_opt_path(args.out_csv),
        plot_path=_resolve_opt_path(args.plot),
    )


def _cmd_compare_runs(args: argparse.Namespace) -> int:
    return run_compare_runs(
        args.run,
        args.overlap,
        out_csv=_resolve_opt_path(args.out_csv),
        out_md=_resolve_opt_path(args.out_md),
        plot_path=_resolve_opt_path(args.plot),
        out_full_csv=_resolve_opt_path(args.out_full_csv),
    )


def _cmd_calibrate_summary(args: argparse.Namespace) -> int:
    return run_calibrate_summary(
        _resolve_safe_path(args.calibrate_csv),
        out_json=_resolve_opt_path(args.out_json),
        out_csv=_resolve_opt_path(args.out_csv),
        plot_path=_resolve_opt_path(args.plot),
    )


def _cmd_meta_summary(args: argparse.Namespace) -> int:
    return run_meta_summary(
        _resolve_safe_path(args.secondary_dir),
        _resolve_safe_path(args.out_csv),
        _resolve_opt_path(args.plot),
    )


def _cmd_overhead_summary(args: argparse.Namespace) -> int:
    return run_overhead_summary(
        _resolve_safe_path(args.perf_csv),
        _resolve_safe_path(args.out_csv),
        n_cpus=args.n_cpus,
        plot_path=_resolve_opt_path(args.plot),
    )


def _cmd_analyze_run(args: argparse.Namespace) -> int:
    samples_path = _resolve_safe_path(args.samples_csv)
    labels_path = _resolve_opt_path(args.labels_csv)
    out_json_path = _resolve_opt_path(args.out_json)
    plot_path = _resolve_opt_path(args.plot)
    if not samples_path.exists() or (labels_path is not None and not labels_path.exists()):
        print("ERROR: Input CSV not found.", file=sys.stderr)
        return EXIT_INCONCLUSIVE

    x_vals, y_vals, align_diag = load_run_samples_with_diagnostics(
        samples_path,
        labels_path,
        guard_frac=args.guard_frac,
        max_rows_per_class=args.max_rows_per_class,
        window_agg=args.window_agg,
    )
    result = analyze_binary_leakage(
        x_vals,
        y_vals,
        mode=args.mode,
        permutations=args.permutations,
        num_thresholds=args.num_thresholds,
        seed=args.seed,
    )
    result["alignment_diagnostics"] = align_diag
    vet = align_diag.get("victim_equal_time_check")
    if (
        vet
        and vet.get("checked")
        and not vet.get("equal_time_passed")
        and not args.allow_unequal_victim_time
    ):
        result["verdict"] = "INCONCLUSIVE_VICTIM_TIMING_LEAK"
        result["exit_code"] = EXIT_INCONCLUSIVE
        rel_diff = vet.get("median_rel_diff_pct")
        tol_pct = vet.get("rel_tol_pct", VICTIM_EQUAL_TIME_REL_TOL_PCT)
        rel_clause = f", median_rel_diff={rel_diff}% > {tol_pct}%" if rel_diff is not None else ""
        result["reason"] = (
            f"Victim equal-time audit failed (max |t|={vet['max_abs_welch_t']} > {WELCH_THRESHOLD}{rel_clause})."
        )
    if out_json_path is not None:
        out_json_path.parent.mkdir(parents=True, exist_ok=True)
        out_json_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    else:
        print(json.dumps(result, indent=2))

    if plot_path is not None and result["exit_code"] != EXIT_INCONCLUSIVE:
        render_welch_curve_plot(plot_path, result)

    return int(result["exit_code"])


_CLI_DISPATCH = {
    "inspect-csv": _cmd_inspect_csv,
    "aggregate-evals": _cmd_aggregate_evals,
    "aggregate-calibrations": _cmd_aggregate_calibrations,
    "compare-runs": _cmd_compare_runs,
    "calibrate-summary": _cmd_calibrate_summary,
    "meta-summary": _cmd_meta_summary,
    "overhead-summary": _cmd_overhead_summary,
    "analyze-run": _cmd_analyze_run,
}


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    handler = _CLI_DISPATCH[args.cmd]
    try:
        return handler(args)
    except (ValueError, KeyError, RuntimeError, lzma.LZMAError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INCONCLUSIVE


if __name__ == "__main__":
    raise SystemExit(main())
