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
  --run-id b5_kvm_scope_thread --regime kvm --topology smt --smp 1 \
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


---
