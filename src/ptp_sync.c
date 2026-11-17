/*
 * ptp_sync.c — Minimal KVM Guest PTP Clock Synchroniser
 *
 * Reads the KVM host hardware-backed PTP clock (`/dev/ptp0` exposed via the
 * `ptp_kvm` kernel module) and steps CLOCK_REALTIME to sub-microsecond parity
 * with the hypervisor host before cross-VM timing measurements.
 *
 * Exit codes:
 *   0 = Synchronised CLOCK_REALTIME from PTP device
 *   2 = Operational error / PTP device unavailable (fails closed without aborting host)
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define EXIT_OK 0
#define EXIT_INCONCLUSIVE 2

/* Linux POSIX dynamic clock ID encoding from file descriptor: (~fd << 3) | 3. */
#define FD_TO_CLOCKID(fd) ((clockid_t)((((unsigned int)(fd)) ^ ~0U) << 3 | 3U))

int main(int argc, char **argv) {
    const char *dev_path = "/dev/ptp0";
    if (argc == 2 && (strcmp(argv[1], "-h") == 0 || strcmp(argv[1], "--help") == 0)) {
        printf("Usage: %s [--device /dev/ptp0]\n", argv[0]);
        return EXIT_OK;
    }
    if (argc == 3 && strcmp(argv[1], "--device") == 0) {
        dev_path = argv[2];
    } else if (argc != 1) {
        fprintf(stderr, "Usage: %s [--device /dev/ptp0]\n", argc > 0 ? argv[0] : "ptp_sync");
        return EXIT_INCONCLUSIVE;
    }

    int fd = open(dev_path, O_RDONLY);
    if (fd < 0) {
        fprintf(stderr, "ERROR: Cannot open %s: %s\n", dev_path, strerror(errno));
        return EXIT_INCONCLUSIVE;
    }

    struct timespec ptp_ts = {0, 0};
    clockid_t ptp_clk = FD_TO_CLOCKID(fd);
    if (clock_gettime(ptp_clk, &ptp_ts) != 0) {
        int saved = errno;
        close(fd);
        fprintf(stderr, "ERROR: clock_gettime(%s) failed: %s\n", dev_path, strerror(saved));
        return EXIT_INCONCLUSIVE;
    }

    struct timespec before_ts = {0, 0};
    clock_gettime(CLOCK_REALTIME, &before_ts);

    if (clock_settime(CLOCK_REALTIME, &ptp_ts) != 0) {
        int saved = errno;
        close(fd);
        fprintf(stderr, "ERROR: clock_settime(CLOCK_REALTIME) failed: %s\n", strerror(saved));
        return EXIT_INCONCLUSIVE;
    }

    close(fd);
    double before_s = (double)before_ts.tv_sec + (double)before_ts.tv_nsec * 1e-9;
    double ptp_s = (double)ptp_ts.tv_sec + (double)ptp_ts.tv_nsec * 1e-9;
    printf("ptp_synced=true device=%s offset_ms=%.6f\n", dev_path, (ptp_s - before_s) * 1000.0);
    return EXIT_OK;
}
