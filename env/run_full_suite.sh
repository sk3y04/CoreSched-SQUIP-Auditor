#!/usr/bin/env bash
set -euo pipefail

REPEATS=10
PERF_REPEATS=30
COOLDOWN_SEC="1.0"
SAMPLES=1000
TRIALS=1000
SKIP_BUILD=0
SKIP_PREFLIGHT=0
SKIP_VMS_BUILD=0
REBUILD_VMS=0
DRY_RUN=0

PYTHON="${PYTHON:-python3}"
OS_RELEASE_PATH="${OS_RELEASE_PATH:-/etc/os-release}"

usage() {
    cat <<'EOF'
Usage: ./env/run_full_suite.sh [OPTIONS]

Run headless bare-metal Debian 13 (trixie) captures and statistical analysis:
  Stage 0: Build binaries, verify objdump/test invariants, preflight, and VM image
  Stage 1: Native experiments in coresched-auditor.slice (B1-B3 x repeats, B9 x perf-repeats)
  Stage 2: Cross-VM KVM/QEMU experiments across 4 topologies (B4, B5, B6, B7, B8a, B8b)
  Stage 3: Statistical & trace synthesis (meta-summary, DIV-SMT, compare-runs) + audit

After copying data/ to a workstation with GUI, render all figures & the HTML gallery via:
  ./env/render_graphics.sh --open

Options:
  --repeats N          Independent repeats for B1-B8b (default: 10)
  --perf-repeats N     Repeats per policy for B9 perf stat benchmark (default: 30)
  --cooldown-sec S     Cooldown seconds between repeats (default: 1.0)
  --samples N          Observer samples per N in B1 calibration (default: 1000)
  --trials N           Victim trials per B2-B8b repeat (default: 1000)
  --skip-build         Skip make, make check-asm, and make test
  --skip-preflight     Skip make preflight
  --skip-vms-build     Skip make vms-build
  --rebuild-vms        Force make vms-build even if guest images already exist
  --dry-run            Print the full command sequence without executing anything
  -h, --help           Show this help message and exit
EOF
}

is_pos_int() {
    local value="$1"
    [[ "$value" =~ ^[1-9][0-9]*$ ]]
}

is_nonneg_num() {
    local value="$1"
    [[ "$value" =~ ^[0-9]+([.][0-9]+)?$ ]]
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
        --perf-repeats)
            require_value_arg "$1" "$#"
            PERF_REPEATS="$2"
            shift 2
            ;;
        --cooldown-sec)
            require_value_arg "$1" "$#"
            COOLDOWN_SEC="$2"
            shift 2
            ;;
        --samples)
            require_value_arg "$1" "$#"
            SAMPLES="$2"
            shift 2
            ;;
        --trials)
            require_value_arg "$1" "$#"
            TRIALS="$2"
            shift 2
            ;;
        --skip-build)
            SKIP_BUILD=1
            shift
            ;;
        --skip-preflight)
            SKIP_PREFLIGHT=1
            shift
            ;;
        --skip-vms-build)
            SKIP_VMS_BUILD=1
            shift
            ;;
        --rebuild-vms)
            REBUILD_VMS=1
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
if ! is_pos_int "$PERF_REPEATS"; then
    echo "ERROR: --perf-repeats must be a positive integer (got '$PERF_REPEATS')." >&2
    exit 2
fi
if ! is_pos_int "$SAMPLES"; then
    echo "ERROR: --samples must be a positive integer (got '$SAMPLES')." >&2
    exit 2
fi
if ! is_pos_int "$TRIALS"; then
    echo "ERROR: --trials must be a positive integer (got '$TRIALS')." >&2
    exit 2
fi
if ! is_nonneg_num "$COOLDOWN_SEC"; then
    echo "ERROR: --cooldown-sec must be >= 0 (got '$COOLDOWN_SEC')." >&2
    exit 2
fi

if [[ "$DRY_RUN" -eq 0 ]]; then
    if [[ -r "$OS_RELEASE_PATH" ]]; then
        # shellcheck disable=SC1090
        . "$OS_RELEASE_PATH"
    fi
    if [[ "${ID:-}" != "debian" || "${VERSION_CODENAME:-}" != "trixie" ]]; then
        echo "ERROR: Bare-metal captures require Debian 13 (trixie); got ID='${ID:-unknown}' VERSION_CODENAME='${VERSION_CODENAME:-unknown}'. Use --dry-run on other hosts, or ./env/render_graphics.sh to render figures from captured data." >&2
        exit 2
    fi
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

EXPERIMENTAL_SLICE="$("$PYTHON" -c 'import pathlib, tomllib; p = pathlib.Path("env/lab.toml"); cfg = tomllib.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}; print(cfg.get("cpu", {}).get("experimental_slice", "coresched-auditor.slice"))' 2>/dev/null || echo "coresched-auditor.slice")"

