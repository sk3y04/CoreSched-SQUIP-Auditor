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
| **Infographic Generator** | [`analysis/infographic_generator.py`](analysis/infographic_generator.py) | Multi-panel vector PDF/SVG figure renderer + self-contained HTML gallery (`secondary-dashboard`, `experiment-dashboard`, `triangulation-dashboard`, `matrix-scorecard`, `perf-mechanism`, `repeat-stability`, `distribution-panel`, `distribution-comparison`, `timeline-comparison`, `build-gallery`). |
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
│   ├── TECHNICAL_THEORY_AND_EQUATIONS.md # Zen 3 ALU1, objdump -d proof, PR_SCHED_CORE & dudect/MI maths
│   ├── diagrams/                   # Architecture, workflow, and UML diagrams (.drawio)
│   └── figures/                    # Curated vector SVG figures rendered from verified captures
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

# Render multi-panel PDF/SVG figures into figures/:
python3 analysis/infographic_generator.py secondary-dashboard \
  --out-pdf figures/secondary_dashboard.pdf --out-svg figures/secondary_dashboard.svg

python3 analysis/infographic_generator.py experiment-dashboard \
  --calibration-json data/processed/b1_calibration_n1_30/calibration_summary.json \
  --overlap-json data/processed/b6_kvm_smt_distinct/overlap_report.json \
  --unisolated-json data/processed/b4_kvm_smt_unisolated/eval.json \
  --isolated-json data/processed/b6_kvm_smt_distinct/eval.json \
  --perf-csv data/raw/local_runs/b9_perf_4policy/perf_policies.csv \
  --out-pdf figures/experiment_dashboard.pdf --out-svg figures/experiment_dashboard.svg

python3 analysis/infographic_generator.py distribution-comparison \
  --unisolated-samples data/raw/local_runs/b4_kvm_smt_unisolated/observer_raw.csv \
  --unisolated-labels data/raw/local_runs/b4_kvm_smt_unisolated/victim_labels.csv \
  --isolated-samples data/raw/local_runs/b6_kvm_smt_distinct/observer_raw.csv \
  --isolated-labels data/raw/local_runs/b6_kvm_smt_distinct/victim_labels.csv \
  --out-pdf figures/distribution_before_after.pdf --out-svg figures/distribution_before_after.svg

python3 analysis/infographic_generator.py timeline-comparison \
  --broken-intervals data/processed/b5_kvm_h1_scope_thread/sched_intervals.csv \
  --broken-report data/processed/b5_kvm_h1_scope_thread/overlap_report.json \
  --isolated-intervals data/processed/b6_kvm_smt_distinct/sched_intervals.csv \
  --isolated-report data/processed/b6_kvm_smt_distinct/overlap_report.json \
  --out-pdf figures/h1_vs_isolated_timeline.pdf --out-svg docs/figures/h1_vs_isolated_timeline.svg

python3 analysis/infographic_generator.py triangulation-dashboard \
  --secondary-dir data/raw/secondary \
  --div-smt-json data/processed/div_smt_welch_t_results.json \
  --calibration-json data/processed/b1_calibration_n1_30/calibration_summary.json \
  --full-metrics-csv data/processed/experiment_full_metrics.csv \
  --perf-summary-csv data/processed/b9_perf_4policy/perf_summary.csv \
  --out-pdf figures/triangulation_dashboard.pdf --out-svg docs/figures/triangulation_dashboard.svg

python3 analysis/infographic_generator.py matrix-scorecard \
  --full-metrics-csv data/processed/experiment_full_metrics.csv \
  --out-pdf figures/matrix_scorecard.pdf --out-svg docs/figures/matrix_scorecard.svg

python3 analysis/infographic_generator.py perf-mechanism \
  --perf-csv data/raw/local_runs/b9_perf_4policy/perf_policies.csv \
  --perf-summary-csv data/processed/b9_perf_4policy/perf_summary.csv \
  --out-pdf figures/perf_mechanism.pdf --out-svg docs/figures/perf_mechanism.svg

# Multi-repeat consensus stability (for 10-repeat consensus JSONs):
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
  --out-pdf figures/repeat_stability.pdf --out-svg docs/figures/repeat_stability.svg
