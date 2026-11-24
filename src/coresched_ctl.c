/*
 * coresched_ctl.c — Module 1: Deterministic Linux Core Scheduling Controller & Auditor
 *
 * Enforces PR_SCHED_CORE_SCOPE_THREAD_GROUP across every thread in /proc/<PID>/task/<TID>
 * and audits all worker/vCPU threads via PR_SCHED_CORE_GET, preventing the silent
 * empty-$PID and PIDTYPE_PID unisolated-vCPU failures observed in preliminary runs.
 *
 * Exit codes (3-state contract):
 *   0 = Isolation verified (zero 0x0 leaks, distinct non-zero domain cookies A != B)
 *   1 = Isolation violation detected (any 0x0 thread, A == B, or intra-domain mismatch)
 *   2 = Operational / cannot-tell error (bad args, dead PID, EPERM/ENOSYS/EINVAL)
 */

#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <limits.h>
#include <linux/prctl.h>
#include <sched.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#ifndef PR_SCHED_CORE
#define PR_SCHED_CORE 62
#define PR_SCHED_CORE_GET 0
#define PR_SCHED_CORE_CREATE 1
#define PR_SCHED_CORE_SHARE_TO 2
#define PR_SCHED_CORE_SHARE_FROM 3
#define PR_SCHED_CORE_SCOPE_THREAD 0
#define PR_SCHED_CORE_SCOPE_THREAD_GROUP 1
#endif

#define EXIT_PASS 0
#define EXIT_VIOLATION 1
#define EXIT_INCONCLUSIVE 2

typedef struct {
    pid_t pid;
    pid_t tid;
    char role[16];
    char comm[128];
    bool is_vcpu;
    int cpu;
    uint64_t cookie;
} ThreadRecord;

typedef struct {
    ThreadRecord *items;
    size_t count;
    size_t capacity;
} ThreadList;

typedef struct {
    char **items;
    size_t count;
    size_t capacity;
} StringList;

static void thread_list_free(ThreadList *list) {
    free(list->items);
    list->items = NULL;
    list->count = 0;
    list->capacity = 0;
}

static int thread_list_push(ThreadList *list, const ThreadRecord *rec) {
    if (list->count == list->capacity) {
        if (list->capacity > SIZE_MAX / 2 / sizeof(ThreadRecord)) {
            errno = ENOMEM;
            return -1;
        }
        size_t new_cap = list->capacity == 0 ? 16 : list->capacity * 2;
        ThreadRecord *tmp = realloc(list->items, new_cap * sizeof(ThreadRecord));
        if (!tmp) {
            return -1;
        }
        list->items = tmp;
        list->capacity = new_cap;
    }
    list->items[list->count++] = *rec;
    return 0;
}

static void string_list_free(StringList *list) {
    for (size_t i = 0; i < list->count; ++i) {
        free(list->items[i]);
    }
    free(list->items);
    list->items = NULL;
    list->count = 0;
    list->capacity = 0;
}

static int string_list_push(StringList *list, const char *msg) {
    if (list->count == list->capacity) {
        if (list->capacity > SIZE_MAX / 2 / sizeof(char *)) {
            errno = ENOMEM;
            return -1;
        }
        size_t new_cap = list->capacity == 0 ? 8 : list->capacity * 2;
        char **tmp = realloc(list->items, new_cap * sizeof(char *));
        if (!tmp) {
            return -1;
        }
        list->items = tmp;
        list->capacity = new_cap;
    }
    size_t len = strlen(msg) + 1;
    char *copy = malloc(len);
    if (!copy) {
        return -1;
    }
    memcpy(copy, msg, len);
    list->items[list->count++] = copy;
    return 0;
}

static int parse_positive_pid(const char *arg, pid_t *out_pid) {
    if (!arg || arg[0] == '\0') {
        return -1;
    }
    for (const char *p = arg; *p != '\0'; ++p) {
        if (!isdigit((unsigned char)*p)) {
            return -1;
        }
    }
    errno = 0;
    char *endptr = NULL;
    long val = strtol(arg, &endptr, 10);
    if (errno != 0 || !endptr || *endptr != '\0' || val <= 0 || val > INT_MAX) {
        return -1;
    }
    *out_pid = (pid_t)val;
    return 0;
}

static int check_pid_alive(pid_t pid) {
    if (kill(pid, 0) == 0) {
        return 0;
    }
    if (errno == EPERM) {
        /* Process exists even if unprivileged caller lacks signal rights. */
        return 0;
    }
    return -1;
}

