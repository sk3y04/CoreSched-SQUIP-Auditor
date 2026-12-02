#!/usr/bin/env bash
set -euo pipefail

REPEATS=10
SKIP_ANALYSIS=0
OPEN_GALLERY=0
DRY_RUN=0

PYTHON="${PYTHON:-python3}"

usage() {
    cat <<'EOF'
Usage: ./env/render_graphics.sh [OPTIONS]

Render all summary plots, all 8 multi-panel vector infographics (PDF + SVG),
and a local HTML gallery (figures/report_gallery.html) on any machine that holds
captured data/ (no root, sudo, VMs, or Debian kernel required):
  Stage 1: Refresh analysis CSVs/JSONs & summary PDFs (skip via --skip-analysis)
  Stage 2: Generate all 8 vector infographics in figures/*.pdf and docs/figures/*.svg
  Stage 3: Build figures/report_gallery.html (optionally launch with --open)

Options:
  --repeats N          Expected repeat count for --dry-run distribution paths (default: 10)
  --skip-analysis      Skip Stage 1 analysis/summary PDFs; render only the 8 infographics & gallery
  --open               Open figures/report_gallery.html in the default desktop browser
  --dry-run            Print commands without executing anything
  -h, --help           Show this help message and exit
EOF
}

is_pos_int() {
    local value="$1"
    [[ "$value" =~ ^[1-9][0-9]*$ ]]
}

require_value_arg() {
    local opt="$1"
    local argc="$2"
    if [[ "$argc" -lt 2 ]]; then
        echo "ERROR: $opt requires an argument." >&2
        exit 2
    fi
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --repeats)
            require_value_arg "$1" "$#"
            REPEATS="$2"
            shift 2
            ;;
        --skip-analysis)
            SKIP_ANALYSIS=1
            shift
            ;;
        --open)
            OPEN_GALLERY=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERROR: Unknown argument '$1'." >&2
            usage >&2
            exit 2
            ;;
    esac
done

if ! is_pos_int "$REPEATS"; then
    echo "ERROR: --repeats must be a positive integer (got '$REPEATS')." >&2
    exit 2
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

if [[ "$DRY_RUN" -eq 0 ]]; then
    PYTHON_EXEC="$(command -v "$PYTHON" || true)"
    if [[ -z "$PYTHON_EXEC" || ! -x "$PYTHON_EXEC" ]]; then
        echo "ERROR: Python interpreter '$PYTHON' not found or not executable." >&2
        exit 2
    fi
    if ! "$PYTHON_EXEC" -c 'import numpy, scipy, pandas, sklearn, matplotlib' 2>/dev/null; then
        echo "ERROR: '$PYTHON_EXEC' is missing required scientific/plotting packages (numpy, scipy, pandas, sklearn, matplotlib)." >&2
        exit 2
    fi
    mkdir -p figures docs/figures
else
    PYTHON_EXEC="$PYTHON"
fi

log_banner() {
    local msg="$1"
    echo ""
    echo "========================================================================"
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $msg"
    echo "========================================================================"
}

run_cmd() {
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '[DRY-RUN]'
        printf ' %q' "$@"
        printf '\n'
        return 0
    fi
    printf '[CMD]'
    printf ' %q' "$@"
    printf '\n'
    "$@"
}

resolve_observer_file() {
    local dir="$1"
    if [[ -f "$dir/observer_raw.csv.xz" ]]; then
        echo "$dir/observer_raw.csv.xz"
        return 0
    fi
    if [[ -f "$dir/observer_raw.csv" ]]; then
        echo "$dir/observer_raw.csv"
        return 0
    fi
    return 1
}

append_dist_pair() {
    local u_obs="$1"
    local u_lbl="$2"
    local i_obs="$3"
    local i_lbl="$4"
    DIST_ARGS+=(
        --unisolated-samples "$u_obs"
        --unisolated-labels "$u_lbl"
        --isolated-samples "$i_obs"
        --isolated-labels "$i_lbl"
    )
}

build_distribution_args() {
    DIST_ARGS=()
    if [[ "$DRY_RUN" -eq 1 ]]; then
        if [[ "$REPEATS" -eq 1 ]]; then
            append_dist_pair \
                "data/raw/local_runs/b4_kvm_smt_unisolated/observer_raw.csv.xz" \
                "data/raw/local_runs/b4_kvm_smt_unisolated/victim_labels.csv" \
                "data/raw/local_runs/b6_kvm_smt_distinct/observer_raw.csv.xz" \
                "data/raw/local_runs/b6_kvm_smt_distinct/victim_labels.csv"
            return 0
        fi
        local i idx
        for ((i = 1; i <= REPEATS; i++)); do
            idx="$(printf '%02d' "$i")"
            append_dist_pair \
                "data/raw/local_runs/b4_kvm_smt_unisolated_r${idx}/observer_raw.csv.xz" \
                "data/raw/local_runs/b4_kvm_smt_unisolated_r${idx}/victim_labels.csv" \
                "data/raw/local_runs/b6_kvm_smt_distinct_r${idx}/observer_raw.csv.xz" \
                "data/raw/local_runs/b6_kvm_smt_distinct_r${idx}/victim_labels.csv"
        done
        return 0
    fi

    if [[ -d "data/raw/local_runs/b4_kvm_smt_unisolated_r01" && -d "data/raw/local_runs/b6_kvm_smt_distinct_r01" ]]; then
        local i=1 idx u_dir i_dir u_obs i_obs
        while true; do
            idx="$(printf '%02d' "$i")"
            u_dir="data/raw/local_runs/b4_kvm_smt_unisolated_r${idx}"
            i_dir="data/raw/local_runs/b6_kvm_smt_distinct_r${idx}"
            if [[ ! -d "$u_dir" || ! -d "$i_dir" ]]; then
                break
            fi
            u_obs="$(resolve_observer_file "$u_dir" || true)"
            i_obs="$(resolve_observer_file "$i_dir" || true)"
            if [[ -n "$u_obs" && -n "$i_obs" && -f "$u_dir/victim_labels.csv" && -f "$i_dir/victim_labels.csv" ]]; then
                append_dist_pair "$u_obs" "$u_dir/victim_labels.csv" "$i_obs" "$i_dir/victim_labels.csv"
            fi
            i=$((i + 1))
        done
        return 0
    fi

    local u_obs i_obs
    u_obs="$(resolve_observer_file "data/raw/local_runs/b4_kvm_smt_unisolated" || true)"
    i_obs="$(resolve_observer_file "data/raw/local_runs/b6_kvm_smt_distinct" || true)"
    if [[ -n "$u_obs" && -n "$i_obs" \
        && -f "data/raw/local_runs/b4_kvm_smt_unisolated/victim_labels.csv" \
        && -f "data/raw/local_runs/b6_kvm_smt_distinct/victim_labels.csv" ]]; then
        append_dist_pair \
            "$u_obs" "data/raw/local_runs/b4_kvm_smt_unisolated/victim_labels.csv" \
            "$i_obs" "data/raw/local_runs/b6_kvm_smt_distinct/victim_labels.csv"
    fi
}

START_TS="$(date +%s)"

if [[ "$SKIP_ANALYSIS" -eq 0 ]]; then
    log_banner "Stage 1: Refreshing Statistical Summaries & Overview Plots"
    run_cmd "$PYTHON_EXEC" analysis/contention_analyzer.py meta-summary \
        --secondary-dir data/raw/secondary \
        --out-csv data/processed/secondary_meta_summary.csv \
        --plot figures/secondary_channels.pdf

    run_cmd "$PYTHON_EXEC" analysis/contention_analyzer.py analyze-run \
        --samples-csv data/raw/secondary/divide_and_surrender_timings_10k.csv \
        --mode unisolated \
        --permutations 1000 \
        --out-json data/processed/div_smt_welch_t_results.json

    if [[ "$DRY_RUN" -eq 1 || -f "data/raw/local_runs/b9_perf_4policy/perf_policies.csv" ]]; then
        PERF_NCPUS="$(nproc 2>/dev/null || echo 32)"
        if [[ "$DRY_RUN" -eq 0 && -f "data/processed/b9_perf_4policy/perf_summary.csv" ]]; then
            PERF_NCPUS="$("$PYTHON_EXEC" -c 'import csv, pathlib; r = next(csv.DictReader(pathlib.Path("data/processed/b9_perf_4policy/perf_summary.csv").open(encoding="utf-8"))); print(r.get("n_cpus", "32"))' 2>/dev/null || echo "$PERF_NCPUS")"
        fi
        run_cmd "$PYTHON_EXEC" analysis/contention_analyzer.py overhead-summary \
            --perf-csv data/raw/local_runs/b9_perf_4policy/perf_policies.csv \
            --n-cpus "$PERF_NCPUS" \
            --out-csv data/processed/b9_perf_4policy/perf_summary.csv \
            --plot figures/perf_overhead.pdf
    fi

    run_cmd "$PYTHON_EXEC" analysis/contention_analyzer.py compare-runs \
        --run "B2 Native Unisolated=data/processed/b2_native_unisolated/eval.json" \
        --run "B3 Native PR_SCHED_CORE=data/processed/b3_native_distinct/eval.json" \
        --run "B4 KVM Unisolated=data/processed/b4_kvm_smt_unisolated/eval.json" \
        --overlap "B4 KVM Unisolated=data/processed/b4_kvm_smt_unisolated/overlap_report.json" \
        --run "B5 KVM H1 (--scope thread)=data/processed/b5_kvm_h1_scope_thread/eval.json" \
        --overlap "B5 KVM H1 (--scope thread)=data/processed/b5_kvm_h1_scope_thread/overlap_report.json" \
        --run "B6 KVM PR_SCHED_CORE=data/processed/b6_kvm_smt_distinct/eval.json" \
        --overlap "B6 KVM PR_SCHED_CORE=data/processed/b6_kvm_smt_distinct/overlap_report.json" \
        --run "B7 KVM 2-vCPU=data/processed/b7_kvm_smt_2vcpu/eval.json" \
        --overlap "B7 KVM 2-vCPU=data/processed/b7_kvm_smt_2vcpu/overlap_report.json" \
        --run "B8a KVM Same-L3=data/processed/b8a_kvm_same_l3/eval.json" \
        --run "B8b KVM Cross-CCX=data/processed/b8b_kvm_cross_ccx/eval.json" \
        --out-csv data/processed/experiment_summary.csv \
        --out-full-csv data/processed/experiment_full_metrics.csv \
        --out-md data/processed/experiment_summary.md \
        --plot figures/dudect_welch.pdf
fi

log_banner "Stage 2: Rendering All 8 Multi-Panel Vector Infographics (PDF + SVG)"
run_cmd "$PYTHON_EXEC" analysis/infographic_generator.py secondary-dashboard \
    --secondary-dir data/raw/secondary \
    --div-smt-json data/processed/div_smt_welch_t_results.json \
    --out-pdf figures/secondary_dashboard.pdf \
    --out-svg docs/figures/secondary_dashboard.svg

run_cmd "$PYTHON_EXEC" analysis/infographic_generator.py experiment-dashboard \
    --calibration-json data/processed/b1_calibration_n1_30/calibration_summary.json \
    --overlap-json data/processed/b6_kvm_smt_distinct/overlap_report.json \
    --unisolated-json data/processed/b4_kvm_smt_unisolated/eval.json \
    --isolated-json data/processed/b6_kvm_smt_distinct/eval.json \
    --perf-csv data/raw/local_runs/b9_perf_4policy/perf_policies.csv \
    --out-pdf figures/experiment_dashboard.pdf \
    --out-svg docs/figures/experiment_dashboard.svg

run_cmd "$PYTHON_EXEC" analysis/infographic_generator.py timeline-comparison \
    --broken-intervals data/processed/b5_kvm_h1_scope_thread/sched_intervals.csv \
    --broken-report data/processed/b5_kvm_h1_scope_thread/overlap_report.json \
    --isolated-intervals data/processed/b6_kvm_smt_distinct/sched_intervals.csv \
    --isolated-report data/processed/b6_kvm_smt_distinct/overlap_report.json \
    --out-pdf figures/h1_vs_isolated_timeline.pdf \
    --out-svg docs/figures/h1_vs_isolated_timeline.svg

build_distribution_args
if [[ "${#DIST_ARGS[@]}" -gt 0 ]]; then
    run_cmd "$PYTHON_EXEC" analysis/infographic_generator.py distribution-comparison \
        "${DIST_ARGS[@]}" \
        --guard-frac 0.10 \
        --window-agg mean \
        --out-pdf figures/fig_distribution_before_after.pdf \
        --out-svg docs/figures/distribution_before_after.svg
else
    echo "[STAGE 2] WARN: Raw observer captures (B4/B6) not found under data/raw/local_runs/; skipping distribution-comparison."
fi

run_cmd "$PYTHON_EXEC" analysis/infographic_generator.py triangulation-dashboard \
    --secondary-dir data/raw/secondary \
    --div-smt-json data/processed/div_smt_welch_t_results.json \
    --calibration-json data/processed/b1_calibration_n1_30/calibration_summary.json \
    --full-metrics-csv data/processed/experiment_full_metrics.csv \
    --perf-summary-csv data/processed/b9_perf_4policy/perf_summary.csv \
    --out-pdf figures/triangulation_dashboard.pdf \
    --out-svg docs/figures/triangulation_dashboard.svg

run_cmd "$PYTHON_EXEC" analysis/infographic_generator.py matrix-scorecard \
    --full-metrics-csv data/processed/experiment_full_metrics.csv \
    --out-pdf figures/matrix_scorecard.pdf \
    --out-svg docs/figures/matrix_scorecard.svg

run_cmd "$PYTHON_EXEC" analysis/infographic_generator.py perf-mechanism \
    --perf-csv data/raw/local_runs/b9_perf_4policy/perf_policies.csv \
    --perf-summary-csv data/processed/b9_perf_4policy/perf_summary.csv \
    --out-pdf figures/perf_mechanism.pdf \
    --out-svg docs/figures/perf_mechanism.svg

run_cmd "$PYTHON_EXEC" analysis/infographic_generator.py repeat-stability \
    --eval-json "B2 Native Unisolated=data/processed/b2_native_unisolated/eval.json" \
    --eval-json "B3 Native PR_SCHED_CORE=data/processed/b3_native_distinct/eval.json" \
    --eval-json "B4 KVM Unisolated=data/processed/b4_kvm_smt_unisolated/eval.json" \
    --eval-json "B5 KVM H1 (--scope thread)=data/processed/b5_kvm_h1_scope_thread/eval.json" \
    --eval-json "B6 KVM PR_SCHED_CORE=data/processed/b6_kvm_smt_distinct/eval.json" \
    --eval-json "B7 KVM 2-vCPU=data/processed/b7_kvm_smt_2vcpu/eval.json" \
    --eval-json "B8a KVM Same-L3=data/processed/b8a_kvm_same_l3/eval.json" \
    --eval-json "B8b KVM Cross-CCX=data/processed/b8b_kvm_cross_ccx/eval.json" \
    --overlap-json "B4 KVM Unisolated=data/processed/b4_kvm_smt_unisolated/overlap_report.json" \
    --overlap-json "B5 KVM H1 (--scope thread)=data/processed/b5_kvm_h1_scope_thread/overlap_report.json" \
    --overlap-json "B6 KVM PR_SCHED_CORE=data/processed/b6_kvm_smt_distinct/overlap_report.json" \
    --overlap-json "B7 KVM 2-vCPU=data/processed/b7_kvm_smt_2vcpu/overlap_report.json" \
    --calibration-json data/processed/b1_calibration_n1_30/calibration_summary.json \
    --out-pdf figures/repeat_stability.pdf \
    --out-svg docs/figures/repeat_stability.svg

log_banner "Stage 3: Packaging Local Graphical HTML Report"
run_cmd "$PYTHON_EXEC" analysis/infographic_generator.py build-gallery \
    --figures-dir docs/figures \
    --summary-csv data/processed/experiment_summary.csv \
    --perf-summary-csv data/processed/b9_perf_4policy/perf_summary.csv \
    --out-html figures/report_gallery.html

if [[ "$DRY_RUN" -eq 0 ]]; then
    ELAPSED="$(( $(date +%s) - START_TS ))"
    echo ""
    echo "Rendered all figures in ${ELAPSED}s."
    echo "  Vector PDFs   : figures/*.pdf"
    echo "  Vector SVGs   : docs/figures/*.svg"
    echo "  HTML gallery  : figures/report_gallery.html"
    if [[ "$OPEN_GALLERY" -eq 1 && ( -n "${DISPLAY:-}" || -n "${WAYLAND_DISPLAY:-}" ) ]] \
        && command -v xdg-open >/dev/null 2>&1; then
        xdg-open figures/report_gallery.html >/dev/null 2>&1 &
    fi
fi
