# CoreSched-SQUIP-Auditor

**CoreSched-SQUIP-Auditor** is an open-source systems-security verification suite for auditing whether Linux Core Scheduling (`PR_SCHED_CORE`) eliminates microarchitectural statistical distinguishability of AMD Zen 3 ALU1 scheduler-queue contention (**SQUIP**, `CVE-2021-46778` / `AMD-SB-1039`) across co-located KVM/QEMU virtual machines, and for measuring the resulting forced-idle performance trade-off.

It combines deterministic Lab-as-Code host/VM provisioning, C11 trust-cookie enforcement and `rdpru`/`rdtsc` microarchitectural probing, `x86-tsc` kernel `sched_switch` overlap verification, and a statistical leakage engine (`dudect` Welch's $t$-test, held-out classification, permutation confidence intervals, and bias-corrected mutual information).

---

## Status

Initial lab-as-code scaffolding. Host/VM provisioning and the attributed reference secondary datasets are in place; the C11 controller, the statistical analysis engine, and the native + KVM experiment matrix (B1-B9) follow over the coming weeks.

## License

Released under the [MIT License](LICENSE).