static void read_thread_comm(pid_t pid, pid_t tid, char *buf, size_t buf_sz) {
    char path[128];
    snprintf(path, sizeof(path), "/proc/%d/task/%d/comm", (int)pid, (int)tid);
    FILE *fp = fopen(path, "r");
    if (!fp) {
        snprintf(buf, buf_sz, "unknown");
        return;
    }
    if (!fgets(buf, (int)buf_sz, fp)) {
        snprintf(buf, buf_sz, "unknown");
        fclose(fp);
        return;
    }
    fclose(fp);
    size_t len = strlen(buf);
    while (len > 0 && (buf[len - 1] == '\n' || buf[len - 1] == '\r')) {
        buf[--len] = '\0';
    }
    if (len == 0) {
        snprintf(buf, buf_sz, "unknown");
    }
}

static int read_thread_psr(pid_t pid, pid_t tid) {
    char path[128];
    snprintf(path, sizeof(path), "/proc/%d/task/%d/stat", (int)pid, (int)tid);
    FILE *fp = fopen(path, "r");
    if (!fp) {
        return -1;
    }
    char line[2048];
    if (!fgets(line, sizeof(line), fp)) {
        fclose(fp);
        return -1;
    }
    fclose(fp);

    /* Find the final ')' closing comm so spaces/parens inside comm never misalign fields. */
    char *rparen = strrchr(line, ')');
    if (!rparen || rparen[1] == '\0') {
        return -1;
    }
    char *cursor = rparen + 1;
    while (*cursor == ' ') {
        ++cursor;
    }
    /* Token 0 after ')' is state (field 3); field 39 (processor/psr) is token index 36. */
    int idx = 0;
    char *saveptr = NULL;
    for (char *tok = strtok_r(cursor, " \t\r\n", &saveptr); tok != NULL;
         tok = strtok_r(NULL, " \t\r\n", &saveptr)) {
        if (idx == 36) {
            char *endp = NULL;
            errno = 0;
            long psr = strtol(tok, &endp, 10);
            if (errno == 0 && endp && *endp == '\0' && psr >= 0 && psr <= INT_MAX) {
                return (int)psr;
            }
            return -1;
        }
        ++idx;
    }
    return -1;
}

static int get_tid_cookie(pid_t tid, uint64_t *out_cookie) {
    uint64_t raw_cookie = 0ULL;
    /* Kernel requires PR_SCHED_CORE_SCOPE_THREAD for GET and non-NULL uaddr. */
    if (prctl(PR_SCHED_CORE, (unsigned long)PR_SCHED_CORE_GET, (unsigned long)tid,
              (unsigned long)PR_SCHED_CORE_SCOPE_THREAD, (unsigned long)&raw_cookie) != 0) {
        return -1;
    }
    *out_cookie = raw_cookie;
    return 0;
}

static int enumerate_tids(pid_t pid, pid_t **out_tids, size_t *out_count) {
    char task_dir[128];
    snprintf(task_dir, sizeof(task_dir), "/proc/%d/task", (int)pid);
    DIR *dir = opendir(task_dir);
    if (!dir) {
        return -1;
    }

    size_t cap = 16;
    size_t count = 0;
    pid_t *tids = malloc(cap * sizeof(pid_t));
    if (!tids) {
        closedir(dir);
        errno = ENOMEM;
        return -1;
    }

    struct dirent *ent = NULL;
    while ((ent = readdir(dir)) != NULL) {
        if (ent->d_name[0] == '.') {
            continue;
        }
        pid_t tid = 0;
        if (parse_positive_pid(ent->d_name, &tid) != 0) {
            continue;
        }
        if (count == cap) {
            if (cap > SIZE_MAX / 2 / sizeof(pid_t)) {
                free(tids);
                closedir(dir);
                errno = ENOMEM;
                return -1;
            }
            cap *= 2;
            pid_t *tmp = realloc(tids, cap * sizeof(pid_t));
            if (!tmp) {
                free(tids);
                closedir(dir);
                errno = ENOMEM;
                return -1;
            }
            tids = tmp;
        }
        tids[count++] = tid;
    }
    closedir(dir);

    if (count == 0) {
        free(tids);
        errno = ESRCH;
        return -1;
    }

    /* Sort TIDs deterministically for reproducible audit JSON output. */
    for (size_t i = 0; i < count; ++i) {
        for (size_t j = i + 1; j < count; ++j) {
            if (tids[j] < tids[i]) {
                pid_t tmp = tids[i];
                tids[i] = tids[j];
                tids[j] = tmp;
            }
        }
    }

    *out_tids = tids;
    *out_count = count;
    return 0;
}