if [[ "$DRY_RUN" -eq 0 ]]; then
    PYTHON_EXEC="$(command -v "$PYTHON" || true)"
    if [[ -z "$PYTHON_EXEC" || ! -x "$PYTHON_EXEC" ]]; then
        echo "ERROR: Python interpreter '$PYTHON' not found or not executable." >&2
        exit 2
    fi
    if ! "$PYTHON_EXEC" -c 'import numpy, scipy, pandas, sklearn' 2>/dev/null; then
        echo "ERROR: '$PYTHON_EXEC' is missing required scientific packages (numpy, scipy, pandas, sklearn)." >&2
        echo "Hint: sudo apt-get install -y python3-numpy python3-scipy python3-pandas python3-sklearn" >&2
        exit 2
    fi
else
    PYTHON_EXEC="$PYTHON"
fi

VMS_ACTIVE=0
SUDO_KEEPALIVE_PID=""

cleanup() {
    if [[ -n "$SUDO_KEEPALIVE_PID" ]]; then
        kill "$SUDO_KEEPALIVE_PID" 2>/dev/null || true
    fi
    if [[ "$VMS_ACTIVE" -eq 1 && "$DRY_RUN" -eq 0 ]]; then
        echo "[CLEANUP] Stopping active KVM guests..."
        make vms-stop >/dev/null 2>&1 || true
        VMS_ACTIVE=0
    fi
}
trap cleanup EXIT INT TERM

if [[ "$DRY_RUN" -eq 0 && "$EUID" -ne 0 ]]; then
    echo "[INIT] Authenticating sudo session for unattended bare-metal execution..."
    sudo -v
    (
        while true; do
            sleep 240
            sudo -n true 2>/dev/null || exit 0
        done
    ) &
    SUDO_KEEPALIVE_PID=$!
fi

LOG_FILE=""
if [[ "$DRY_RUN" -eq 0 ]]; then
    mkdir -p vms/logs
    LOG_FILE="vms/logs/run_full_suite_$(date -u +%Y%m%dT%H%M%SZ).log"
    exec > >(tee -a "$LOG_FILE") 2>&1
    echo "[INIT] Logging headless capture & analysis output to $LOG_FILE"
fi

START_TS="$(date +%s)"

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

run_in_slice() {
    if [[ "$EUID" -eq 0 ]]; then
        run_cmd systemd-run --quiet --scope --slice="$EXPERIMENTAL_SLICE" --same-dir -- "$@"
    else
        run_cmd sudo systemd-run --quiet --scope --slice="$EXPERIMENTAL_SLICE" --same-dir -- \
            setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env -- "$@"
    fi
}

start_vms() {
    local topo="$1"
    local smp="$2"
    VMS_ACTIVE=1
    run_cmd make vms-start TOPO="$topo" SMP="$smp"
    run_cmd "$PYTHON_EXEC" analysis/experiment_runner.py sync-guests
}

stop_vms() {
    run_cmd make vms-stop
    VMS_ACTIVE=0
}

run_kvm_experiment() {
    run_cmd "$PYTHON_EXEC" analysis/experiment_runner.py run-experiment "$@"
}

REP_ARGS=(--repeats "$REPEATS" --cooldown-sec "$COOLDOWN_SEC" --trials "$TRIALS" --window-agg mean --compress-raw)

log_banner "Stage 0: Build, Invariants, Host Preflight & Guest Image"
if [[ "$SKIP_BUILD" -eq 0 ]]; then
    run_cmd make
    run_cmd make check-asm
    run_cmd make test
fi
if [[ "$SKIP_PREFLIGHT" -eq 0 ]]; then
    run_cmd make preflight
fi
if [[ "$SKIP_VMS_BUILD" -eq 0 ]]; then
    if [[ "$DRY_RUN" -eq 1 || "$REBUILD_VMS" -eq 1 \
        || ! -f "vms/base_trixie_guest.ext4" \
        || ! -f "vms/victim_vm.qcow2" \
        || ! -f "vms/observer_vm.qcow2" ]]; then
        run_cmd make vms-build
    else
        echo "[STAGE 0] Reusing existing VM base image and QCOW2 overlays (pass --rebuild-vms to rebuild)."
    fi
fi
run_cmd make vms-stop

log_banner "Stage 1: Native CPU Experiments inside $EXPERIMENTAL_SLICE (B1-B3 x $REPEATS, B9 x $PERF_REPEATS)"
run_in_slice "$PYTHON_EXEC" analysis/experiment_runner.py run-calibration \
    --run-id b1_calibration_n1_30 --samples "$SAMPLES" --repeats "$REPEATS" --cooldown-sec "$COOLDOWN_SEC"
run_in_slice "$PYTHON_EXEC" analysis/experiment_runner.py run-experiment \
    --run-id b2_native_unisolated --regime native --topology smt \
    --policy unisolated "${REP_ARGS[@]}" --allow-unequal-victim-time
