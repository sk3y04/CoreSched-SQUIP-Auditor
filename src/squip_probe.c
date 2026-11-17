/*
 * squip_probe.c — Module 3B: Unprivileged AMD Zen 3 ALU1 (Scheduler 1) SQUIP Probe
 *
 * Implements the Gast et al. (2023, Listing 1) unprivileged probe sequence:
 *   1. Pipeline-draining countdown loop
 *   2. Dependent FPU sqrtsd chain (cvtsi2sd -> 5x sqrtsd -> cvtsd2si) off ALU1
 *   3. First unserialized rdpru (ECX = 1, APERF)
 *   4. Block of N = 1..30 dependent `imulq $3, %r15` instructions targeting ALU1
 *   5. Second unserialized rdpru (ECX = 1, APERF) -> delta_aperf
 *
 * Mandatory build check: inspect `objdump -d bin/squip_probe` (target `make check-asm`)
 * to confirm GCC -O2 preserves all sqrtsd, rdpru, and N imulq instructions.
 *
 * Exit codes:
 *   0 = Probe/check completed successfully
 *   2 = Operational / unsupported CPUID RDPRU / invalid arguments
 */

#define _GNU_SOURCE
#include <cpuid.h>
#include <ctype.h>
#include <errno.h>
#include <sched.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define EXIT_OK 0
#define EXIT_INCONCLUSIVE 2

static volatile uint64_t g_asm_sink = 0;
static volatile sig_atomic_t g_stop = 0;

static void handle_stop_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

/* Preprocessor helpers emitting exact N dependent `imulq $3, %r15` instructions. */
#define IMUL_1  "imulq $3, %%r15\n\t"
#define IMUL_2  IMUL_1 IMUL_1
#define IMUL_3  IMUL_2 IMUL_1
#define IMUL_4  IMUL_3 IMUL_1
#define IMUL_5  IMUL_4 IMUL_1
#define IMUL_6  IMUL_5 IMUL_1
#define IMUL_7  IMUL_6 IMUL_1
#define IMUL_8  IMUL_7 IMUL_1
#define IMUL_9  IMUL_8 IMUL_1
#define IMUL_10 IMUL_9 IMUL_1
#define IMUL_11 IMUL_10 IMUL_1
#define IMUL_12 IMUL_11 IMUL_1
#define IMUL_13 IMUL_12 IMUL_1
#define IMUL_14 IMUL_13 IMUL_1
#define IMUL_15 IMUL_14 IMUL_1
#define IMUL_16 IMUL_15 IMUL_1
#define IMUL_17 IMUL_16 IMUL_1
#define IMUL_18 IMUL_17 IMUL_1
#define IMUL_19 IMUL_18 IMUL_1
#define IMUL_20 IMUL_19 IMUL_1
#define IMUL_21 IMUL_20 IMUL_1
#define IMUL_22 IMUL_21 IMUL_1
#define IMUL_23 IMUL_22 IMUL_1
#define IMUL_24 IMUL_23 IMUL_1
#define IMUL_25 IMUL_24 IMUL_1
#define IMUL_26 IMUL_25 IMUL_1
#define IMUL_27 IMUL_26 IMUL_1
#define IMUL_28 IMUL_27 IMUL_1
#define IMUL_29 IMUL_28 IMUL_1
#define IMUL_30 IMUL_29 IMUL_1

#define DEFINE_PROBE_FN(N)                                                      \
    __attribute__((noinline)) static uint64_t probe_once_n##N(void) {           \
        uint64_t delta = 0;                                                     \
        uint64_t sink = 0;                                                      \
        __asm__ __volatile__(                                                   \
            "movl $1, %%ecx\n\t"                                                \
            "movl $10000, %%eax\n\t"                                            \
            "1:\n\t"                                                            \
            "subl $1, %%eax\n\t"                                                \
            "jnz 1b\n\t"                                                        \
            "movl $42, %%eax\n\t"                                               \
            "pxor %%xmm0, %%xmm0\n\t"                                           \
            "cvtsi2sd %%eax, %%xmm0\n\t"                                        \
            "sqrtsd %%xmm0, %%xmm0\n\t"                                         \
            "sqrtsd %%xmm0, %%xmm0\n\t"                                         \
            "sqrtsd %%xmm0, %%xmm0\n\t"                                         \
            "sqrtsd %%xmm0, %%xmm0\n\t"                                         \
            "sqrtsd %%xmm0, %%xmm0\n\t"                                         \
            "cvtsd2si %%xmm0, %%r15\n\t"                                        \
            "rdpru\n\t"                                                         \
            "movl %%eax, %%r14d\n\t"                                            \
            IMUL_##N                                                            \
            "rdpru\n\t"                                                         \
            "subl %%r14d, %%eax\n\t"                                            \
            "movq %%rax, %0\n\t"                                                \
            "movq %%r15, %1\n\t"                                                \
            : "=&r"(delta), "=&r"(sink)                                         \
            :                                                                   \
            : "rax", "rcx", "rdx", "r14", "r15", "xmm0", "cc", "memory");       \
        g_asm_sink ^= sink;                                                     \
        return delta;                                                           \
    }