static int apply_domain_cookie(pid_t pid, int scope) {
    /*
     * Per prctl(2) and Linux kernel/sched/core_sched.c (sched_core_share_pid):
     * arg5 MUST be explicit 0UL. PR_SCHED_CORE_CREATE allocates a fresh cookie
     * on `pid` (and atomically iterates PIDTYPE_TGID when scope is THREAD_GROUP)
     * without polluting the caller's own core_cookie.
     */
    return prctl(PR_SCHED_CORE, (unsigned long)PR_SCHED_CORE_CREATE, (unsigned long)pid,
                 (unsigned long)scope, 0UL);
}

static int share_domain_cookie(pid_t src_pid, pid_t dst_pid, int scope) {
    if (apply_domain_cookie(src_pid, scope) != 0) {
        return -1;
    }
    /*
     * Perform SHARE_FROM + SHARE_TO inside a short-lived forked child so
     * coresched_ctl itself never retains src_pid's core_cookie across
     * subsequent operations or audit phases.
     */
    pid_t child = fork();
    if (child < 0) {
        return -1;
    }
    if (child == 0) {
        if (prctl(PR_SCHED_CORE, (unsigned long)PR_SCHED_CORE_SHARE_FROM,
                  (unsigned long)src_pid, (unsigned long)PR_SCHED_CORE_SCOPE_THREAD, 0UL) != 0) {
            _exit(errno > 0 && errno < 128 ? errno : EPERM);
        }
        if (prctl(PR_SCHED_CORE, (unsigned long)PR_SCHED_CORE_SHARE_TO,
                  (unsigned long)dst_pid, (unsigned long)scope, 0UL) != 0) {
            _exit(errno > 0 && errno < 128 ? errno : EPERM);
        }
        _exit(0);
    }

    int status = 0;
    while (waitpid(child, &status, 0) < 0) {
        if (errno != EINTR) {
            return -1;
        }
    }
    if (WIFEXITED(status) && WEXITSTATUS(status) == 0) {
        return 0;
    }
    if (WIFEXITED(status)) {
        errno = WEXITSTATUS(status);
    } else {
        errno = EINTR;
    }
    return -1;
}

static bool is_qemu_vcpu_comm(const char *comm) {
    if (strncmp(comm, "CPU ", 4) != 0) {
        return false;
    }
    const char *p = comm + 4;
    if (!isdigit((unsigned char)*p)) {
        return false;
    }
    while (isdigit((unsigned char)*p)) {
        ++p;
    }
    return strcmp(p, "/KVM") == 0;
}

static int collect_process_threads(pid_t pid, const char *role, ThreadList *list) {
    pid_t *tids = NULL;
    size_t tid_count = 0;
    if (enumerate_tids(pid, &tids, &tid_count) != 0) {
        return -1;
    }
    size_t collected = 0;
    for (size_t i = 0; i < tid_count; ++i) {
        ThreadRecord rec;
        memset(&rec, 0, sizeof(rec));
        rec.pid = pid;
        rec.tid = tids[i];
        snprintf(rec.role, sizeof(rec.role), "%s", role);
        read_thread_comm(pid, tids[i], rec.comm, sizeof(rec.comm));
        rec.is_vcpu = is_qemu_vcpu_comm(rec.comm);
        rec.cpu = read_thread_psr(pid, tids[i]);
        if (get_tid_cookie(tids[i], &rec.cookie) != 0) {
            int saved = errno;
            /* Ephemeral worker threads (e.g., QEMU pool workers) may exit mid-walk. */
            if (saved == ESRCH && tids[i] != pid && check_pid_alive(pid) == 0) {
                continue;
            }
            free(tids);
            errno = saved;
            return -1;
        }
        if (thread_list_push(list, &rec) != 0) {
            free(tids);
            errno = ENOMEM;
            return -1;
        }
        ++collected;
    }
    free(tids);
    if (collected == 0) {
        errno = ESRCH;
        return -1;
    }
    return 0;
}

