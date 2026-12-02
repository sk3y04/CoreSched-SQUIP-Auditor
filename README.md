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

Compact processed summaries (`data/processed/`) and per-run SHA-256 provenance files (`data/raw/local_runs/*/manifest.json` and `cookie_audit.json`) are tracked directly in Git, while multi-hundred-megabyte raw captures (`observer_raw.csv`, `victim_labels.csv`, `trace_report.txt`) are published in the [**v1.0.0 GitHub Release**](https://github.com/sk3y04/CoreSched-SQUIP-Auditor/releases/tag/v1.0.0) (`CoreSched-SQUIP-Auditor-raw-captures.tar.xz`, 68 MB):

```bash
# Download CoreSched-SQUIP-Auditor-raw-captures.tar.xz from the v1.0.0 release, verify SHA-256, and extract:
echo "d17da125eee3c4536d9409b9015038cf2acfc4cfe95b7f7903777a86b497c471  CoreSched-SQUIP-Auditor-raw-captures.tar.xz" | sha256sum -c -
tar -C data/raw -xJf CoreSched-SQUIP-Auditor-raw-captures.tar.xz
```

---

## Key Empirical Results

Primary bare-metal experiments (**B1–B9**) were executed on an **AMD Ryzen Threadripper PRO 5955WX** (AMD Zen 3, `16C/32T`) host running headless Debian 13 (`trixie`, Linux 6.12 LTS with `CONFIG_SCHED_CORE=y`, `CONFIG_HZ=250`) and KVM/QEMU (`boost=0`, `performance` governor).

![Bare-Metal Zen 3 Verification Summary](docs/figures/experiment_dashboard.svg)

### Hardware `ALU1` Calibration (`B1`)

Single-thread `squip_probe` sweep (`N = 1..30` dependent `imulq` instructions, `1,000` samples per `N`, [`calibration_summary.json`](data/processed/b1_calibration_n1_30/calibration_summary.json)) reproduces the Zen 3 `ALU1` scheduler-queue stall knee at **`N = 23`**, where `median_aperf` jumps from `28.0` cycles (`N = 22`) to `119.0` cycles (`N = 23`, `+91.0` cycles), matching Gast et al. (2023).

### Leakage & Temporal Isolation Matrix (`B2–B8b`)

Full per-run outputs reside in [`experiment_summary.md`](data/processed/experiment_summary.md) and [`experiment_full_metrics.csv`](data/processed/experiment_full_metrics.csv):

| Experiment / Policy | Mode / Verdict | Overlap % (`Case D`) | `max |t|` (`dudect`) | Held-Out Bal. Acc / Null 95% CI | $I_{\text{corr}}(X;Y)$ (bits) |
| --- | --- | :---: | :---: | :---: | :---: |
| **B2 Native Unisolated** | `unisolated` (`POSITIVE_CONTROL_CONFIRMED`) | — | `2307.6212` | `1.0000` / `[0.4559, 0.5439]` ($p=0.000999$) | `0.938381` (MM `0.021640`) |
| **B3 Native PR_SCHED_CORE** | `isolated` (`ISOLATION_VERIFIED`) | — | `1.4852` | `0.4708` / `[0.4628, 0.5391]` ($p=0.952048$) | `0.004188` (MM `0.017382`) |
| **B4 KVM Unisolated** | `unisolated` (`POSITIVE_CONTROL_CONFIRMED`) | 98.7409% (`50` Case D) | `168.4307` | `0.9960` / `[0.4600, 0.5440]` ($p=0.000999$) | `0.943018` (MM `0.021640`) |
| **B5 KVM H1 (--scope thread)** | `unisolated` (`POSITIVE_CONTROL_CONFIRMED`) | 98.7998% (`54` Case D) | `173.2130` | `0.9960` / `[0.4560, 0.5440]` ($p=0.000999$) | `0.935031` (MM `0.021640`) |
| **B6 KVM PR_SCHED_CORE** | `isolated` (`ISOLATION_VERIFIED`) | 0.0005% (`4952` Case D) | `1.4915` | `0.5137` / `[0.4615, 0.5377]` ($p=0.274725$) | `0.001652` (MM `0.021684`) |
| **B7 KVM 2-vCPU** | `isolated` (`ISOLATION_VERIFIED`) | 0.0008% (`4958` Case D) | `1.0710` | `0.4773` / `[0.4693, 0.5339]` ($p=0.930070$) | `0.000000` (MM `0.021815`) |
| **B8a KVM Same-L3** | `control` (`ISOLATION_VERIFIED`) | — | `2.1290` | `0.4837` / `[0.4557, 0.5438]` ($p=0.810190$) | `0.009024` (MM `0.021640`) |
| **B8b KVM Cross-CCX** | `control` (`ISOLATION_VERIFIED`) | — | `1.2107` | `0.4651` / `[0.4611, 0.5372]` ($p=0.975025$) | `0.011959` (MM `0.021640`) |

![Full B2–B8b Empirical Verification Matrix](docs/figures/matrix_scorecard.svg)

![H1 Scope-Failure Control vs. Enforced Thread-Group Core Scheduling](docs/figures/h1_vs_isolated_timeline.svg)

![Before vs. After Linux Core Scheduling Timing Distributions](docs/figures/distribution_before_after.svg)

### Forced-Idle Performance Overhead (`B9`)

Ftrace-free `perf stat` sweep (`30` repeats per policy, `2` threads on `32` logical CPUs, `light_load_regime = true`, [`perf_summary.csv`](data/processed/b9_perf_4policy/perf_summary.csv)):

| Policy | Median Duration (ms) | Overhead vs. Baseline | Median IPC | CPU Utilization Ratio |
| --- | :---: | :---: | :---: | :---: |
| `baseline_cookie0` | `790.63` | `0.00%` | `1.03` | `0.9984` |
| `same_cookie` | `791.06` | `+0.06%` | `1.03` | `0.9981` |
| `distinct_cookies` | `820.94` | `+3.83%` | `2.04` | `0.4867` |
| `different_core` | `399.55` | `-49.46%` | `2.04` | `0.9977` |

![B9 Forced-Idle Microarchitectural Mechanism](docs/figures/perf_mechanism.svg)

### Reference Literature & Mitigation Synthesis

Reproducible evaluation of the SHA-256-verified reference datasets in [`data/raw/secondary/`](data/raw/secondary/README.md) ([`secondary_meta_summary.csv`](data/processed/secondary_meta_summary.csv) and [`div_smt_welch_t_results.json`](data/processed/div_smt_welch_t_results.json)) confirms single-trace `DIV-SMT` leakage (`max |t| = 22.71`, held-out balanced accuracy `63.94%` vs. 1,000-permutation null 95% CI `[48.78%, 51.14%]`) alongside published cross-VM SQUIP, residual IPI, and core-scheduling overhead bounds:

![Reference Microarchitectural Threat & Mitigation Synthesis](docs/figures/secondary_dashboard.svg)

![Primary Bare-Metal vs. Reference Literature Triangulation](docs/figures/triangulation_dashboard.svg)

### Measurement & Provenance Notes

- **Window aggregation:** Final `eval.json` files were evaluated with `--window-agg mean` (whereas raw capture `manifest.json` records the runner's default `median`) to avoid discrete-step collapse under quantized KVM `rdtsc`.
- **Victim equal-time audit:** `victim_equal_time_check` passes (`|t| <= 4.5`) across all isolated and spatial control runs (`B3`, `B6`, `B7`, `B8a`, `B8b`) as well as `B5`. In unisolated `B2` and `B4`, small `1.4–2.7 µs` (`~0.03–0.06%`) median shifts arise from reciprocal `ALU1` contention during SMT co-execution and were audited with `--allow-unequal-victim-time`.
- **Forced-idle corroboration:** Where `/proc/<tid>/sched` `core_forceidle_sum` is unavailable (`null` in capture manifests), forced-idle isolation in `B6` and `B7` is corroborated jointly by `cookie_audit.json` (zero `0x0` threads across all `CPU <N>/KVM` and worker threads) and `trace_overlap_verifier.py` (`2,452` / `2,428` runnable preemptions to `swapper` vs. `0` in `B4`/`B5`, `forced_idle ≈ 99.95%`, `median_slice_ms ≈ 4.00 ms` at `CONFIG_HZ=250`, computed from the trace `x86-tsc` frequency `3.992 GHz`).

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