DEFINE_PROBE_FN(1)
DEFINE_PROBE_FN(2)
DEFINE_PROBE_FN(3)
DEFINE_PROBE_FN(4)
DEFINE_PROBE_FN(5)
DEFINE_PROBE_FN(6)
DEFINE_PROBE_FN(7)
DEFINE_PROBE_FN(8)
DEFINE_PROBE_FN(9)
DEFINE_PROBE_FN(10)
DEFINE_PROBE_FN(11)
DEFINE_PROBE_FN(12)
DEFINE_PROBE_FN(13)
DEFINE_PROBE_FN(14)
DEFINE_PROBE_FN(15)
DEFINE_PROBE_FN(16)
DEFINE_PROBE_FN(17)
DEFINE_PROBE_FN(18)
DEFINE_PROBE_FN(19)
DEFINE_PROBE_FN(20)
DEFINE_PROBE_FN(21)
DEFINE_PROBE_FN(22)
DEFINE_PROBE_FN(23)
DEFINE_PROBE_FN(24)
DEFINE_PROBE_FN(25)
DEFINE_PROBE_FN(26)
DEFINE_PROBE_FN(27)
DEFINE_PROBE_FN(28)
DEFINE_PROBE_FN(29)
DEFINE_PROBE_FN(30)

typedef uint64_t (*ProbeFn)(void);

static const ProbeFn PROBE_TABLE[31] = {
    NULL,
    probe_once_n1,  probe_once_n2,  probe_once_n3,  probe_once_n4,  probe_once_n5,
    probe_once_n6,  probe_once_n7,  probe_once_n8,  probe_once_n9,  probe_once_n10,
    probe_once_n11, probe_once_n12, probe_once_n13, probe_once_n14, probe_once_n15,
    probe_once_n16, probe_once_n17, probe_once_n18, probe_once_n19, probe_once_n20,
    probe_once_n21, probe_once_n22, probe_once_n23, probe_once_n24, probe_once_n25,
    probe_once_n26, probe_once_n27, probe_once_n28, probe_once_n29, probe_once_n30,
};

#define DEFINE_PROBE_FN_RDTSC(N)                                                \
    __attribute__((noinline)) static uint64_t probe_once_rdtsc_n##N(void) {     \
        uint64_t delta = 0;                                                     \
        uint64_t sink = 0;                                                      \
        __asm__ __volatile__(                                                   \
            "movl $10000, %%eax\n\t"                                            \
            "1:\n\t"                                                            \
            "subl $1, %%eax\n\t"                                                \
            "jnz 1b\n\t"                                                        \
            "movl $42, %%eax\n\t"                                               \
            "pxor %%xmm0, %%xmm0\n\t"                                           \
            "cvtsi2sd %%eax, %%xmm0\n\t"                                        \
            "sqrtsd %%xmm0, %%xmm0\n\t"                                         \
            "sqrtsd %%xmm0, %%xmm0\n\t"                                         \
            "sqrtsd %%xmm0, %%xmm0\n\t"                                         \
            "sqrtsd %%xmm0, %%xmm0\n\t"                                         \
            "sqrtsd %%xmm0, %%xmm0\n\t"                                         \
            "cvtsd2si %%xmm0, %%r15\n\t"                                        \
            "rdtsc\n\t"                                                         \
            "movl %%eax, %%r14d\n\t"                                            \
            IMUL_##N                                                            \
            "rdtsc\n\t"                                                         \
            "subl %%r14d, %%eax\n\t"                                            \
            "movq %%rax, %0\n\t"                                                \
            "movq %%r15, %1\n\t"                                                \
            : "=&r"(delta), "=&r"(sink)                                         \
            :                                                                   \
            : "rax", "rdx", "r14", "r15", "xmm0", "cc", "memory");              \
        g_asm_sink ^= sink;                                                     \
        return delta;                                                           \
    }

