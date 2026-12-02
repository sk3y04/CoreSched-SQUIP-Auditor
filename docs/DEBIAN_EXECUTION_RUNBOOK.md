# Bare-Metal Debian 13 Execution Runbook

This runbook documents the ordered execution sequence for native and KVM/QEMU measurements on a bare-metal headless **Debian 13 ("Trixie", Linux 6.12 LTS)** host configured via [`env/lab.toml`](../env/lab.toml).

> [!IMPORTANT]
> **Execution Notes:** Run native CPU-pinned commands inside `coresched-auditor.slice` after `make preflight` so they are not constrained to housekeeping CPUs, and treat generated files under `data/raw/local_runs/` as append-only captures. You can print this sequence at any time via `python3 analysis/experiment_runner.py plan-suite`.

---

## Two-Host Automated Workflow (`run_full_suite.sh` + `render_graphics.sh`)

After completing the host bootstrap and `CONFIG_SCHED_CORE=y` kernel steps below (Steps 1–2 of Stage 0), split headless bare-metal data collection from GUI figure rendering cleanly:

1. **On the headless Debian 13 host — capture & analyze only (`B1`–`B8b` × 10 repeats, `B9` × 30 repeats, zero `matplotlib` required):**
   ```bash
   # Preview the exact ordered command sequence without executing:
   ./env/run_full_suite.sh --dry-run

   # Launch the unattended bare-metal captures + statistical synthesis:
   ./env/run_full_suite.sh
   # Equivalent Makefile shortcut:
   make run-suite REPEATS=10
   ```
   - Refuses non-Debian/Trixie hosts, authenticates `sudo -v` once with credential keepalive, logs output under `vms/logs/`, and stops active KVM guests on exit or interrupt.
   - Writes raw captures (`data/raw/local_runs/`) and statistical summaries (`data/processed/`).

2. **On a workstation with a GUI holding the `data/` directory — render all figures & open the HTML report:**
   ```bash
   # Refresh overview plots, render all 8 vector infographics (PDF + SVG), and open figures/report_gallery.html:
   ./env/render_graphics.sh --open
   # Equivalent Makefile shortcut (renders without launching a browser):
   make render-graphics
   ```

---

## Stage 0: Host Provisioning, Build & Offline Sanity Checks

On a freshly installed headless **Debian 13** host:

1. Bootstrap host packages (`uidmap`, QEMU, `debvm`, `make`, `gcc`, `trace-cmd`, `perf`, `pciutils`, and `python3-{numpy,scipy,pandas,sklearn,matplotlib}`), GRUB flags, and `apt-mark hold` locks, then reboot:
   ```bash
   IRQ_AFFINITY="0-5,9-21" ./env/bootstrap_host.sh
   sudo reboot
   ```
2. If `CONFIG_SCHED_CORE` is unset on the running kernel, rebuild `linux-source-6.12` with `CONFIG_SCHED_CORE=y` enabled, reboot into `+deb13-squip-amd64`, verify `CONFIG_SCHED_CORE=y` and `CONFIG_HZ=250`, and refresh `env/manifests/` package locks:
   ```bash
   make host-kernel-sched-core
   sudo reboot
   # After reboot:
   grep -E '^(CONFIG_SCHED_CORE|CONFIG_HZ)=' "/boot/config-$(uname -r)"
   ./env/bootstrap_host.sh
   ```
3. Build local binaries and verify disassembly invariants, sanitizers, reference-dataset analysis, and all unit tests:
   ```bash
   make clean && make
   make check-asm
   make check-sanitizers
   make analyze-secondary
   make lint
   make test
   ```
4. Stabilise CPU frequency (`boost=0`, `performance` governor), confine host housekeeping slices, audit invariants, and build the Debian guest base image (`vms/base_trixie_guest.ext4`):
   ```bash
   make preflight
   make vms-build
   ```

---

## Stage 1: Native CPU Experiments (10-Run Consensus + 30-Repeat Overhead)

Because `make preflight` confines `user.slice` to housekeeping CPUs, launch native runs targeting test CPUs inside `coresched-auditor.slice`. Passing `--repeats 10` writes independent sealed captures to `data/raw/local_runs/<run_id>_r01.._r10` and aggregates consensus statistics and `calibration_summary.json` / `eval.json` into `data/processed/<run_id>/`:

