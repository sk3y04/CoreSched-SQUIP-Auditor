/*
 * victim_workload.c — Module 3B: Randomised Equal-Time Binary Victim Workload
 *
 * Pre-generates a cryptographically unbiased binary trial sequence (0/1) from
 * /dev/urandom per the dudect class-randomisation protocol to avoid synchronising
 * with periodic OS timer ticks:
 *   - Class 1: dependent `imulq` chain saturating Zen 3 ALU1 (Scheduler 1)
 *   - Class 0: non-ALU1 floating-point `addsd` chain calibrated to identical
 *              macroscopic trial duration via interleaved median calibration
 *              on CLOCK_MONOTONIC_RAW (verifiable via dudect on duration_ns).
 *
 * Writes `victim_labels.csv` (trial_id,label,duration_ns,t_start_ns,t_end_ns).
 */

#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <sched.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define EXIT_OK 0
#define EXIT_INCONCLUSIVE 2
#define CAL_WARMUP 3
#define CAL_REPS 31

static volatile uint64_t g_sink_int = 0;
static volatile double g_sink_fp = 0.0;

static int clock_ns(clockid_t clk_id, uint64_t *out_ns) {
    struct timespec ts = {0, 0};
    if (clock_gettime(clk_id, &ts) != 0) {
        return -1;
    }
    *out_ns = (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
    return 0;
}

__attribute__((noinline)) static void run_class1_alu1(uint64_t iters) {
    uint64_t acc = 7ULL;
    for (uint64_t i = 0; i < iters; ++i) {
        __asm__ __volatile__(
            "imulq $3, %0\n\t"
            "imulq $5, %0\n\t"
            "imulq $7, %0\n\t"
            "imulq $11, %0\n\t"
            : "+r"(acc)
            :
            : "cc");
    }
    g_sink_int ^= acc;
}

__attribute__((noinline)) static void run_class0_non_alu1(uint64_t iters) {
    double acc = 1.0001;
    double step = 0.0003;
    for (uint64_t i = 0; i < iters; ++i) {
        __asm__ __volatile__(
            "addsd %1, %0\n\t"
            "addsd %1, %0\n\t"
            "addsd %1, %0\n\t"
            "addsd %1, %0\n\t"
            : "+x"(acc)
            : "x"(step));
    }
    g_sink_fp += acc;
}

static int fill_random_bits(uint8_t *labels, int trials) {
    int fd = open("/dev/urandom", O_RDONLY);
    if (fd < 0) {
        return -1;
    }
    int idx = 0;
    uint8_t buf[256];
    while (idx < trials) {
        ssize_t got = read(fd, buf, sizeof(buf));
        if (got < 0) {
            if (errno == EINTR) {
                continue;
            }
            int saved = errno;
            close(fd);
            errno = saved;
            return -1;
        }
        if (got == 0) {
            close(fd);
            errno = EIO;
            return -1;
        }
        for (ssize_t b = 0; b < got && idx < trials; ++b) {
            labels[idx++] = (uint8_t)(buf[b] & 1u);
        }
    }
    close(fd);
    return 0;
}

static int cmp_u64(const void *a, const void *b) {
    uint64_t va = *(const uint64_t *)a;
    uint64_t vb = *(const uint64_t *)b;
    return (va > vb) - (va < vb);
}

static uint64_t calibrate_equal_class0_iters(uint64_t class1_iters) {
    /* Prefer CLOCK_THREAD_CPUTIME_ID to exclude host/OS preemption pauses, with MONOTONIC_RAW fallback. */
    struct timespec probe_ts = {0, 0};
    clockid_t cal_clk = (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &probe_ts) == 0)
                            ? CLOCK_THREAD_CPUTIME_ID
                            : CLOCK_MONOTONIC_RAW;

    for (int w = 0; w < CAL_WARMUP; ++w) {
        run_class1_alu1(class1_iters);
        run_class0_non_alu1(class1_iters);
    }

    uint64_t d1[CAL_REPS];
    uint64_t d0[CAL_REPS];
    for (int r = 0; r < CAL_REPS; ++r) {
        uint64_t t0 = 0, t1 = 0, t2 = 0, t3 = 0;
        if ((r & 1) == 0) {
            if (clock_ns(cal_clk, &t0) != 0) {
                return class1_iters;
            }
            run_class1_alu1(class1_iters);
            if (clock_ns(cal_clk, &t1) != 0) {
                return class1_iters;
            }
            if (clock_ns(cal_clk, &t2) != 0) {
                return class1_iters;
            }
            run_class0_non_alu1(class1_iters);
            if (clock_ns(cal_clk, &t3) != 0) {
                return class1_iters;
            }
            d1[r] = (t1 >= t0) ? (t1 - t0) : 1ULL;
            d0[r] = (t3 >= t2) ? (t3 - t2) : 1ULL;
        } else {
            if (clock_ns(cal_clk, &t2) != 0) {
                return class1_iters;
            }
            run_class0_non_alu1(class1_iters);
            if (clock_ns(cal_clk, &t3) != 0) {
                return class1_iters;
            }
            if (clock_ns(cal_clk, &t0) != 0) {
                return class1_iters;
            }
            run_class1_alu1(class1_iters);
            if (clock_ns(cal_clk, &t1) != 0) {
                return class1_iters;
            }
            d1[r] = (t1 >= t0) ? (t1 - t0) : 1ULL;
            d0[r] = (t3 >= t2) ? (t3 - t2) : 1ULL;
        }
    }

    qsort(d1, CAL_REPS, sizeof(uint64_t), cmp_u64);
    qsort(d0, CAL_REPS, sizeof(uint64_t), cmp_u64);
    /* Lower-band trimmed mean (Q1/8..Q1/2) suppresses both single-rank jitter and preemption spikes. */
    int lo = CAL_REPS / 8;
    int hi = CAL_REPS / 2;
    double sum1 = 0.0;
    double sum0 = 0.0;
    for (int i = lo; i <= hi; ++i) {
        sum1 += (double)d1[i];
        sum0 += (double)d0[i];
    }
    if (sum0 <= 0.0) {
        return class1_iters;
    }

    double ratio = sum1 / sum0;
    if (!isfinite(ratio) || ratio <= 0.0) {
        return class1_iters;
    }
    if (ratio > 10.0) {
        ratio = 10.0;
    } else if (ratio < 0.1) {
        ratio = 0.1;
    }
    double scaled = (double)class1_iters * ratio + 0.5;
    if (!isfinite(scaled) || scaled < 1.0) {
        return 1ULL;
    }
    if (scaled > 1000000000.0) {
        return 1000000000ULL;
    }
    return (uint64_t)scaled;
}