static void write_json_escaped(FILE *fp, const char *s) {
    fputc('"', fp);
    for (const unsigned char *p = (const unsigned char *)s; *p != '\0'; ++p) {
        switch (*p) {
            case '"':
                fputs("\\\"", fp);
                break;
            case '\\':
                fputs("\\\\", fp);
                break;
            case '\b':
                fputs("\\b", fp);
                break;
            case '\f':
                fputs("\\f", fp);
                break;
            case '\n':
                fputs("\\n", fp);
                break;
            case '\r':
                fputs("\\r", fp);
                break;
            case '\t':
                fputs("\\t", fp);
                break;
            default:
                if (*p < 0x20 || *p >= 0x80) {
                    fprintf(fp, "\\u%04x", *p);
                } else {
                    fputc(*p, fp);
                }
        }
    }
    fputc('"', fp);
}

static int write_audit_json(const char *out_path, const char *mode, const char *scope_str,
                            int auditor_cpu, pid_t victim_pid, pid_t observer_pid,
                            uint64_t victim_cookie, uint64_t observer_cookie,
                            const ThreadList *threads, const StringList *violations,
                            int exit_code) {
    FILE *fp = stdout;
    bool close_fp = false;
    if (out_path && strcmp(out_path, "-") != 0) {
        fp = fopen(out_path, "w");
        if (!fp) {
            return -1;
        }
        close_fp = true;
    }

    size_t vcpu_count = 0;
    for (size_t i = 0; i < threads->count; ++i) {
        if (threads->items[i].is_vcpu) {
            ++vcpu_count;
        }
    }

    fprintf(fp, "{\n");
    fprintf(fp, "  \"schema_version\": 1,\n");
    fprintf(fp, "  \"mode\": ");
    write_json_escaped(fp, mode);
    fprintf(fp, ",\n");
    fprintf(fp, "  \"scope\": ");
    write_json_escaped(fp, scope_str);
    fprintf(fp, ",\n");
    fprintf(fp, "  \"auditor_cpu\": %d,\n", auditor_cpu);
    fprintf(fp, "  \"victim_pid\": %d,\n", (int)victim_pid);
    fprintf(fp, "  \"observer_pid\": %d,\n", (int)observer_pid);
    fprintf(fp, "  \"victim_cookie_hex\": \"0x%llx\",\n", (unsigned long long)victim_cookie);
    fprintf(fp, "  \"observer_cookie_hex\": \"0x%llx\",\n", (unsigned long long)observer_cookie);
    fprintf(fp, "  \"vcpu_thread_count\": %zu,\n", vcpu_count);
    fprintf(fp, "  \"all_checks_passed\": %s,\n",
            (exit_code == EXIT_PASS) ? "true" : "false");
    fprintf(fp, "  \"exit_code\": %d,\n", exit_code);

    fprintf(fp, "  \"violations\": [");
    for (size_t i = 0; i < violations->count; ++i) {
        if (i == 0) {
            fputc('\n', fp);
        }
        fprintf(fp, "    ");
        write_json_escaped(fp, violations->items[i]);
        if (i + 1 < violations->count) {
            fputc(',', fp);
        }
        fputc('\n', fp);
    }
    fprintf(fp, "%s],\n", violations->count > 0 ? "  " : "");

    fprintf(fp, "  \"threads\": [\n");
    for (size_t i = 0; i < threads->count; ++i) {
        const ThreadRecord *t = &threads->items[i];
        fprintf(fp,
                "    {\"pid\": %d, \"tid\": %d, \"role\": ",
                (int)t->pid, (int)t->tid);
        write_json_escaped(fp, t->role);
        fprintf(fp, ", \"comm\": ");
        write_json_escaped(fp, t->comm);
        fprintf(fp, ", \"is_vcpu\": %s, \"cpu\": %d, \"cookie_hex\": \"0x%llx\"}%s\n",
                t->is_vcpu ? "true" : "false",
                t->cpu, (unsigned long long)t->cookie,
                (i + 1 < threads->count) ? "," : "");
    }
    fprintf(fp, "  ]\n");
    fprintf(fp, "}\n");

    int io_err = (fflush(fp) != 0 || ferror(fp) != 0);
    if (close_fp && fclose(fp) != 0) {
        io_err = 1;
    }
    return io_err ? -1 : 0;
}