```bash
# Hardware ALU1 saturation knee calibration (CPU 7, N=1..30 imulq x 10 repeats)
sudo systemd-run --quiet --scope --slice=coresched-auditor.slice --same-dir -- \
  setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env -- \
  python3 analysis/experiment_runner.py run-calibration \
    --run-id b1_calibration_n1_30 --samples 1000 --repeats 10 --plot

# Native intra-core co-execution control (CPUs 7 & 23, Unisolated, 10 repeats)
sudo systemd-run --quiet --scope --slice=coresched-auditor.slice --same-dir -- \
  setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env -- \
  python3 analysis/experiment_runner.py run-experiment \
    --run-id b2_native_unisolated --regime native --topology smt \
    --policy unisolated --repeats 10 --window-agg mean --compress-raw \
    --allow-unequal-victim-time

# Native intra-core PR_SCHED_CORE enforcement (CPUs 7 & 23, Distinct Cookies, 10 repeats)
sudo systemd-run --quiet --scope --slice=coresched-auditor.slice --same-dir -- \
  setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env -- \
  python3 analysis/experiment_runner.py run-experiment \
    --run-id b3_native_distinct --regime native --topology smt \
    --policy distinct_cookies --repeats 10 --window-agg mean --compress-raw

# ftrace-free 4-policy perf stat overhead benchmark (30 repeats x 150k samples)
sudo systemd-run --quiet --scope --slice=coresched-auditor.slice --same-dir -- \
  setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env -- \
  python3 analysis/experiment_runner.py run-perf-policies \
    --run-id b9_perf_4policy --repeats 30 --plot
```

---

## Stage 2: KVM/QEMU Cross-VM Experiments (10-Run Consensus)

### 2A. 1-vCPU Intra-Core SMT Runs (`TOPO=smt SMP=1`)

```bash
sudo -v
make vms-start TOPO=smt SMP=1
python3 analysis/experiment_runner.py sync-guests

# KVM 1-vCPU unisolated positive control (10 repeats; expect 10/10 |t| > 4.5, exit 0)
python3 analysis/experiment_runner.py run-experiment \
  --run-id b4_kvm_smt_unisolated --regime kvm --topology smt --smp 1 \
  --policy unisolated --repeats 10 --window-agg mean --compress-raw \
  --allow-unequal-victim-time --with-trace

# Negative check: --scope thread leaves child CPU 0/KVM at 0x0 -> confirms 10/10 cookie & trace violations
python3 analysis/experiment_runner.py run-experiment \
  --run-id b5_kvm_h1_scope_thread --regime kvm --topology smt --smp 1 \
  --policy scope_thread --repeats 10 --window-agg mean --compress-raw \
  --allow-unequal-victim-time --with-trace

# Primary KVM 1-vCPU PR_SCHED_CORE isolation test (10 repeats; Case D forced-idle)
python3 analysis/experiment_runner.py run-experiment \
  --run-id b6_kvm_smt_distinct --regime kvm --topology smt --smp 1 \
  --policy distinct_cookies --repeats 10 --window-agg mean --compress-raw \
  --with-trace --plot

make vms-stop
```

### 2B. 2-vCPU Multi-Thread Isolation (`TOPO=smt SMP=2`)

```bash
sudo -v
make vms-start TOPO=smt SMP=2
python3 analysis/experiment_runner.py sync-guests

python3 analysis/experiment_runner.py run-experiment \
  --run-id b7_kvm_smt_2vcpu --regime kvm --topology smt --smp 2 \
  --policy distinct_cookies --repeats 10 --window-agg mean --compress-raw \
  --with-trace

make vms-stop
```

### 2C. Spatial Negative Controls (`same_l3` and `cross_ccx`)

```bash
make vms-start TOPO=same_l3 SMP=1
python3 analysis/experiment_runner.py sync-guests
python3 analysis/experiment_runner.py run-experiment \
  --run-id b8a_kvm_same_l3 --regime kvm --topology same_l3 --smp 1 \
  --policy unisolated --repeats 10 --window-agg mean --compress-raw
make vms-stop

make vms-start TOPO=cross_ccx SMP=1
python3 analysis/experiment_runner.py sync-guests
python3 analysis/experiment_runner.py run-experiment \
  --run-id b8b_kvm_cross_ccx --regime kvm --topology cross_ccx --smp 1 \
  --policy unisolated --repeats 10 --window-agg mean --compress-raw
make vms-stop
```

---

## Stage 3: Cross-Run Synthesis, Consensus Re-Aggregation & Figures

Note: Under quantized KVM `rdtsc`, `--window-agg mean` prevents quantized step collapse across all runs (`B2`–`B8b`), `--compress-raw` stores `observer_raw.csv.xz` inside each `_r01.._r10` directory, and `--allow-unequal-victim-time` audits unisolated SMT runs (`B2`/`B4`) where reciprocal `ALU1` contention causes sub-percent victim duration shifts. Each consensus `data/processed/<run_id>/` directory holds `eval.json`, `repeats_summary.csv`, and (for traced runs) `overlap_report.json` plus representative `sched_intervals.csv`.

