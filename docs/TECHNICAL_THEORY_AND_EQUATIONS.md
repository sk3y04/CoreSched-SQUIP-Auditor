# Technical Theory, Kernel Internals & Statistical Equations

This reference consolidates the microarchitectural mechanisms, Linux kernel `PR_SCHED_CORE` semantics, `x86-tsc` trace mathematics, and statistical equations implemented in **`CoreSched-SQUIP-Auditor`**, linked directly to [`src/`](../src/) and [`analysis/`](../analysis/).

---

## 1. AMD Zen 3 Execution-Unit Scheduler Architecture (`SQUIP`, CVE-2021-46778)

### 1.1 Split Integer Scheduler Queues vs. Intel Unified Reservation Station

Unlike Intel core microarchitectures (e.g. Skylake), which dispatch integer, floating-point, and memory $\mu\text{ops}$ through a single **unified 97-entry Reservation Station** (`Taram et al., 2022`), **AMD Zen 3** (Family 19h) partitions its integer execution engine into **four independent integer scheduler queues** (`Scheduler 0`–`Scheduler 3`, `24` physical entries each), paired with dedicated `ALU`/`AGU`/`BRU` pipes (`AMD, 2020`, `2025`; `Gast et al., 2023`):

- **`Scheduler 0` (`ALU0`):** General integer operations and hardware integer division (`div`/`idiv`).
- **`Scheduler 1` (`ALU1`):** Exclusively services 64-bit integer multiplication (`mul`/`imul` / `imulq`).
- **`Scheduler 2` & `Scheduler 3` (`ALU2`–`ALU3`):** General ALU, string, and bit-manipulation instructions (`stosb`, `lodsb`, `bsf`/`bsr`).

Across co-located **SMT siblings** on the same physical core (for example, logical CPUs `7` and `23` in the default [`env/lab.toml`](../env/lab.toml) template), `Scheduler 1` is dynamically shared. Its effective **per-queue watermark threshold** for back-end pipeline stalls is `18` entries (`Gast et al., 2023`). Consequently, when the **Observer** injects a rapid burst of dependent `imulq` operations and the **Victim** concurrently occupies $\ge 5$ scheduler slots ($23 - 18 = 5$, or $\ge 23$ aggregate queued $\mu\text{ops}$), dispatch into `Scheduler 1` stalls the front-end/ROB until entries drain.

### 1.2 Probe Mechanics (`src/squip_probe.c`) & `objdump -d` Proof

To observe `ALU1` scheduler contention without privileged `/sys/devices/cpu/events` PMC access (matching an unprivileged Ring 3 KVM guest threat model), [`src/squip_probe.c`](../src/squip_probe.c) executes `Gast et al. (2023)` Listing 1 in exact sequence:

1. **Hoisted Clock Selector:** `movl $1, %ecx` selects the non-privileged **`APERF`** actual-clock counter for `RDPRU` (`AMD, 2025`, Vol. 3; gated by CPUID `Fn8000_0008_EBX[4]`).
2. **Pre-Probe Drain Loop:** `10,000`-iteration warmup spin (`subl $1, ...; jnz`) drains prior speculative/pipeline state and eliminates transient branch/prefetch effects before measurement (`Gast et al., 2023`).
3. **Long-Latency Off-`ALU1` FPU Dependency Chain (Non-Serialising):** Five chained `sqrtsd %xmm0, %xmm0` operations followed by `cvtsd2si %xmm0, %r15` (`>75` cycles off `ALU1`) hold back `%r15` while the front-end dispatches all $N$ dependent `imulq` $\mu\text{ops}$ into `Scheduler 1`; meanwhile non-serialising `rdpru` reads `%ecx=1` in parallel before and after the dependency chain stalls.
4. **Timed ALU1 Burst (`probe_once_n<N>`):**
   - Read start cycle counter via `rdpru` (`mov %eax, %r14d`).
   - Execute $N \in \{1..30\}$ strictly data-dependent `imulq $3, %r15, %r15` instructions targeting `ALU1`.
   - Read stop cycle counter via `rdpru` and compute $\Delta_{\text{APERF}} = (\text{stop}_{32} - \text{start}_{32}) \bmod 2^{32}$.