static int parse_u64_arg(const char *s, uint64_t min_v, uint64_t max_v, uint64_t *out) {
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
    unsigned long long v = strtoull(s, &end, 10);
    if (errno != 0 || !end || *end != '\0' || v < min_v || v > max_v) {
        return -1;
    }
    *out = (uint64_t)v;
    return 0;
}

static void print_usage(const char *prog) {
    fprintf(stderr,
            "Usage:\n"
            "  %s --calibrate-only [--class1-iters 5000] [--cpu ID]\n"
            "  %s --trials <K> [--class1-iters 5000] [--class0-iters N | --calibrate-equal-time] [--clock monotonic_raw|realtime] [--cpu ID] --out <victim_labels.csv>\n",
            prog, prog);
}

int main(int argc, char **argv) {
    uint64_t trials_u64 = 1000;
    uint64_t class1_iters = 5000;
    uint64_t class0_iters = 5000;
    bool class0_set = false;
    bool calibrate_eq = false;
    bool calibrate_only = false;
    int cpu_id = -1;
    clockid_t clk_id = CLOCK_MONOTONIC_RAW;
    const char *out_path = NULL;
    const char *prog = (argc > 0 && argv && argv[0]) ? argv[0] : "victim_workload";

    for (int i = 1; i < argc; ++i) {
        if (strcmp(argv[i], "--trials") == 0 && i + 1 < argc) {
            if (parse_u64_arg(argv[++i], 1, 10000000, &trials_u64) != 0) {
                fprintf(stderr, "ERROR: Invalid --trials (expected 1..10000000).\n");
                return EXIT_INCONCLUSIVE;
            }
        } else if (strcmp(argv[i], "--class1-iters") == 0 && i + 1 < argc) {
            if (parse_u64_arg(argv[++i], 1, 1000000000ULL, &class1_iters) != 0) {
                fprintf(stderr, "ERROR: Invalid --class1-iters (expected 1..1000000000).\n");
                return EXIT_INCONCLUSIVE;
            }
        } else if (strcmp(argv[i], "--class0-iters") == 0 && i + 1 < argc) {
            if (parse_u64_arg(argv[++i], 1, 1000000000ULL, &class0_iters) != 0) {
                fprintf(stderr, "ERROR: Invalid --class0-iters (expected 1..1000000000).\n");
                return EXIT_INCONCLUSIVE;
            }
            class0_set = true;
        } else if (strcmp(argv[i], "--calibrate-equal-time") == 0) {
            calibrate_eq = true;
        } else if (strcmp(argv[i], "--calibrate-only") == 0) {
            calibrate_only = true;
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
        } else if (strcmp(argv[i], "--cpu") == 0 && i + 1 < argc) {
            uint64_t c = 0;
            if (parse_u64_arg(argv[++i], 0, (uint64_t)(CPU_SETSIZE - 1), &c) != 0) {
                fprintf(stderr, "ERROR: Invalid --cpu (expected 0..%d).\n", CPU_SETSIZE - 1);
                return EXIT_INCONCLUSIVE;
            }
            cpu_id = (int)c;
        } else if (strcmp(argv[i], "--out") == 0 && i + 1 < argc) {
            out_path = argv[++i];
        } else if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0) {
            print_usage(prog);
            return EXIT_OK;
        } else {
            fprintf(stderr, "ERROR: Unknown option '%s'\n", argv[i]);
            return EXIT_INCONCLUSIVE;
        }
    }

    if (class0_set && (calibrate_eq || calibrate_only)) {
        fprintf(stderr, "ERROR: --class0-iters cannot be combined with calibration flags.\n");
        return EXIT_INCONCLUSIVE;
    }
    if (!calibrate_only && !out_path) {
        print_usage(prog);
        return EXIT_INCONCLUSIVE;
    }
    if (!class0_set && !calibrate_eq && !calibrate_only) {
        class0_iters = class1_iters;
    }

    if (cpu_id >= 0) {
        cpu_set_t set;
        CPU_ZERO(&set);
        CPU_SET((size_t)cpu_id, &set);
        if (sched_setaffinity(0, sizeof(set), &set) != 0) {
            fprintf(stderr, "ERROR: sched_setaffinity(%d) failed: %s\n", cpu_id, strerror(errno));
            return EXIT_INCONCLUSIVE;
        }
    }

    if (calibrate_only) {
        uint64_t cal0 = calibrate_equal_class0_iters(class1_iters);
        printf("calibrated_class0_iters=%llu\n", (unsigned long long)cal0);
        return EXIT_OK;
    }

    int trials = (int)trials_u64;
    uint8_t *labels = malloc((size_t)trials);
    if (!labels) {
        fprintf(stderr, "ERROR: Out of memory.\n");
        return EXIT_INCONCLUSIVE;
    }
    if (fill_random_bits(labels, trials) != 0) {
        fprintf(stderr, "ERROR: Failed reading /dev/urandom: %s\n", strerror(errno));
        free(labels);
        return EXIT_INCONCLUSIVE;
    }

    if (calibrate_eq) {
        class0_iters = calibrate_equal_class0_iters(class1_iters);
    }

    FILE *fp = fopen(out_path, "w");
    if (!fp) {
        fprintf(stderr, "ERROR: Cannot open '%s': %s\n", out_path, strerror(errno));
        free(labels);
        return EXIT_INCONCLUSIVE;
    }

    fprintf(fp, "trial_id,label,duration_ns,t_start_ns,t_end_ns\n");
    for (int t = 0; t < trials; ++t) {
        uint64_t t_start = 0, t_end = 0, mono_start = 0, mono_end = 0;
        if (clock_ns(clk_id, &t_start) != 0 || clock_ns(CLOCK_MONOTONIC_RAW, &mono_start) != 0) {
            fprintf(stderr, "ERROR: clock_gettime failed: %s\n", strerror(errno));
            fclose(fp);
            free(labels);
            return EXIT_INCONCLUSIVE;
        }
        if (labels[t] == 1u) {
            run_class1_alu1(class1_iters);
        } else {
            run_class0_non_alu1(class0_iters);
        }
        if (clock_ns(CLOCK_MONOTONIC_RAW, &mono_end) != 0 || clock_ns(clk_id, &t_end) != 0) {
            fprintf(stderr, "ERROR: clock_gettime failed: %s\n", strerror(errno));
            fclose(fp);
            free(labels);
            return EXIT_INCONCLUSIVE;
        }
        uint64_t dur_ns = (mono_end >= mono_start) ? (mono_end - mono_start) : 0ULL;
        fprintf(fp, "%d,%u,%llu,%llu,%llu\n",
                t, (unsigned)labels[t],
                (unsigned long long)dur_ns,
                (unsigned long long)t_start,
                (unsigned long long)t_end);
    }

    int io_err = (fflush(fp) != 0 || ferror(fp) != 0);
    if (fclose(fp) != 0) {
        io_err = 1;
    }
    free(labels);
    if (io_err) {
        fprintf(stderr, "ERROR: Failed writing/closing '%s': %s\n", out_path, strerror(errno));
        return EXIT_INCONCLUSIVE;
    }
    return EXIT_OK;
}