```

### 4. Bare-Metal Debian 13 KVM Lab Workflow

See [`env/HOST_INSTALL.md`](env/HOST_INSTALL.md) for bare-metal Debian 13 installation, [`env/README.md`](env/README.md) for Lab-as-Code provisioning, and [`docs/DEBIAN_EXECUTION_RUNBOOK.md`](docs/DEBIAN_EXECUTION_RUNBOOK.md) for the step-by-step bare-metal sequence (`bootstrap_host.sh` → `make host-kernel-sched-core` → `make preflight` → `make vms-build` → `analysis/experiment_runner.py`). On an already provisioned headless Debian 13 (`trixie`) host, run the entire 10-repeat capture and statistical analysis unattended, then render and view all 8 infographics + `figures/report_gallery.html` on any GUI machine with `data/`:

```bash
# On headless Debian 13 bare-metal host (captures + data/processed/*, no matplotlib needed):
./env/run_full_suite.sh    # or: make run-suite REPEATS=10 (supports --dry-run)

# On any GUI workstation holding data/:
./env/render_graphics.sh --open
```

### 5. Primary Experimental Data & Reproducibility

Compact processed summaries (`data/processed/`, `91` consensus + per-repeat directories) and per-run SHA-256 provenance files (`data/raw/local_runs/*/manifest.json` and `cookie_audit.json`) are tracked directly in Git, while the multi-hundred-megabyte raw captures (`observer_raw.csv.xz`, `victim_labels.csv`, `trace_report.txt`, `calibration_n1_30.csv`, `perf_policies.csv`, `251` SHA-256-sealed files across `91` runs) are published in the [**v1.1.0 GitHub Release**](https://github.com/sk3y04/CoreSched-SQUIP-Auditor/releases/tag/v1.1.0) (`CoreSched-SQUIP-Auditor-v1.1.0-raw-captures.tar.xz`, 681 MB):

```bash
# Download CoreSched-SQUIP-Auditor-v1.1.0-raw-captures.tar.xz from the v1.1.0 release, verify SHA-256, and extract:
echo "354fe11f42c55da07d7272237c6904acc4167b0c1362bf8413227386ab9e71e9  CoreSched-SQUIP-Auditor-v1.1.0-raw-captures.tar.xz" | sha256sum -c -
tar -C data/raw -xJf CoreSched-SQUIP-Auditor-v1.1.0-raw-captures.tar.xz
```

---

## Key Empirical Results

Primary bare-metal experiments (**B1–B9**) were executed across **10 independent repeats** (`B1–B8b`, `1,000` trials/samples per repeat) and **30 repeats per policy** (`B9`) on an **AMD Ryzen Threadripper PRO 5955WX** (AMD Zen 3, `16C/32T`) host running headless Debian 13 (`trixie`, Linux 6.12 LTS with `CONFIG_SCHED_CORE=y`, `CONFIG_HZ=250`) and KVM/QEMU (`boost=0`, `performance` governor).

![Bare-Metal Zen 3 Verification Summary](docs/figures/experiment_dashboard.svg)

### Hardware `ALU1` Calibration (`B1`)

Single-thread `squip_probe` sweep (`N = 1..30` dependent `imulq` instructions, `1,000` samples per `N` across `10` independent repeats, [`calibration_summary.json`](data/processed/b1_calibration_n1_30/calibration_summary.json)) reproduces the Zen 3 `ALU1` scheduler-queue stall knee at **`N = 23`** (`10/10` unanimous), where `median_aperf` jumps from `28.0` cycles (`N = 22`) to `119.0` cycles (`N = 23`, `+91.0` cycles), matching Gast et al. (2023).

### Leakage & Temporal Isolation Matrix (`B2–B8b`, 10-Repeat Consensus)

Values report cross-run medians with `[min–max]` ranges across `10` independent repeats per experiment; full per-run and consensus outputs reside in [`experiment_summary.md`](data/processed/experiment_summary.md) and [`experiment_full_metrics.csv`](data/processed/experiment_full_metrics.csv):

| Experiment / Policy | Mode / Verdict | Overlap % (`Case D`) | `max \|t\|` (`dudect`) | Held-Out Bal. Acc / Null 95% CI | $I_{\text{corr}}(X;Y)$ (bits) |
| --- | --- | :---: | :---: | :---: | :---: |
| **B2 Native Unisolated** | `unisolated` (`POSITIVE_CONTROL_CONFIRMED` 10/10) | — | `2324.7766` `[1400.2285–3634.5054]` | `1.0000` `[1.0000–1.0000]` / `[0.4578, 0.5438]` ($p=0.000999$) | `0.940790` `[0.922968–0.965836]` (MM `0.021640`) |
| **B3 Native PR_SCHED_CORE** | `isolated` (`ISOLATION_VERIFIED` 10/10) | — | `1.7697` `[1.4972–2.2965]` | `0.5027` `[0.4550–0.5327]` / `[0.4576, 0.5427]` ($p=0.484016$) | `0.000000` `[0.000000–0.007193]` (MM `0.017959`) |
| **B4 KVM Unisolated** | `unisolated` (`POSITIVE_CONTROL_CONFIRMED` 10/10) | 98.6933% `[98.6827–98.7048%]` (`54` `[48–64]` Case D) | `202.0998` `[181.6263–256.3082]` | `0.9979` `[0.9940–1.0000]` / `[0.4560, 0.5422]` ($p=0.000999$) | `0.935389` `[0.899621–0.965059]` (MM `0.021640`) |
| **B5 KVM H1 (--scope thread)** | `unisolated` (`POSITIVE_CONTROL_CONFIRMED` 10/10) | 98.7010% `[98.6160–98.7582%]` (`52` `[48–74]` Case D) | `202.4684` `[175.5696–228.1208]` | `0.9970` `[0.9920–1.0000]` / `[0.4559, 0.5447]` ($p=0.000999$) | `0.916541` `[0.891229–0.952186]` (MM `0.021640`) |
| **B6 KVM PR_SCHED_CORE** | `isolated` (`ISOLATION_VERIFIED` 10/10) | 0.0005% `[0.0004–0.0005%]` (`4926` `[4773–4968]` Case D) | `2.0078` `[1.6704–3.0023]` | `0.5152` `[0.4721–0.5624]` / `[0.4595, 0.5410]` ($p=0.282218$) | `0.000131` `[0.000000–0.004055]` (MM `0.021727`) |
| **B7 KVM 2-vCPU** | `isolated` (`ISOLATION_VERIFIED` 10/10) | 0.0009% `[0.0008–0.0010%]` (`4990` `[4930–5040]` Case D) | `1.6418` `[1.1771–2.3898]` | `0.4922` `[0.4542–0.5150]` / `[0.4585, 0.5399]` ($p=0.684316$) | `0.000000` `[0.000000–0.018728]` (MM `0.021771`) |
| **B8a KVM Same-L3** | `control` (`ISOLATION_VERIFIED` 10/10) | — | `1.6659` `[1.1816–2.5121]` | `0.5016` `[0.4760–0.5467]` / `[0.4568, 0.5405]` ($p=0.500999$) | `0.000000` `[0.000000–0.009093]` (MM `0.021640`) |
| **B8b KVM Cross-CCX** | `control` (`ISOLATION_VERIFIED` 10/10) | — | `1.7327` `[1.2265–2.1283]` | `0.5056` `[0.4560–0.5222]` / `[0.4615, 0.5385]` ($p=0.432567$) | `0.000000` `[0.000000–0.013141]` (MM `0.021640`) |

![Full B2–B8b Empirical Verification Matrix](docs/figures/matrix_scorecard.svg)

![Cross-Repeat Consensus Stability Across 10 Independent Runs](docs/figures/repeat_stability.svg)

![H1 Scope-Failure Control vs. Enforced Thread-Group Core Scheduling](docs/figures/h1_vs_isolated_timeline.svg)

![Before vs. After Linux Core Scheduling Timing Distributions](docs/figures/distribution_before_after.svg)

### Forced-Idle Performance Overhead (`B9`)

Ftrace-free `perf stat` sweep (`30` repeats per policy, `2` threads on `32` logical CPUs, `light_load_regime = true`, [`perf_summary.csv`](data/processed/b9_perf_4policy/perf_summary.csv)):

| Policy | Median Duration (ms) | Overhead vs. Baseline | Median IPC | CPU Utilization Ratio |
| --- | :---: | :---: | :---: | :---: |
| `baseline_cookie0` | `790.19` | `0.00%` | `1.03` | `0.9987` |
| `same_cookie` | `790.60` | `+0.05%` | `1.03` | `0.9986` |
| `distinct_cookies` | `820.79` | `+3.87%` | `2.04` | `0.4867` |
| `different_core` | `399.67` | `-49.42%` | `2.04` | `0.9978` |

![B9 Forced-Idle Microarchitectural Mechanism](docs/figures/perf_mechanism.svg)

### Reference Literature & Mitigation Synthesis

Reproducible evaluation of the SHA-256-verified reference datasets in [`data/raw/secondary/`](data/raw/secondary/README.md) ([`secondary_meta_summary.csv`](data/processed/secondary_meta_summary.csv) and [`div_smt_welch_t_results.json`](data/processed/div_smt_welch_t_results.json)) confirms single-trace `DIV-SMT` leakage (`max |t| = 22.71`, held-out balanced accuracy `63.94%` vs. 1,000-permutation null 95% CI `[48.78%, 51.14%]`) alongside published cross-VM SQUIP, residual IPI, and core-scheduling overhead bounds:

![Reference Microarchitectural Threat & Mitigation Synthesis](docs/figures/secondary_dashboard.svg)

![Primary Bare-Metal vs. Reference Literature Triangulation](docs/figures/triangulation_dashboard.svg)

### Measurement & Provenance Notes

- **Window aggregation:** Both raw capture manifests (`manifest.json`) and consensus evaluations (`eval.json`) across `B2–B8b` (`10` repeats each) use `--window-agg mean` to avoid discrete-step collapse under 40-cycle quantized KVM `rdtsc`.
- **Victim equal-time audit:** `victim_equal_time_check` passes (`10/10`) across all `B2–B8b` repeats (`80/80` child runs), with class median trial duration differences of `0.0038%–0.0192%` (well below the `0.5%` practical equivalence bound; unisolated/H1 positive controls `B2`, `B4`, and `B5` retain `--allow-unequal-victim-time`).
- **Thread-group vs. thread scope (`H1`) & forced-idle corroboration:** Across all `10/10` `B5` (`--scope thread`) repeats, `coresched_ctl` exited `1` and flagged `6` unprotected `0x0` threads per repeat (both `CPU 0/KVM` vCPU threads plus `call_rcu` and `kvm-nx-lpage-re` helpers). Conversely, `B6` and `B7` (`10/10` `cookie_audit.json` pass, zero `0x0` threads) exhibit `2,444` (`B6`) and `2,454` (`B7`) median runnable `R ==> swapper` preemptions vs. `0` in `B4`/`B5` (`forced_idle ≈ 99.95%`, `median_slice_ms = 3.9904 ms` at `CONFIG_HZ=250` using the `4.000 GHz` invariant TSC from `environment_audit.json`).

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
- [`docs/diagrams/architecture.drawio`](docs/diagrams/architecture.drawio) — System and AMD Zen 3 hardware topology architecture.
- [`docs/diagrams/activity_workflow.drawio`](docs/diagrams/activity_workflow.drawio) — Fail-closed experimental and auditing activity workflow.
- [`docs/diagrams/use_case_and_sequence.drawio`](docs/diagrams/use_case_and_sequence.drawio) — UML use-case and end-to-end execution sequence diagrams.
- [`env/HOST_INSTALL.md`](env/HOST_INSTALL.md) — Clean bare-metal Debian 13 (`trixie`) UEFI + 0 GB swap installation guide (`debootstrap` and `netinst.iso`).
- [`env/README.md`](env/README.md) — Lab-as-Code provisioning rationale, CPU topology mapping, and host verification commands.
- [`data/raw/secondary/README.md`](data/raw/secondary/README.md) — Provenance and SHA-256 verification details for included open-access reference datasets.

## License

Released under the [MIT License](LICENSE).