static int evaluate_domain_audit(const ThreadList *threads, pid_t victim_pid, pid_t observer_pid,
                                 bool require_vcpu, bool expect_shared,
                                 uint64_t *out_victim_cookie, uint64_t *out_observer_cookie,
                                 StringList *violations) {
    uint64_t v_cookie = 0;
    uint64_t o_cookie = 0;
    bool v_seen = false;
    bool o_seen = false;
    size_t v_vcpu = 0;
    size_t o_vcpu = 0;
    char msg[256];

    for (size_t i = 0; i < threads->count; ++i) {
        const ThreadRecord *t = &threads->items[i];
        if (t->cookie == 0ULL) {
            snprintf(msg, sizeof(msg),
                     "Thread tid=%d (%s, role=%s) has unprotected cookie 0x0",
                     (int)t->tid, t->comm, t->role);
            if (string_list_push(violations, msg) != 0) {
                return -1;
            }
        }
        if (t->pid == victim_pid && strcmp(t->role, "victim") == 0) {
            if (t->is_vcpu) {
                ++v_vcpu;
            }
            if (!v_seen) {
                v_cookie = t->cookie;
                v_seen = true;
            } else if (t->cookie != v_cookie) {
                snprintf(msg, sizeof(msg),
                         "Victim intra-domain cookie mismatch on tid=%d (%s): 0x%llx != 0x%llx",
                         (int)t->tid, t->comm, (unsigned long long)t->cookie,
                         (unsigned long long)v_cookie);
                if (string_list_push(violations, msg) != 0) {
                    return -1;
                }
            }
        } else if (t->pid == observer_pid && strcmp(t->role, "observer") == 0) {
            if (t->is_vcpu) {
                ++o_vcpu;
            }
            if (!o_seen) {
                o_cookie = t->cookie;
                o_seen = true;
            } else if (t->cookie != o_cookie) {
                snprintf(msg, sizeof(msg),
                         "Observer intra-domain cookie mismatch on tid=%d (%s): 0x%llx != 0x%llx",
                         (int)t->tid, t->comm, (unsigned long long)t->cookie,
                         (unsigned long long)o_cookie);
                if (string_list_push(violations, msg) != 0) {
                    return -1;
                }
            }
        }
    }

    if (require_vcpu && v_vcpu == 0) {
        if (string_list_push(violations, "Victim process has zero CPU <N>/KVM vCPU threads (--require-vcpu).") != 0) {
            return -1;
        }
    }
    if (require_vcpu && o_vcpu == 0) {
        if (string_list_push(violations, "Observer process has zero CPU <N>/KVM vCPU threads (--require-vcpu).") != 0) {
            return -1;
        }
    }

    /* Check cross-domain cookie overlap across all (victim, observer) thread pairs. */
    if (!expect_shared) {
        bool collision_reported = false;
        for (size_t i = 0; i < threads->count && !collision_reported; ++i) {
            const ThreadRecord *tv = &threads->items[i];
            if (tv->pid != victim_pid || strcmp(tv->role, "victim") != 0 || tv->cookie == 0ULL) {
                continue;
            }
            for (size_t j = 0; j < threads->count; ++j) {
                const ThreadRecord *to = &threads->items[j];
                if (to->pid != observer_pid || strcmp(to->role, "observer") != 0 || to->cookie == 0ULL) {
                    continue;
                }
                if (tv->cookie == to->cookie) {
                    snprintf(msg, sizeof(msg),
                             "Cross-domain cookie collision: victim tid=%d and observer tid=%d share 0x%llx",
                             (int)tv->tid, (int)to->tid, (unsigned long long)tv->cookie);
                    if (string_list_push(violations, msg) != 0) {
                        return -1;
                    }
                    collision_reported = true;
                    break;
                }
            }
        }
    } else if (v_seen && o_seen && v_cookie != 0ULL && o_cookie != 0ULL && v_cookie != o_cookie) {
        snprintf(msg, sizeof(msg),
                 "Expected shared domain cookie, but victim (0x%llx) != observer (0x%llx)",
                 (unsigned long long)v_cookie, (unsigned long long)o_cookie);
        if (string_list_push(violations, msg) != 0) {
            return -1;
        }
    }

    *out_victim_cookie = v_cookie;
    *out_observer_cookie = o_cookie;
    return 0;
}

static const char *sched_core_err_hint(int err) {
    if (err == EINVAL) {
        return " (hint: running kernel may lack CONFIG_SCHED_CORE=y)";
    }
    return "";
}