DEFINE_PROBE_FN_RDTSC(1)
DEFINE_PROBE_FN_RDTSC(2)
DEFINE_PROBE_FN_RDTSC(3)
DEFINE_PROBE_FN_RDTSC(4)
DEFINE_PROBE_FN_RDTSC(5)
DEFINE_PROBE_FN_RDTSC(6)
DEFINE_PROBE_FN_RDTSC(7)
DEFINE_PROBE_FN_RDTSC(8)
DEFINE_PROBE_FN_RDTSC(9)
DEFINE_PROBE_FN_RDTSC(10)
DEFINE_PROBE_FN_RDTSC(11)
DEFINE_PROBE_FN_RDTSC(12)
DEFINE_PROBE_FN_RDTSC(13)
DEFINE_PROBE_FN_RDTSC(14)
DEFINE_PROBE_FN_RDTSC(15)
DEFINE_PROBE_FN_RDTSC(16)
DEFINE_PROBE_FN_RDTSC(17)
DEFINE_PROBE_FN_RDTSC(18)
DEFINE_PROBE_FN_RDTSC(19)
DEFINE_PROBE_FN_RDTSC(20)
DEFINE_PROBE_FN_RDTSC(21)
DEFINE_PROBE_FN_RDTSC(22)
DEFINE_PROBE_FN_RDTSC(23)
DEFINE_PROBE_FN_RDTSC(24)
DEFINE_PROBE_FN_RDTSC(25)
DEFINE_PROBE_FN_RDTSC(26)
DEFINE_PROBE_FN_RDTSC(27)
DEFINE_PROBE_FN_RDTSC(28)
DEFINE_PROBE_FN_RDTSC(29)
DEFINE_PROBE_FN_RDTSC(30)

static const ProbeFn PROBE_TABLE_RDTSC[31] = {
    NULL,
    probe_once_rdtsc_n1,  probe_once_rdtsc_n2,  probe_once_rdtsc_n3,  probe_once_rdtsc_n4,  probe_once_rdtsc_n5,
    probe_once_rdtsc_n6,  probe_once_rdtsc_n7,  probe_once_rdtsc_n8,  probe_once_rdtsc_n9,  probe_once_rdtsc_n10,
    probe_once_rdtsc_n11, probe_once_rdtsc_n12, probe_once_rdtsc_n13, probe_once_rdtsc_n14, probe_once_rdtsc_n15,
    probe_once_rdtsc_n16, probe_once_rdtsc_n17, probe_once_rdtsc_n18, probe_once_rdtsc_n19, probe_once_rdtsc_n20,
    probe_once_rdtsc_n21, probe_once_rdtsc_n22, probe_once_rdtsc_n23, probe_once_rdtsc_n24, probe_once_rdtsc_n25,
    probe_once_rdtsc_n26, probe_once_rdtsc_n27, probe_once_rdtsc_n28, probe_once_rdtsc_n29, probe_once_rdtsc_n30,
};

static bool cpu_supports_rdpru(void) {
    unsigned int max_ext = __get_cpuid_max(0x80000000u, NULL);
    if (max_ext < 0x80000008u) {
        return false;
    }
    unsigned int eax = 0, ebx = 0, ecx = 0, edx = 0;
    if (!__get_cpuid(0x80000008u, &eax, &ebx, &ecx, &edx)) {
        return false;
    }
    /* AMD APM Vol. 3: EBX[4] = RDPRU supported; EDX[23:16] = max ECX ID (need >= 1 for APERF). */
    return (ebx & (1u << 4)) != 0u && ((edx >> 16) & 0xffu) >= 1u;
}