run_in_slice "$PYTHON_EXEC" analysis/experiment_runner.py run-experiment \
    --run-id b3_native_distinct --regime native --topology smt \
    --policy distinct_cookies "${REP_ARGS[@]}"
run_in_slice "$PYTHON_EXEC" analysis/experiment_runner.py run-perf-policies \
    --run-id b9_perf_4policy --repeats "$PERF_REPEATS"

log_banner "Stage 2A: KVM 1-vCPU Intra-Core SMT (B4, B5, B6 x $REPEATS)"
start_vms smt 1
run_kvm_experiment --run-id b4_kvm_smt_unisolated --regime kvm --topology smt --smp 1 \
    --policy unisolated "${REP_ARGS[@]}" --allow-unequal-victim-time --with-trace
run_kvm_experiment --run-id b5_kvm_h1_scope_thread --regime kvm --topology smt --smp 1 \
    --policy scope_thread "${REP_ARGS[@]}" --allow-unequal-victim-time --with-trace
run_kvm_experiment --run-id b6_kvm_smt_distinct --regime kvm --topology smt --smp 1 \
    --policy distinct_cookies "${REP_ARGS[@]}" --with-trace
stop_vms

log_banner "Stage 2B: KVM 2-vCPU Multi-Thread Isolation (B7 x $REPEATS)"
start_vms smt 2
run_kvm_experiment --run-id b7_kvm_smt_2vcpu --regime kvm --topology smt --smp 2 \
    --policy distinct_cookies "${REP_ARGS[@]}" --with-trace
stop_vms

log_banner "Stage 2C: KVM Spatial Negative Controls (B8a same_l3, B8b cross_ccx x $REPEATS)"
start_vms same_l3 1
run_kvm_experiment --run-id b8a_kvm_same_l3 --regime kvm --topology same_l3 --smp 1 \
    --policy unisolated "${REP_ARGS[@]}"
stop_vms

start_vms cross_ccx 1
run_kvm_experiment --run-id b8b_kvm_cross_ccx --regime kvm --topology cross_ccx --smp 1 \
    --policy unisolated "${REP_ARGS[@]}"
stop_vms

log_banner "Stage 3: Headless Statistical Synthesis & Provenance Audit"
run_cmd "$PYTHON_EXEC" analysis/contention_analyzer.py meta-summary \
    --secondary-dir data/raw/secondary \
    --out-csv data/processed/secondary_meta_summary.csv

run_cmd "$PYTHON_EXEC" analysis/contention_analyzer.py analyze-run \
    --samples-csv data/raw/secondary/divide_and_surrender_timings_10k.csv \
    --mode unisolated \
    --permutations 1000 \
    --out-json data/processed/div_smt_welch_t_results.json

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
    --out-md data/processed/experiment_summary.md

if [[ "$DRY_RUN" -eq 0 ]]; then
    "$PYTHON_EXEC" - <<'PY'
import json
import pathlib

manifests = sorted(pathlib.Path("data/raw/local_runs").glob("*/manifest.json"))
print(f"Sealed manifests under data/raw/local_runs/: {len(manifests)}")
for p in sorted(pathlib.Path("data/processed").glob("*/eval.json")):
    d = json.loads(p.read_text(encoding="utf-8"))
    cons = d.get("consensus") or {}
    agree = cons.get("agreement_label", "1/1")
    eq = (d.get("alignment_diagnostics") or {}).get("victim_equal_time_check") or {}
    eq_pass = eq.get("equal_time_passed")
    print(f"  {p.parent.name}: verdict={d.get('verdict')} agreement={agree} equal_time_passed={eq_pass}")
for name in ("b6_kvm_smt_distinct", "b7_kvm_smt_2vcpu"):
    op = pathlib.Path("data/processed") / name / "overlap_report.json"
    if op.is_file():
        od = json.loads(op.read_text(encoding="utf-8"))
        cons = od.get("consensus") or {}
        ov_pct = (od.get("overlap") or {}).get("concurrent_overlap_pct")
        fi_pct = (od.get("forced_idle") or {}).get("forced_idle_pct")
        trans = (od.get("case_d") or {}).get("total_transitions")
        print(
            f"  {name} trace: verdict={od.get('verdict')} "
            f"overlap={ov_pct}% forced_idle={fi_pct}% transitions={trans} "
            f"agreement={cons.get('agreement_label', '1/1')}"
        )
PY
    ELAPSED="$(( $(date +%s) - START_TS ))"
    echo ""
    echo "Completed headless capture & analysis in ${ELAPSED}s."
    echo "  Raw captures     : data/raw/local_runs/"
    echo "  Processed data   : data/processed/"
    echo "  Summary markdown : data/processed/experiment_summary.md"
    if [[ -n "$LOG_FILE" ]]; then
        echo "  Execution log    : $LOG_FILE"
    fi
    echo "  Next (GUI host)  : copy data/ to your GUI machine and run ./env/render_graphics.sh --open"
fi
