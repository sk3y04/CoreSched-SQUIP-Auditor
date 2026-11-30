# Bare-Metal Debian 13 Execution Runbook

This runbook documents the ordered execution sequence for native and KVM/QEMU measurements on a bare-metal headless **Debian 13 ("Trixie", Linux 6.12 LTS)** host configured via [`env/lab.toml`](../env/lab.toml).

> [!IMPORTANT]
> **Execution Notes:** Run native CPU-pinned commands inside `coresched-auditor.slice` after `make preflight` so they are not constrained to housekeeping CPUs, and treat generated files under `data/raw/local_runs/` as append-only captures. You can print this sequence at any time via `python3 analysis/experiment_runner.py plan-suite`.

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

## Stage 1: Native CPU Experiments

Because `make preflight` confines `user.slice` to housekeeping CPUs, launch native runs targeting test CPUs inside `coresched-auditor.slice`:

```bash
# Hardware ALU1 saturation knee calibration (CPU 7, N=1..30 imulq)
sudo systemd-run --quiet --scope --slice=coresched-auditor.slice --same-dir -- \
  setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env -- \
  python3 analysis/experiment_runner.py run-calibration \
    --run-id b1_calibration_n1_30 --samples 1000 --plot

# Native intra-core co-execution control (CPUs 7 & 23, Unisolated)
sudo systemd-run --quiet --scope --slice=coresched-auditor.slice --same-dir -- \
  setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env -- \
  python3 analysis/experiment_runner.py run-experiment \
    --run-id b2_native_unisolated --regime native --topology smt --policy unisolated

# Native intra-core PR_SCHED_CORE enforcement (CPUs 7 & 23, Distinct Cookies)
sudo systemd-run --quiet --scope --slice=coresched-auditor.slice --same-dir -- \
  setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env -- \
  python3 analysis/experiment_runner.py run-experiment \
    --run-id b3_native_distinct --regime native --topology smt --policy distinct_cookies

# ftrace-free 4-policy perf stat overhead benchmark (30 repeats x 150k samples)
sudo systemd-run --quiet --scope --slice=coresched-auditor.slice --same-dir -- \
  setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env -- \
  python3 analysis/experiment_runner.py run-perf-policies \
    --run-id b9_perf_4policy --repeats 30 --plot
```

---

## Stage 2: KVM/QEMU Cross-VM Experiments

### 2A. 1-vCPU Intra-Core SMT Runs (`TOPO=smt SMP=1`)

```bash
sudo -v
make vms-start TOPO=smt SMP=1
python3 analysis/experiment_runner.py sync-guests

# KVM 1-vCPU unisolated positive control (expect |t| > 4.5, exit 0)
python3 analysis/experiment_runner.py run-experiment \
  --run-id b4_kvm_smt_unisolated --regime kvm --topology smt --smp 1 \
  --policy unisolated --with-trace

# Negative check: --scope thread leaves child CPU 0/KVM at 0x0 -> confirms cookie & trace violations
python3 analysis/experiment_runner.py run-experiment \
  --run-id b5_kvm_h1_scope_thread --regime kvm --topology smt --smp 1 \
  --policy scope_thread --with-trace

# Primary KVM 1-vCPU PR_SCHED_CORE isolation test (Case D forced-idle)
python3 analysis/experiment_runner.py run-experiment \
  --run-id b6_kvm_smt_distinct --regime kvm --topology smt --smp 1 \
  --policy distinct_cookies --with-trace --plot

make vms-stop
```

### 2B. 2-vCPU Multi-Thread Isolation (`TOPO=smt SMP=2`)

```bash
sudo -v
make vms-start TOPO=smt SMP=2
python3 analysis/experiment_runner.py sync-guests

python3 analysis/experiment_runner.py run-experiment \
  --run-id b7_kvm_smt_2vcpu --regime kvm --topology smt --smp 2 \
  --policy distinct_cookies --with-trace

make vms-stop
```

### 2C. Spatial Negative Controls (`same_l3` and `cross_ccx`)

```bash
make vms-start TOPO=same_l3 SMP=1
python3 analysis/experiment_runner.py sync-guests
python3 analysis/experiment_runner.py run-experiment \
  --run-id b8a_kvm_same_l3 --regime kvm --topology same_l3 --smp 1 \
  --policy unisolated
make vms-stop

make vms-start TOPO=cross_ccx SMP=1
python3 analysis/experiment_runner.py sync-guests
python3 analysis/experiment_runner.py run-experiment \
  --run-id b8b_kvm_cross_ccx --regime kvm --topology cross_ccx --smp 1 \
  --policy unisolated
make vms-stop
```

---

## Stage 3: Cross-Run Synthesis & Post-Run Audit

Note: Under quantized KVM `rdtsc`, pass `--window-agg mean` when re-running `contention_analyzer.py analyze-run` if per-trial medians collapse to identical discrete steps, and pass `--allow-unequal-victim-time` when auditing unisolated SMT runs (`B2`/`B4`) where reciprocal `ALU1` contention causes sub-percent victim duration shifts.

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

# Verify SHA-256 locks and equal-time victim invariants across captures:
ls -la data/raw/local_runs/*/manifest.json
grep -E '"scientific_stack"|"equal_time_passed"' data/processed/*/eval.json
grep -E '"concurrent_overlap_pct"|"forced_idle_pct"|"total_transitions"|"verdict"' \
  data/processed/b6_kvm_smt_distinct/overlap_report.json \
  data/processed/b7_kvm_smt_2vcpu/overlap_report.json
```