```bash
python3 analysis/contention_analyzer.py meta-summary \
  --secondary-dir data/raw/secondary \
  --out-csv data/processed/secondary_meta_summary.csv \
  --plot figures/secondary_channels.pdf

python3 analysis/contention_analyzer.py compare-runs \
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

# Regenerate consensus dashboard, timeline comparison, and pooled 10-repeat distribution panels:
python3 analysis/infographic_generator.py experiment-dashboard \
  --calibration-json data/processed/b1_calibration_n1_30/calibration_summary.json \
  --overlap-json data/processed/b6_kvm_smt_distinct/overlap_report.json \
  --unisolated-json data/processed/b4_kvm_smt_unisolated/eval.json \
  --isolated-json data/processed/b6_kvm_smt_distinct/eval.json \
  --perf-csv data/raw/local_runs/b9_perf_4policy/perf_policies.csv \
  --out-pdf figures/experiment_dashboard.pdf \
  --out-svg docs/figures/experiment_dashboard.svg

python3 analysis/infographic_generator.py timeline-comparison \
  --broken-intervals data/processed/b5_kvm_h1_scope_thread/sched_intervals.csv \
  --broken-report data/processed/b5_kvm_h1_scope_thread/overlap_report.json \
  --isolated-intervals data/processed/b6_kvm_smt_distinct/sched_intervals.csv \
  --isolated-report data/processed/b6_kvm_smt_distinct/overlap_report.json \
  --out-pdf figures/h1_vs_isolated_timeline.pdf \
  --out-svg docs/figures/h1_vs_isolated_timeline.svg

python3 analysis/infographic_generator.py triangulation-dashboard \
  --secondary-dir data/raw/secondary \
  --div-smt-json data/processed/div_smt_welch_t_results.json \
  --calibration-json data/processed/b1_calibration_n1_30/calibration_summary.json \
  --full-metrics-csv data/processed/experiment_full_metrics.csv \
  --perf-summary-csv data/processed/b9_perf_4policy/perf_summary.csv \
  --out-pdf figures/triangulation_dashboard.pdf \
  --out-svg docs/figures/triangulation_dashboard.svg

python3 analysis/infographic_generator.py matrix-scorecard \
  --full-metrics-csv data/processed/experiment_full_metrics.csv \
  --out-pdf figures/matrix_scorecard.pdf \
  --out-svg docs/figures/matrix_scorecard.svg

python3 analysis/infographic_generator.py perf-mechanism \
  --perf-csv data/raw/local_runs/b9_perf_4policy/perf_policies.csv \
  --perf-summary-csv data/processed/b9_perf_4policy/perf_summary.csv \
  --out-pdf figures/perf_mechanism.pdf \
  --out-svg docs/figures/perf_mechanism.svg

python3 analysis/infographic_generator.py repeat-stability \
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

DIST_ARGS=()
for i in $(seq -w 1 10); do
  DIST_ARGS+=(
    --unisolated-samples "data/raw/local_runs/b4_kvm_smt_unisolated_r${i}/observer_raw.csv.xz"
    --unisolated-labels "data/raw/local_runs/b4_kvm_smt_unisolated_r${i}/victim_labels.csv"
    --isolated-samples "data/raw/local_runs/b6_kvm_smt_distinct_r${i}/observer_raw.csv.xz"
    --isolated-labels "data/raw/local_runs/b6_kvm_smt_distinct_r${i}/victim_labels.csv"
  )
done
python3 analysis/infographic_generator.py distribution-comparison \
  "${DIST_ARGS[@]}" \
  --guard-frac 0.10 --window-agg mean \
  --out-pdf figures/fig_distribution_before_after.pdf \
  --out-svg docs/figures/distribution_before_after.svg

# Offline consensus re-aggregation example (from saved _r01.._r10 JSONs):
AGG_ARGS=()
for i in $(seq -w 1 10); do
  AGG_ARGS+=(
    --eval "data/processed/b6_kvm_smt_distinct_r${i}/eval.json"
    --overlap "data/processed/b6_kvm_smt_distinct_r${i}/overlap_report.json"
  )
done
python3 analysis/contention_analyzer.py aggregate-evals \
  "${AGG_ARGS[@]}" \
  --out-json data/processed/b6_kvm_smt_distinct/eval.json \
  --out-repeats-csv data/processed/b6_kvm_smt_distinct/repeats_summary.csv

# Verify SHA-256 locks, consensus agreement, and equal-time victim invariants across captures:
ls -la data/raw/local_runs/*/manifest.json
grep -E '"agreement_label"|"equal_time_passed"' data/processed/*/eval.json
grep -E '"concurrent_overlap_pct"|"forced_idle_pct"|"total_transitions"|"agreement_label"|"verdict"' \
  data/processed/b6_kvm_smt_distinct/overlap_report.json \
  data/processed/b7_kvm_smt_2vcpu/overlap_report.json
```