static void print_usage(const char *prog) {
    fprintf(stderr,
            "Usage:\n"
            "  %s isolate --victim <PID> --observer <PID> [--scope thread-group|thread] [--require-vcpu] [--out <json>]\n"
            "  %s share   --victim <PID> --observer <PID> [--scope thread-group|thread] [--require-vcpu] [--out <json>]\n"
            "  %s audit   --victim <PID> --observer <PID> [--require-vcpu] [--out <json>]\n"
            "  %s audit-self [--out <json>]\n",
            prog, prog, prog, prog);
}

int main(int argc, char **argv) {
    const char *prog = (argc > 0 && argv && argv[0]) ? argv[0] : "coresched_ctl";
    if (argc < 2) {
        print_usage(prog);
        return EXIT_INCONCLUSIVE;
    }

    const char *mode = argv[1];
    if (strcmp(mode, "-h") == 0 || strcmp(mode, "--help") == 0) {
        print_usage(prog);
        return EXIT_PASS;
    }

    int auditor_cpu = sched_getcpu();

    if (strcmp(mode, "audit-self") == 0) {
        const char *out_path = "-";
        for (int i = 2; i < argc; ++i) {
            if (strcmp(argv[i], "--out") == 0 && i + 1 < argc) {
                out_path = argv[++i];
            } else {
                print_usage(prog);
                return EXIT_INCONCLUSIVE;
            }
        }
        ThreadList threads = {0};
        StringList violations = {0};
        pid_t self_pid = getpid();
        if (collect_process_threads(self_pid, "self", &threads) != 0) {
            int saved = errno;
            fprintf(stderr, "ERROR: Failed to inspect self threads: %s%s\n",
                    strerror(saved), sched_core_err_hint(saved));
            thread_list_free(&threads);
            return EXIT_INCONCLUSIVE;
        }
        uint64_t self_cookie = threads.count > 0 ? threads.items[0].cookie : 0ULL;
        int rc = write_audit_json(out_path, "audit-self", "read-only", auditor_cpu,
                                  self_pid, self_pid, self_cookie, self_cookie,
                                  &threads, &violations, EXIT_PASS);
        thread_list_free(&threads);
        string_list_free(&violations);
        if (rc != 0) {
            fprintf(stderr, "ERROR: Failed to write audit JSON to '%s': %s\n",
                    out_path, strerror(errno));
            return EXIT_INCONCLUSIVE;
        }
        return EXIT_PASS;
    }

    bool do_isolate = (strcmp(mode, "isolate") == 0);
    bool do_share = (strcmp(mode, "share") == 0);
    bool do_audit = (strcmp(mode, "audit") == 0);
    if (!do_isolate && !do_share && !do_audit) {
        fprintf(stderr, "ERROR: Unknown subcommand '%s'\n", mode);
        print_usage(prog);
        return EXIT_INCONCLUSIVE;
    }

    const char *victim_str = NULL;
    const char *observer_str = NULL;
    const char *scope_str = "thread-group";
    const char *out_path = "-";
    bool require_vcpu = false;

    for (int i = 2; i < argc; ++i) {
        if (strcmp(argv[i], "--victim") == 0 && i + 1 < argc) {
            victim_str = argv[++i];
        } else if (strcmp(argv[i], "--observer") == 0 && i + 1 < argc) {
            observer_str = argv[++i];
        } else if ((do_isolate || do_share) && strcmp(argv[i], "--scope") == 0 && i + 1 < argc) {
            scope_str = argv[++i];
        } else if (strcmp(argv[i], "--require-vcpu") == 0) {
            require_vcpu = true;
        } else if (strcmp(argv[i], "--out") == 0 && i + 1 < argc) {
            out_path = argv[++i];
        } else {
            fprintf(stderr, "ERROR: Invalid or incomplete option '%s'\n", argv[i]);
            return EXIT_INCONCLUSIVE;
        }
    }

    pid_t victim_pid = 0;
    pid_t observer_pid = 0;
    if (parse_positive_pid(victim_str, &victim_pid) != 0 ||
        parse_positive_pid(observer_str, &observer_pid) != 0) {
        fprintf(stderr, "ERROR: Victim and observer PIDs must be strictly positive integers.\n");
        return EXIT_INCONCLUSIVE;
    }

    int scope = PR_SCHED_CORE_SCOPE_THREAD_GROUP;
    if (strcmp(scope_str, "thread-group") == 0) {
        scope = PR_SCHED_CORE_SCOPE_THREAD_GROUP;
    } else if (strcmp(scope_str, "thread") == 0) {
        scope = PR_SCHED_CORE_SCOPE_THREAD;
    } else {
        fprintf(stderr, "ERROR: Invalid --scope '%s' (expected 'thread-group' or 'thread').\n",
                scope_str);
        return EXIT_INCONCLUSIVE;
    }

    if (check_pid_alive(victim_pid) != 0) {
        fprintf(stderr, "ERROR: Victim PID %d is not alive (%s).\n",
                (int)victim_pid, strerror(errno));
        return EXIT_INCONCLUSIVE;
    }
    if (check_pid_alive(observer_pid) != 0) {
        fprintf(stderr, "ERROR: Observer PID %d is not alive (%s).\n",
                (int)observer_pid, strerror(errno));
        return EXIT_INCONCLUSIVE;
    }

    if (do_isolate) {
        if (victim_pid == observer_pid) {
            fprintf(stderr, "ERROR: Cannot assign distinct isolation cookies to identical PID %d.\n",
                    (int)victim_pid);
            return EXIT_INCONCLUSIVE;
        }
        if (apply_domain_cookie(victim_pid, scope) != 0) {
            int saved = errno;
            fprintf(stderr, "ERROR: Failed applying PR_SCHED_CORE to victim PID %d: %s%s\n",
                    (int)victim_pid, strerror(saved), sched_core_err_hint(saved));
            return EXIT_INCONCLUSIVE;
        }
        if (apply_domain_cookie(observer_pid, scope) != 0) {
            int saved = errno;
            fprintf(stderr, "ERROR: Failed applying PR_SCHED_CORE to observer PID %d: %s%s\n",
                    (int)observer_pid, strerror(saved), sched_core_err_hint(saved));
            return EXIT_INCONCLUSIVE;
        }
    } else if (do_share) {
        if (victim_pid == observer_pid) {
            fprintf(stderr, "ERROR: Victim and observer PIDs must be distinct for share (%d).\n",
                    (int)victim_pid);
            return EXIT_INCONCLUSIVE;
        }
        if (share_domain_cookie(victim_pid, observer_pid, scope) != 0) {
            int saved = errno;
            fprintf(stderr, "ERROR: Failed sharing PR_SCHED_CORE cookie from %d to %d: %s%s\n",
                    (int)victim_pid, (int)observer_pid, strerror(saved), sched_core_err_hint(saved));
            return EXIT_INCONCLUSIVE;
        }
    }

    ThreadList threads = {0};
    StringList violations = {0};

    if (collect_process_threads(victim_pid, "victim", &threads) != 0) {
        int saved = errno;
        fprintf(stderr, "ERROR: Failed auditing victim PID %d threads: %s%s\n",
                (int)victim_pid, strerror(saved), sched_core_err_hint(saved));
        thread_list_free(&threads);
        return EXIT_INCONCLUSIVE;
    }
    if (collect_process_threads(observer_pid, "observer", &threads) != 0) {
        int saved = errno;
        fprintf(stderr, "ERROR: Failed auditing observer PID %d threads: %s%s\n",
                (int)observer_pid, strerror(saved), sched_core_err_hint(saved));
        thread_list_free(&threads);
        return EXIT_INCONCLUSIVE;
    }

    uint64_t v_cookie = 0;
    uint64_t o_cookie = 0;
    if (evaluate_domain_audit(&threads, victim_pid, observer_pid, require_vcpu, do_share,
                              &v_cookie, &o_cookie, &violations) != 0) {
        fprintf(stderr, "ERROR: Out of memory during domain audit.\n");
        thread_list_free(&threads);
        string_list_free(&violations);
        return EXIT_INCONCLUSIVE;
    }

    int exit_code = (violations.count == 0) ? EXIT_PASS : EXIT_VIOLATION;
    if (write_audit_json(out_path, mode, (do_isolate || do_share) ? scope_str : "read-only",
                         auditor_cpu, victim_pid, observer_pid,
                         v_cookie, o_cookie, &threads, &violations, exit_code) != 0) {
        fprintf(stderr, "ERROR: Failed writing audit JSON to '%s': %s\n",
                out_path, strerror(errno));
        thread_list_free(&threads);
        string_list_free(&violations);
        return EXIT_INCONCLUSIVE;
    }

    thread_list_free(&threads);
    string_list_free(&violations);
    return exit_code;
}