5. **Calibrate Knee (`N = 22–23`) vs. Observe Watermark (`N = 18`) & `rdtsc` Fallback:**
   - During idle single-thread calibration (`--mode calibrate`), issuing `rdpru` (`ECX=1`) incurs ~17 cycles of internal latency (`Gast, Juffinger, et al., 2025`), shifting the observable back-end stall knee down from `24` entries to **`N = 22–23`**.
   - During co-scheduled contention observation (`--mode observe`), [`src/squip_probe.c`](../src/squip_probe.c) defaults to **`N = 18`** (Zen 3's watermark threshold) so the probe sits just below self-saturation and selectively stalls when the co-located Victim pushes total queue occupancy over `18 + 5 = 23` entries. `--timer {auto,rdpru,rdtsc}` falls back to `probe_once_rdtsc_n<N>` inside KVM guests when `CPUID Fn8000_0008_EBX[4]` is masked (`INTERCEPT_RDPRU`), while `--clock realtime` aligns cross-VM epoch timestamps after `/dev/ptp0` KVM clock synchronisation (`bin/ptp_sync`), keeping `--duration-ms` elapsing safely on `CLOCK_MONOTONIC_RAW` (`--guard-frac` trims window-edge probes in [`analysis/contention_analyzer.py`](../analysis/contention_analyzer.py)).

**Verified `gcc -O2` Symbolic Disassembly (`objdump -d bin/squip_probe`, `<probe_once_n23>`):**

```text
<probe_once_n23>:
  mov    $0x1,%ecx              # Select APERF (ECX=1) BEFORE drain loop
  ...                           # 10,000-iteration warmup drain loop
  sqrtsd %xmm0,%xmm0            # 5x long-latency FPU dependency chain (off ALU1)
  cvtsd2si %xmm0,%r15           # Materialise integer seed on %r15
  rdpru                         # Open timing bracket (non-serialising)
  mov    %eax,%r14d
  imul   $0x3,%r15,%r15         # x23 dependent ALU1 imulq ops (zero shl/or)
  rdpru                         # Close timing bracket
  sub    %r14d,%eax             # Delta APERF cycles (mod 2^32)
```

[`tests/test_squip_binaries.py`](../tests/test_squip_binaries.py) asserts automatically on every `make check-asm` run that `N \in \{1, 22, 23, 30\}` contain `>= 5` `sqrtsd`, `2` `rdpru`, exact `N` `imul` instructions, and **zero** intermediate `shl`/`or` 64-bit reconstruction instructions inside the critical `rdpru..rdpru` window.

---

## 2. Linux 6.12 LTS Core Scheduling (`PR_SCHED_CORE`) & `EEVDF`

### 2.1 Trust Cookies & Thread-Group Scope (`src/coresched_ctl.c`)

Linux Core Scheduling (`Corbet, 2021`; `Linux Kernel Community, 2026`) attaches an opaque 64-bit `core_cookie` to schedulable tasks and prevents two tasks with unequal cookies ($C_A \neq C_B$, or $C_A = \text{0x0}$ paired against $C_B \neq \text{0x0}$) from executing concurrently on SMT siblings of the same physical core.

In KVM/QEMU, launching a VM creates a multi-threaded host process containing main event loops, I/O workers, and vCPU execution threads (`CPU <N>/KVM`). Calling `prctl(PR_SCHED_CORE, PR_SCHED_CORE_CREATE, pid, scope, 0UL)` (`Kerrisk & The Linux man-pages Project, 2026`) exhibits a critical operational pitfall:

- **`PR_SCHED_CORE_SCOPE_THREAD` (`PIDTYPE_PID`, diagnostic mode `--scope thread`):** Tags *only* the target main TGID thread, leaving `CPU 0/KVM` worker threads at default cookie `0x0`. Those vCPU threads continue sharing `ALU1` unisolated across SMT siblings.
- **`PR_SCHED_CORE_SCOPE_THREAD_GROUP` (`PIDTYPE_TGID`, enforced default):** Propagates the generated domain cookie atomically across every thread in `/proc/<PID>/task/<TID>`. [`src/coresched_ctl.c`](../src/coresched_ctl.c) additionally walks every `/proc/<PID>/task/<TID>`, queries `PR_SCHED_CORE_GET`, detects `is_vcpu` threads (`comm` matching `CPU <N>/KVM`), refuses `0x0` cookies or `Victim_Cookie == Observer_Cookie` collisions under `isolate`/`audit` (exit code `1`), and supports `share` (`PR_SCHED_CORE_SHARE_FROM` / `PR_SCHED_CORE_SHARE_TO`) for controlled shared-cookie benchmarking without polluting parent processes.

### 2.2 Temporal Isolation vs. Microarchitectural Quanta (`analysis/trace_overlap_verifier.py`)

Under Linux 6.12 LTS with `CONFIG_HZ=250` and the **EEVDF** scheduler, `sched_switch` context-switch quanta operate on the **millisecond** scale:

$$\Delta_{\text{tick}} = \frac{10^9\text{ ns}}{\text{CONFIG\_HZ}} = \frac{10^9}{250} = 4.00\text{ ms}$$

By contrast, `ALU1` contention occurs at **nanosecond / cycle** granularity ($20$–$100\text{ cycles} \approx 5$–$25\text{ ns}$). Therefore, raw `sched_switch` line counts never prove absence of leakage. Instead, [`analysis/trace_overlap_verifier.py`](../analysis/trace_overlap_verifier.py) parses `trace-cmd report` (`Rostedt, 2010`) logged on the `x86-tsc` clock across sibling CPUs:

1. Reconstruct contiguous execution intervals $I_V = [t_{\text{in}}^{(V)}, t_{\text{out}}^{(V)}]$ for Victim TIDs and $I_O = [t_{\text{in}}^{(O)}, t_{\text{out}}^{(O)}]$ for Observer TIDs across the global trace window $[t_{\text{start}}, t_{\text{end}}]$ (including leading/trailing intervals).
2. Compute exact simultaneous intersection duration:
   $$T_{\text{overlap}} = \sum_{i \in I_V,\, j \in I_O} \max\!\left(0,\; \min(t_{\text{out},i}^{(V)}, t_{\text{out},j}^{(O)}) - \max(t_{\text{in},i}^{(V)}, t_{\text{in},j}^{(O)})\right)$$
3. Compute overlap fraction against both total trace span $T_{\text{span}} = t_{\text{end}} - t_{\text{start}}$ and bounded active guest execution union $T_{\text{active}} = \max\!\left(\sum |I_V| + \sum |I_O| - T_{\text{overlap}},\; 1\right)$ clamped to the overlapping observation window, and verify **Case D** transitions (`prev_comm == swapper/<cpu_v>` or `next_comm == swapper/<cpu_o>` where the sibling holds the core within a `handoff_tol_ns = 500,000 ns` window so realistic `1–5 µs` reschedule IPI/lock skews are classified as forced-idle handoffs rather than false overlap violations). Because `sched_switch` alone cannot distinguish voluntary `HLT`/I/O idle from Core Scheduling forced-idle (`rq->core_forceidle_count`), [`analysis/experiment_runner.py`](../analysis/experiment_runner.py) additionally records `/proc/<tid>/sched` `core_forceidle_sum` deltas alongside `PR_SCHED_CORE` cookie verification (`tsc_freq_ghz` is sourced from `environment_audit.json` when available, defaulting to `4.0 GHz`). Non-overlapping domain spans return `EXIT_INCONCLUSIVE` (`2`), while `isolated_ok` requires $\max(\text{overlap\_pct}, \text{overlap\_of\_active\_pct}) \le 0.5\%$ alongside `total_case_d > 0` (`EXIT_VIOLATION = 1` otherwise).

---

## 3. Statistical Leakage & Overhead Formulations (`analysis/contention_analyzer.py`)

All statistical estimators inside [`analysis/contention_analyzer.py`](../analysis/contention_analyzer.py) run on `numpy`, `scipy.stats`, `pandas` (with explicit `np.int64` nanosecond timestamp preservation), and `scikit-learn`, supporting streaming `.csv`/`.csv.gz`/`.csv.xz` inputs and optional `--max-rows-per-class` balanced subsampling for multi-million-row datasets.

When aligning observer timestamps `t_ns` into victim windows $[t_{\text{start}}, t_{\text{end}}]$, `--guard-frac` $\gamma \in [0, 0.45)$ trims edge margin $m = \lfloor (t_{\text{end}} - t_{\text{start}})\gamma \rfloor$ from both boundaries (`--guard-frac 0.05` native / `0.10` KVM) via vectorised `np.searchsorted` before aggregating enclosed observer probes using `--window-agg median` (suppressing sporadic `VMEXIT`/IRQ spikes) or `--window-agg mean` (recommended when timer quantisation collapses per-trial medians). To prevent forced-idle preemption from shrinking isolated trial counts below quantum granularity (`4.00 ms` at `CONFIG_HZ=250`), `experiment_runner.py` defaults to `class1_iters = 1,600,000` (`~4.8 ms` active CPU per trial over `1,000` trials) and pre-calibrates `class0_iters` in isolation via `--calibrate-only` (`CAL_REPS = 31`, `CLOCK_THREAD_CPUTIME_ID`, alternating class order with a lower-band trimmed-mean estimator over `CAL_REPS/8..CAL_REPS/2`) before launching the observer. Whenever paired `victim_labels.csv` (`duration_ns`) and observer probes are loaded, `load_run_samples_with_diagnostics()` runs `dudect_welch_sweep()` on the victim's own macro-trial `duration_ns` (`victim_equal_time_check`), failing closed (`EXIT_INCONCLUSIVE = 2`) if $|t|_{\max} > 4.5$ unless both classes satisfy the practical equivalence bound ($\le 0.5\%$ median relative difference and either $|t_{\text{raw}}| \le 4.5$ or $\le 0.5\%$ mean relative difference, preventing sub-$0.01\%$ offsets across discrete `4.00 ms` forced-idle bands from failing due to upper-tail crop truncation; overridable via `--allow-unequal-victim-time`).

### 3.1 Sample Variance, Vectorised Prefix-Sum Recurrence & `dudect` Welch's $t$-Test

For each class $c \in \{0, 1\}$ with $n_c$ observations $\{x_{c,1}, \dots, x_{c,n_c}\}$ stored in `float64` `numpy` arrays, unbiased sample mean $\bar{x}_c$ and variance $s_c^2$ (`ddof=1`) are computed directly:

$$\bar{x}_c = \frac{1}{n_c}\sum_{k=1}^{n_c} x_{c,k}, \qquad s_c^2 = \frac{1}{n_c - 1}\sum_{k=1}^{n_c} (x_{c,k} - \bar{x}_c)^2$$

Welch's unequal-variance $t$-statistic (`Class 1` $-$ `Class 0`, cross-checked against `scipy.stats.ttest_ind(..., equal_var=False)`) and Welch–Satterthwaite effective degrees of freedom $\nu$ are:

$$t = \frac{\bar{x}_1 - \bar{x}_0}{\sqrt{\dfrac{s_1^2}{n_1} + \dfrac{s_0^2}{n_0}}}, \qquad \nu = \frac{\left(\dfrac{s_1^2}{n_1} + \dfrac{s_0^2}{n_0}\right)^2}{\dfrac{(s_1^2 / n_1)^2}{n_1 - 1} + \dfrac{(s_0^2 / n_0)^2}{n_0 - 1}}$$

Following **`dudect`** (`Reparaz et al., 2017`), `dudect_welch_sweep()` evaluates $t$ on raw uncropped samples and across 40 upper-tail percentile crop thresholds $p_i = 1 - 0.5^{10i/N_{\text{thr}}}$ ($i = 1, \dots, 40$, spanning $15.91\%$ to $99.902\%$ with `min_crop_n = 30`, or `10` when $\min(n_0, n_1) < 60$), using a numerically stable median-shifted $O(N \log N)$ prefix-sum sweep over sorted observations $x_{(1)} \le \dots \le x_{(n_c)}$ ($\tilde{x}_c = x_{(\lfloor n_c / 2 \rfloor)}$):

$$d_{c,j} = x_{c,(j)} - \tilde{x}_c, \qquad S_{1,c}(k) = \sum_{j=1}^{k} d_{c,j}, \qquad S_{2,c}(k) = \sum_{j=1}^{k} d_{c,j}^2, \qquad \bar{x}_{c,k} = \tilde{x}_c + \frac{S_{1,c}(k)}{k}, \qquad s_{c,k}^2 = \frac{S_{2,c}(k) - S_{1,c}(k)^2 / k}{k - 1}$$

Taking the maximum magnitude across uncropped raw samples and valid cropped prefixes yields:

$$|t|_{\max} = \max\left(|t_{\text{raw}}|,\, \max_{i=1..40} |t(x \le q_{p_i})|\right)$$

Upper-tail cropping rejects sporadic OS interrupt/VMEXIT outliers while preserving constant-rate ALU1 stalls. A timing difference is classified as statistically significant leakage when $|t|_{\max} > 4.5$ (and strong leakage when $|t|_{\max} > 10.0$). If an `unisolated` positive-control run fails to exceed $4.5$, the tool exits `2` (`EXIT_INCONCLUSIVE`) rather than falsely reporting safety.

### 3.2 Strict Held-Out Threshold Classification & Non-Parametric Corroboration

The dataset is partitioned into a $50\%$ training split and $50\%$ unseen held-out test split (fixed `seed=42`). Only on the training split does `fit_best_1d_threshold()` select optimal $(\theta, \text{polarity} \in \{\ge, \le\})$ maximising training Balanced Accuracy. On the unseen test split:

$$\text{TPR} = \frac{\text{TP}}{\text{TP} + \text{FN}}, \qquad \text{TNR} = \frac{\text{TN}}{\text{TN} + \text{FP}}, \qquad \text{Balanced Accuracy} = \frac{1}{2}(\text{TPR} + \text{TNR})$$

$$\text{BER} = 1 - \text{Balanced Accuracy}, \qquad F_1 = \frac{2 \cdot \text{Precision} \cdot \text{Recall}}{\text{Precision} + \text{Recall}}$$

To corroborate parametric Welch testing without normality assumptions, [`analysis/contention_analyzer.py`](../analysis/contention_analyzer.py) also reports full-dataset pooled-variance **Cohen's $d$**, two-sample **Kolmogorov–Smirnov** supremum distance $D$, two-sided tie-corrected **Mann–Whitney $U$** (unsigned across all trials), alongside held-out polarity-signed **ROC-AUC** via average mid-ranks $R_i$ on the 50% test split (`scores` signed consistently with fitted polarity):

$$d = \frac{\bar{x}_1 - \bar{x}_0}{\sqrt{\dfrac{(n_0 - 1)s_0^2 + (n_1 - 1)s_1^2}{n_0 + n_1 - 2}}}, \qquad D = \sup_x \left|\hat{F}_1(x) - \hat{F}_0(x)\right|$$

$$U_1 = \sum_{i \in C_1} R_i - \frac{n_1(n_1 + 1)}{2}, \qquad \sigma_U^2 = \frac{n_0 n_1}{12}\!\left((n_0 + n_1 + 1) - \frac{\sum_g (t_g^3 - t_g)}{(n_0 + n_1)(n_0 + n_1 - 1)}\right), \qquad \text{ROC-AUC} = \frac{U_{\text{pos}}}{n_{\text{pos}}\, n_{\text{neg}}}$$

### 3.3 Non-Parametric 1,000-Permutation Baseline & Bias-Corrected Mutual Information

To construct an assumption-free empirical null distribution and correct finite-sample histogram inflation (`Cock et al., 2014`), continuous held-out probe values $X_{\text{test}}$ are quantised into $B \le 16$ quantile bins $X_q$. Raw Shannon Mutual Information (in bits per trial) is:

$$I_{\text{raw}}(X_q; Y) = \sum_{x \in X_q} \sum_{y \in \{0,1\}} p(x, y) \log_2 \frac{p(x, y)}{p(x)p(y)}$$

Across $K = 1{,}000$ random permutations $\pi_k(Y_{\text{test}})$ of the true test labels (preserving class balance and marginal distributions):

1. Empirical 95% null Balanced Accuracy confidence interval: $[\text{CI}_{2.5\%},\; \text{CI}_{97.5\%}]$.
2. Empirical non-parametric $p$-value:
   $$p = \frac{1 + \sum_{k=1}^{K} \mathbb{I}(\text{BalAcc}(\pi_k) \ge \text{BalAcc}_{\text{obs}})}{K + 1}$$
3. Empirical permutation-bias-corrected Mutual Information (paired with the $H_0$ full-support Miller-Madow diagnostic $(B_{\text{eff}} - 1) / (2 N_{\text{test}} \ln 2)$ assuming $M_{XY} = 2 B_{\text{eff}}$, and the 97.5th percentile null upper bound `mi_perm_ci95_high_bits`):
   $$I_{\text{corr}}(X; Y) = \max\!\left(0,\; I_{\text{raw}}(X_q; Y) - \frac{1}{K}\sum_{k=1}^{K} I(X_q; \pi_k(Y))\right)$$

### 3.4 Performance Overhead & Light-Load Regime Detection (`overhead-summary`)

In `run_overhead_summary()`, each policy (`baseline_cookie0`, `same_cookie`, `distinct_cookies`, `different_core`) computes median duration $\tilde{D}_{\text{policy}}$ (via `perf stat` `duration_time`, excluding `sudo`/`perf` spawn latency), 95th percentile latency $P_{95}$, percentage overhead relative to the unisolated `baseline_cookie0` median, and aggregated hardware `perf stat` counters (`median_task_clock_ms`, `median_ipc`, `cpu_utilization_ratio`):

$$\text{Overhead}\% = \frac{\tilde{D}_{\text{policy}} - \tilde{D}_{\text{baseline}}}{\tilde{D}_{\text{baseline}}} \times 100$$

Following upstream Linux Core Scheduling documentation (`Linux Kernel Community, 2026`), whenever $\text{total\_threads} \le \lfloor N_{\text{CPUs}} / 2 \rfloor$, `light_load_regime = true` is explicitly flagged because cross-sibling runqueue lock contention and forced-idle reschedule IPIs can degrade light-load throughput more than disabling SMT outright.
