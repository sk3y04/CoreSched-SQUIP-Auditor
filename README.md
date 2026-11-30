# CoreSched-SQUIP-Auditor

**CoreSched-SQUIP-Auditor** is an open-source systems-security verification suite for auditing whether Linux Core Scheduling (`PR_SCHED_CORE`) eliminates microarchitectural statistical distinguishability of AMD Zen 3 ALU1 scheduler-queue contention (**SQUIP**, `CVE-2021-46778` / `AMD-SB-1039`) across co-located KVM/QEMU virtual machines, and for measuring the resulting forced-idle performance trade-off.

It combines deterministic Lab-as-Code host/VM provisioning, C11 trust-cookie enforcement and `rdpru`/`rdtsc` microarchitectural probing, `x86-tsc` kernel `sched_switch` overlap verification, and a statistical leakage engine (`dudect` Welch's $t$-test, held-out classification, permutation confidence intervals, and bias-corrected mutual information).

---

## Architecture & Repository Layout

| Component | Artefacts | Responsibility |
| --- | --- | --- |
| **Lab-as-Code (`env/`)** | [`Makefile`](Makefile), [`env/lab.toml`](env/lab.toml), [`env/bootstrap_host.sh`](env/bootstrap_host.sh), [`env/build_sched_core_kernel.sh`](env/build_sched_core_kernel.sh), [`env/labctl.py`](env/labctl.py) | Reproducible headless Debian 13 (`trixie`) host/QEMU provisioning, cgroup v2 slice confinement, `CONFIG_SCHED_CORE=y` kernel build helper, and direct `qemu-system-x86_64` vCPU pinning. |
| **CoreSched Controller** | [`src/coresched_ctl.c`](src/coresched_ctl.c) | Enforces `PR_SCHED_CORE_SCOPE_THREAD_GROUP` across every `/proc/<PID>/task/<TID>`, audits `PR_SCHED_CORE_GET`, detects `0x0` vCPU cookie leaks, and outputs `cookie_audit.json`. |
| **Trace Overlap Verifier** | [`analysis/trace_overlap_verifier.py`](analysis/trace_overlap_verifier.py) | Reconstructs `x86-tsc` `sched_switch` `[t_in, t_out]` execution intervals on sibling logical CPUs, detects Case D `swapper` forced-idle transitions, and outputs `overlap_report.json`. |
| **Statistical Analyzer** | [`analysis/contention_analyzer.py`](analysis/contention_analyzer.py) | Streaming `.csv`/`.csv.gz`/`.csv.xz` statistical engine (`dudect` Welch's $t$, KS $D$, Mann–Whitney $U$, Cohen's $d$, ROC-AUC, 1,000-permutation CI, $I_{\text{corr}}$, `victim_equal_time_check`) + vector PDF plotting. |
| **Probe, Victim & PTP** | [`src/squip_probe.c`](src/squip_probe.c), [`src/victim_workload.c`](src/victim_workload.c), [`src/ptp_sync.c`](src/ptp_sync.c) | Unprivileged `sqrtsd` + $N \in \{1..30\}$ `imulq` + `rdpru`/`rdtsc` probe (`objdump -d` verified), `/dev/urandom`-randomised equal-time binary victim, and `/dev/ptp0` KVM clock synchroniser. |
| **Experiment Runner** | [`analysis/experiment_runner.py`](analysis/experiment_runner.py) | End-to-end native and KVM/QEMU experiment orchestrator (`sync-guests`, `run-calibration`, `run-experiment`, `run-perf-policies`, `plan-suite`, `seal-run`). |

```text
CoreSched-SQUIP-Auditor/
├── LICENSE                         # MIT License
├── Makefile                        # Build, lint, test, check-asm, check-sanitizers & lab targets
├── env/                            # Headless Debian 13 Lab-as-Code, template config & kernel builder
├── src/                            # C11 tools: coresched_ctl.c, squip_probe.c, victim_workload.c, ptp_sync.c
├── analysis/                       # Python statistical engine, trace overlap verifier & experiment runner
├── data/
│   ├── processed/                  # Reproducible JSON/CSV/Markdown empirical summaries
│   └── raw/
│       ├── local_runs/             # Per-run SHA-256 manifest.json & cookie_audit.json (raw archive in Releases)
│       └── secondary/              # Public reference benchmark CSVs + SHA-256 manifest.json
├── docs/
│   ├── DEBIAN_EXECUTION_RUNBOOK.md # Ordered bare-metal Debian 13 KVM execution runbook
│   └── TECHNICAL_THEORY_AND_EQUATIONS.md # Zen 3 ALU1, objdump -d proof, PR_SCHED_CORE & dudect/MI maths
└── tests/                          # Offline unit, negative-fixture, disassembly, and hygiene suites
```

---

## Prerequisites

- **Build & Offline Verification (any modern Linux host):**
  - `gcc` ($\ge 11$), `binutils` (`objdump`), GNU `make`, Python 3 ($\ge 3.11$)
  - Optional scientific Python stack for full statistical & plotting suites: `python3-numpy`, `python3-scipy`, `python3-pandas`, `python3-sklearn`, `python3-matplotlib`
- **Live Contention & KVM Isolation Runs:**
  - Bare-metal x86-64 host with **AMD Zen 3** (or compatible SMT CPU) and hardware virtualization (`/dev/kvm`)
  - Headless **Debian 13 ("Trixie")** on Linux $\ge 5.14$ (6.12 LTS recommended) with `CONFIG_SCHED_CORE=y` enabled
  - `qemu-system-x86`, `debvm`, `mmdebstrap`, `uidmap`, `trace-cmd`, `linux-perf`, `linux-cpupower`

---

## Quick Start (Build & Offline Verification)

Clone the repository and run the full offline build, disassembly, sanitizer, reference-analysis, and test suite without root privileges or Zen 3 hardware:

```bash
make clean && make
make check-asm
make check-sanitizers
make analyze-secondary
make lint
make test
```

> [!NOTE]
> `env/labctl.py`, `analysis/trace_overlap_verifier.py`, and `analysis/experiment_runner.py` run purely on the Python 3 standard library. `analysis/contention_analyzer.py` uses `numpy`, `scipy`, `pandas`, `scikit-learn`, and `matplotlib`. On hosts without those scientific libraries, `make test` runs all C/system/trace/runner/hygiene checks and skips the scientific-stack unit tests.

---

## Configuration (`env/lab.toml`)

Before running bare-metal host provisioning or VM pinning, inspect your CPU topology with `lscpu -e` and adjust [`env/lab.toml`](env/lab.toml) to match your machine:

- `[cpu]`: Set `victim_primary`, `observer_presets` (`smt`, `same_l3`, `cross_ccx`), `housekeeping_cpus`, `expected_smt_siblings`, and `l3_same_domain_cpus`.
- `[grub]`: Keep `required_cmdline_tokens` (`amd_pstate=disable`, `irqaffinity=...`) aligned with your housekeeping CPU mask (`forbidden_cmdline_tokens = ["isolcpus="]`).
- When bootstrapping the host with [`env/bootstrap_host.sh`](env/bootstrap_host.sh), override the default IRQ affinity mask via `IRQ_AFFINITY`:
  ```bash
  IRQ_AFFINITY="0-5,9-21" ./env/bootstrap_host.sh
  ```

---

## Usage Examples

### 1. Enforce and Audit `PR_SCHED_CORE` (`bin/coresched_ctl`)

Verify thread-group vs. single-thread cookie scope against any multi-threaded KVM/QEMU or test process:

```bash
# Partial thread tagging (--scope thread) leaves child vCPU/worker threads at 0x0 -> exits 1:
sudo ./bin/coresched_ctl isolate --victim <VICTIM_PID> --observer <OBSERVER_PID> --scope thread --out cookie_audit_broken.json

# Full thread-group isolation (PR_SCHED_CORE_SCOPE_THREAD_GROUP) -> exits 0:
sudo ./bin/coresched_ctl isolate --victim <VICTIM_PID> --observer <OBSERVER_PID> --scope thread-group --out cookie_audit.json
```

### 2. Verify `x86-tsc` Forced-Idle Overlap

```bash
python3 analysis/trace_overlap_verifier.py \
  --trace data/raw/local_runs/<run_id>/trace_report.txt \
  --victim-pids <TID_V> --observer-pids <TID_O> \
  --env-audit env/manifests/environment_audit.json \
  --intervals-csv data/processed/<run_id>/sched_intervals.csv \
  --report-json data/processed/<run_id>/overlap_report.json \
  --plot figures/forced_idle_overlap.pdf
```

### 3. Run Statistical Leakage & Overhead Analysis

```bash
# Analyze a paired observer/victim run (--window-agg mean recommended for quantized KVM rdtsc):
python3 analysis/contention_analyzer.py analyze-run \
  --samples-csv data/raw/local_runs/<run_id>/observer_raw.csv \
  --labels-csv data/raw/local_runs/<run_id>/victim_labels.csv \
  --mode isolated \
  --guard-frac 0.10 \
  --window-agg mean \
  --permutations 1000 \
  --out-json data/processed/<run_id>/eval.json \
  --plot figures/dudect_welch.pdf

# Evaluate the reference secondary dataset (divide-and-surrender 10k sample):
make analyze-secondary
```

### 4. Bare-Metal Debian 13 KVM Lab Workflow

See [`env/HOST_INSTALL.md`](env/HOST_INSTALL.md) for bare-metal Debian 13 installation, [`env/README.md`](env/README.md) for Lab-as-Code provisioning, and [`docs/DEBIAN_EXECUTION_RUNBOOK.md`](docs/DEBIAN_EXECUTION_RUNBOOK.md) for the step-by-step bare-metal sequence (`bootstrap_host.sh` → `make host-kernel-sched-core` → `make preflight` → `make vms-build` → `analysis/experiment_runner.py`).

### 5. Primary Experimental Data & Reproducibility

Compact processed summaries (`data/processed/`) and per-run SHA-256 provenance files (`data/raw/local_runs/*/manifest.json` and `cookie_audit.json`) are tracked directly in Git, while multi-hundred-megabyte raw captures (`observer_raw.csv`, `victim_labels.csv`, `trace_report.txt`) are published in the [**v1.0.0 GitHub Release**](https://github.com/sk3y04/CoreSched-SQUIP-Auditor/releases/tag/v1.0.0) (`CoreSched-SQUIP-Auditor-raw-captures.tar.xz`, 68 MB):

```bash
# Download CoreSched-SQUIP-Auditor-raw-captures.tar.xz from the v1.0.0 release, verify SHA-256, and extract:
echo "d17da125eee3c4536d9409b9015038cf2acfc4cfe95b7f7903777a86b497c471  CoreSched-SQUIP-Auditor-raw-captures.tar.xz" | sha256sum -c -
tar -C data/raw -xJf CoreSched-SQUIP-Auditor-raw-captures.tar.xz
```

---

## 3-State Fail-Closed Exit Contract

Auditors never mistake a broken or inconclusive measurement for verified isolation:

| Exit Code | Meaning | Trigger Conditions |
| :---: | --- | --- |
| **`0`** | **Verified Pass** | `coresched_ctl`: distinct non-zero cookies across every thread; `trace_overlap_verifier`: overlap $\le 0.5\%$ and Case D `swapper` transitions confirmed; `contention_analyzer`: expected outcome ($\|t\| > 4.5$ in `unisolated` positive control, or $\|t\| \le 4.5$ in `isolated`/`control`). |
| **`1`** | **Isolation Failure** | Any vCPU/helper thread at `0x0`, shared domain cookie ($A = B$), sustained concurrent overlap ($> 0.5\%$), or statistically significant leakage ($\|t\| > 4.5$) under `PR_SCHED_CORE`. |
| **`2`** | **Inconclusive / Cannot Tell** | Invalid PID/CLI flags, dead process, `EPERM`/`ENOSYS`/`EINVAL`, missing `rdpru` CPUID flag, empty/malformed trace, unequal victim trial durations, insufficient trials, or failed positive control ($\|t\| \le 4.5$ in `unisolated` mode). |

---

## Known Residual Boundaries of `PR_SCHED_CORE`

Linux Core Scheduling prevents simultaneous SMT execution of untrusted tasks in user/guest space, but four documented architectural boundaries remain outside its scope:

1. **Kernel-mode, IRQ, and `VMEXIT` paths:** Privilege-boundary transitions, softirqs, and brief reschedule-IPI delivery windows on SMT siblings.
2. **Cross-core IPI channels:** Hardware or virtualised inter-processor interrupt timing channels across distinct physical cores.
3. **Same-core `EEVDF` wakeup preemption:** Same-core userspace preemption amplification when `NO_WAKEUP_PREEMPTION` is not configured.
4. **Single-threaded port contention:** Intra-thread out-of-order execution-port contention without SMT.

---

## Documentation

- [`docs/TECHNICAL_THEORY_AND_EQUATIONS.md`](docs/TECHNICAL_THEORY_AND_EQUATIONS.md) — AMD Zen 3 `ALU1` mechanics, `objdump -d` disassembly proof, `PR_SCHED_CORE_SCOPE_THREAD_GROUP` internals, `x86-tsc` sweep-line equations, `dudect` Welch's $t$, ROC-AUC, and bias-corrected mutual information.
- [`docs/DEBIAN_EXECUTION_RUNBOOK.md`](docs/DEBIAN_EXECUTION_RUNBOOK.md) — Ordered bare-metal Debian 13 provisioning, calibration, KVM isolation runs, and cross-run synthesis commands.
- [`env/HOST_INSTALL.md`](env/HOST_INSTALL.md) — Clean bare-metal Debian 13 (`trixie`) UEFI + 0 GB swap installation guide (`debootstrap` and `netinst.iso`).
- [`env/README.md`](env/README.md) — Lab-as-Code provisioning rationale, CPU topology mapping, and host verification commands.
- [`data/raw/secondary/README.md`](data/raw/secondary/README.md) — Provenance and SHA-256 verification details for included open-access reference datasets.

## License

Released under the [MIT License](LICENSE).