static int clock_ns(clockid_t clk_id, uint64_t *out_ns) {
    struct timespec ts = {0, 0};
    if (clock_gettime(clk_id, &ts) != 0) {
        return -1;
    }
    *out_ns = (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
    return 0;
}

static int pin_to_cpu(int cpu_id) {
    if (cpu_id < 0 || cpu_id >= CPU_SETSIZE) {
        errno = EINVAL;
        return -1;
    }
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET((size_t)cpu_id, &set);
    return sched_setaffinity(0, sizeof(set), &set);
}

static int parse_int_arg(const char *s, int min_v, int max_v, int *out) {
    if (!s || s[0] == '\0') {
        return -1;
    }
    for (const char *p = s; *p != '\0'; ++p) {
        if (!isdigit((unsigned char)*p)) {
            return -1;
        }
    }
    char *end = NULL;
    errno = 0;
    long v = strtol(s, &end, 10);
    if (errno != 0 || !end || *end != '\0' || v < min_v || v > max_v) {
        return -1;
    }
    *out = (int)v;
    return 0;
}

static void print_usage(const char *prog) {
    fprintf(stderr,
            "Usage:\n"
            "  %s --check-rdpru\n"
            "  %s --mode calibrate [--n-min 1] [--n-max 30] [--samples 1000] [--timer auto|rdpru|rdtsc] [--cpu ID] --out <csv>\n"
            "  %s --mode observe   [--n 18] [--samples 10000 | --trials K --probes-per-trial P] [--duration-ms M] [--timer auto|rdpru|rdtsc] [--clock monotonic_raw|realtime] [--cpu ID] --out <csv>\n",
            prog, prog, prog);
}

int main(int argc, char **argv) {
    bool check_only = false;
    const char *mode = NULL;
    const char *out_path = NULL;
    const char *timer_str = "auto";
    clockid_t clk_id = CLOCK_MONOTONIC_RAW;
    int n_single = 18;
    int n_min = 1;
    int n_max = 30;
    int samples = 1000;
    int trials = 0;
    int probes_per_trial = 1;
    int duration_ms = 0;
    int cpu_id = -1;

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--check-rdpru") == 0) {
            check_only = true;
        } else if (strcmp(argv[i], "--mode") == 0 && i + 1 < argc) {
            mode = argv[++i];
        } else if (strcmp(argv[i], "--out") == 0 && i + 1 < argc) {
            out_path = argv[++i];
        } else if (strcmp(argv[i], "--timer") == 0 && i + 1 < argc) {
            timer_str = argv[++i];
        } else if (strcmp(argv[i], "--clock") == 0 && i + 1 < argc) {
            const char *clk_str = argv[++i];
            if (strcmp(clk_str, "monotonic_raw") == 0) {
                clk_id = CLOCK_MONOTONIC_RAW;
            } else if (strcmp(clk_str, "realtime") == 0) {
                clk_id = CLOCK_REALTIME;
            } else {
                fprintf(stderr, "ERROR: Invalid --clock '%s' (expected monotonic_raw or realtime).\n", clk_str);
                return EXIT_INCONCLUSIVE;
            }
        } else if (strcmp(argv[i], "--n") == 0 && i + 1 < argc) {
            if (parse_int_arg(argv[++i], 1, 30, &n_single) != 0) {
                fprintf(stderr, "ERROR: --n must be between 1 and 30.\n");
                return EXIT_INCONCLUSIVE;
            }
        } else if (strcmp(argv[i], "--n-min") == 0 && i + 1 < argc) {
            if (parse_int_arg(argv[++i], 1, 30, &n_min) != 0) {
                fprintf(stderr, "ERROR: --n-min must be between 1 and 30.\n");
                return EXIT_INCONCLUSIVE;
            }
        } else if (strcmp(argv[i], "--n-max") == 0 && i + 1 < argc) {
            if (parse_int_arg(argv[++i], 1, 30, &n_max) != 0) {
                fprintf(stderr, "ERROR: --n-max must be between 1 and 30.\n");
                return EXIT_INCONCLUSIVE;
            }
        } else if (strcmp(argv[i], "--samples") == 0 && i + 1 < argc) {
            if (parse_int_arg(argv[++i], 0, 10000000, &samples) != 0) {
                fprintf(stderr, "ERROR: --samples must be >= 0.\n");
                return EXIT_INCONCLUSIVE;
            }
        } else if (strcmp(argv[i], "--trials") == 0 && i + 1 < argc) {
            if (parse_int_arg(argv[++i], 1, 10000000, &trials) != 0) {
                fprintf(stderr, "ERROR: --trials must be >= 1.\n");
                return EXIT_INCONCLUSIVE;
            }
        } else if (strcmp(argv[i], "--probes-per-trial") == 0 && i + 1 < argc) {
            if (parse_int_arg(argv[++i], 1, 100000, &probes_per_trial) != 0) {
                fprintf(stderr, "ERROR: --probes-per-trial must be >= 1.\n");
                return EXIT_INCONCLUSIVE;
            }
        } else if (strcmp(argv[i], "--duration-ms") == 0 && i + 1 < argc) {
            if (parse_int_arg(argv[++i], 1, 3600000, &duration_ms) != 0) {
                fprintf(stderr, "ERROR: --duration-ms must be between 1 and 3600000.\n");
                return EXIT_INCONCLUSIVE;
            }
        } else if (strcmp(argv[i], "--cpu") == 0 && i + 1 < argc) {
            if (parse_int_arg(argv[++i], 0, CPU_SETSIZE - 1, &cpu_id) != 0) {
                fprintf(stderr, "ERROR: --cpu must be between 0 and %d.\n", CPU_SETSIZE - 1);
                return EXIT_INCONCLUSIVE;
            }
        } else if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0) {
            print_usage(argc > 0 && argv && argv[0] ? argv[0] : "squip_probe");
            return EXIT_OK;
        } else {
            fprintf(stderr, "ERROR: Invalid argument '%s'\n", argv[i]);
            print_usage(argc > 0 && argv && argv[0] ? argv[0] : "squip_probe");
            return EXIT_INCONCLUSIVE;
        }
    }

    const char *prog = (argc > 0 && argv && argv[0]) ? argv[0] : "squip_probe";
    if (check_only) {
        bool supported = cpu_supports_rdpru();
        printf("rdpru_supported=%s\n", supported ? "true" : "false");
        return supported ? EXIT_OK : EXIT_INCONCLUSIVE;
    }

    if (!mode || !out_path || n_min > n_max) {
        print_usage(prog);
        return EXIT_INCONCLUSIVE;
    }
    bool mode_calibrate = (strcmp(mode, "calibrate") == 0);
    bool mode_observe = (strcmp(mode, "observe") == 0);
    if (!mode_calibrate && !mode_observe) {
        fprintf(stderr, "ERROR: Unknown --mode '%s' (expected 'calibrate' or 'observe').\n", mode);
        return EXIT_INCONCLUSIVE;
    }
    if (mode_calibrate && samples <= 0) {
        fprintf(stderr, "ERROR: --mode calibrate requires --samples >= 1.\n");
        return EXIT_INCONCLUSIVE;
    }

    bool use_rdpru = false;
    if (strcmp(timer_str, "auto") == 0) {
        use_rdpru = cpu_supports_rdpru();
    } else if (strcmp(timer_str, "rdpru") == 0) {
        if (!cpu_supports_rdpru()) {
            fprintf(stderr, "ERROR: CPUID Fn8000_0008_EBX[4] / EDX[23:16]>=1 (AMD RDPRU APERF) is not available.\n");
            return EXIT_INCONCLUSIVE;
        }
        use_rdpru = true;
    } else if (strcmp(timer_str, "rdtsc") == 0) {
        use_rdpru = false;
    } else {
        fprintf(stderr, "ERROR: Invalid --timer '%s' (expected auto, rdpru, or rdtsc).\n", timer_str);
        return EXIT_INCONCLUSIVE;
    }
    const ProbeFn *active_table = use_rdpru ? PROBE_TABLE : PROBE_TABLE_RDTSC;

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = handle_stop_signal;
    sa.sa_flags = SA_RESTART;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    if (cpu_id >= 0 && pin_to_cpu(cpu_id) != 0) {
        fprintf(stderr, "ERROR: Failed to pin probe to CPU %d: %s\n", cpu_id, strerror(errno));
        return EXIT_INCONCLUSIVE;
    }

    FILE *fp = fopen(out_path, "w");
    if (!fp) {
        fprintf(stderr, "ERROR: Cannot open output CSV '%s': %s\n", out_path, strerror(errno));
        return EXIT_INCONCLUSIVE;
    }

    /* Elapsed duration limit uses CLOCK_MONOTONIC_RAW so realtime clock steps never underflow. */
    uint64_t mono_begin_ns = 0;
    uint64_t dur_limit_ns = (duration_ms > 0) ? ((uint64_t)duration_ms * UINT64_C(1000000)) : UINT64_C(0);
    if (dur_limit_ns > 0 && clock_ns(CLOCK_MONOTONIC_RAW, &mono_begin_ns) != 0) {
        fprintf(stderr, "ERROR: clock_gettime(CLOCK_MONOTONIC_RAW) failed: %s\n", strerror(errno));
        fclose(fp);
        return EXIT_INCONCLUSIVE;
    }

    if (mode_calibrate) {
        fprintf(fp, "n_muls,sample_id,delta_aperf\n");
        for (int n = n_min; !g_stop && n <= n_max; ++n) {
            ProbeFn fn = active_table[n];
            for (uint64_t s = 0; !g_stop && s < (uint64_t)samples; ++s) {
                uint64_t dt = fn();
                fprintf(fp, "%d,%llu,%llu\n", n, (unsigned long long)s, (unsigned long long)dt);
            }
        }
    } else {
        ProbeFn fn = active_table[n_single];
        if (trials > 0) {
            fprintf(fp, "trial_id,t_ns,delta_aperf,probe_count\n");
            for (uint64_t t = 0; !g_stop && t < (uint64_t)trials; ++t) {
                if (dur_limit_ns > 0) {
                    uint64_t mono_now_ns = 0;
                    if (clock_ns(CLOCK_MONOTONIC_RAW, &mono_now_ns) != 0) {
                        fprintf(stderr, "ERROR: clock_gettime failed: %s\n", strerror(errno));
                        fclose(fp);
                        return EXIT_INCONCLUSIVE;
                    }
                    if (mono_now_ns >= mono_begin_ns && (mono_now_ns - mono_begin_ns) >= dur_limit_ns) {
                        break;
                    }
                }
                uint64_t sum_dt = 0;
                int executed = 0;
                for (int p = 0; !g_stop && p < probes_per_trial; ++p) {
                    sum_dt += fn();
                    ++executed;
                }
                if (executed == 0) {
                    break;
                }
                uint64_t t_ns = 0;
                if (clock_ns(clk_id, &t_ns) != 0) {
                    fprintf(stderr, "ERROR: clock_gettime failed: %s\n", strerror(errno));
                    fclose(fp);
                    return EXIT_INCONCLUSIVE;
                }
                double mean_dt = (double)sum_dt / (double)executed;
                fprintf(fp, "%llu,%llu,%.4f,%d\n",
                        (unsigned long long)t, (unsigned long long)t_ns, mean_dt, executed);
            }
        } else {
            fprintf(fp, "sample_id,t_ns,delta_aperf\n");
            for (uint64_t s = 0; !g_stop && (samples == 0 || s < (uint64_t)samples); ++s) {
                if (dur_limit_ns > 0) {
                    uint64_t mono_now_ns = 0;
                    if (clock_ns(CLOCK_MONOTONIC_RAW, &mono_now_ns) != 0) {
                        fprintf(stderr, "ERROR: clock_gettime failed: %s\n", strerror(errno));
                        fclose(fp);
                        return EXIT_INCONCLUSIVE;
                    }
                    if (mono_now_ns >= mono_begin_ns && (mono_now_ns - mono_begin_ns) >= dur_limit_ns) {
                        break;
                    }
                }
                uint64_t dt = fn();
                uint64_t t_ns = 0;
                if (clock_ns(clk_id, &t_ns) != 0) {
                    fprintf(stderr, "ERROR: clock_gettime failed: %s\n", strerror(errno));
                    fclose(fp);
                    return EXIT_INCONCLUSIVE;
                }
                fprintf(fp, "%llu,%llu,%llu\n",
                        (unsigned long long)s, (unsigned long long)t_ns, (unsigned long long)dt);
            }
        }
    }

    int io_err = (fflush(fp) != 0 || ferror(fp) != 0);
    if (fclose(fp) != 0) {
        io_err = 1;
    }
    if (io_err) {
        fprintf(stderr, "ERROR: Failed writing/closing '%s': %s\n", out_path, strerror(errno));
        return EXIT_INCONCLUSIVE;
    }
    return EXIT_OK;
}
