PYTHON ?= python3
CC ?= gcc
CFLAGS := -std=gnu11 -O2 -Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror
LABCTL := env/labctl.py
TOPO ?= smt
SMP ?= 1
REPEATS ?= 10
PERF_REPEATS ?= 30

BIN_DIR := bin
CORESCHED_BIN := $(BIN_DIR)/coresched_ctl
PROBE_BIN := $(BIN_DIR)/squip_probe
VICTIM_BIN := $(BIN_DIR)/victim_workload
PTP_BIN := $(BIN_DIR)/ptp_sync
ALL_BINS := $(CORESCHED_BIN) $(PROBE_BIN) $(VICTIM_BIN) $(PTP_BIN)

.PHONY: all build check-asm check-sanitizers analyze-secondary help host-setup host-kernel-sched-core preflight vms-build vms-reset vms-start vms-stop vms-status run-suite render-graphics lint test clean
.DEFAULT_GOAL := all

all: $(ALL_BINS)

build: $(ALL_BINS)

$(BIN_DIR):
	mkdir -p $(BIN_DIR)

$(CORESCHED_BIN): src/coresched_ctl.c | $(BIN_DIR)
	$(CC) $(CFLAGS) $< -o $@

$(PROBE_BIN): src/squip_probe.c | $(BIN_DIR)
	$(CC) $(CFLAGS) $< -o $@

$(VICTIM_BIN): src/victim_workload.c | $(BIN_DIR)
	$(CC) $(CFLAGS) $< -o $@

$(PTP_BIN): src/ptp_sync.c | $(BIN_DIR)
	$(CC) $(CFLAGS) $< -o $@

help:
	@echo "CoreSched-SQUIP-Auditor targets:"
	@echo "  make / make all               Compile C tools into bin/ (coresched_ctl, squip_probe, victim_workload, ptp_sync)"
	@echo "  make check-asm                Verify objdump -d preserves probe_once* and victim_workload ALU1/FP chains"
	@echo "  make check-sanitizers         Compile and smoke-test all C binaries under ASan + UBSan"
	@echo "  make analyze-secondary        Verify secondary SHA-256 manifest and generate secondary_meta_summary.csv"
	@echo "  make lint                     Run bash -n, optional shellcheck, py_compile, and C build checks"
	@echo "  make test                     Run all Python unittest suites (Modules 0-4 + hygiene)"
	@echo "  make clean                    Remove bin/, serial logs, and __pycache__"
	@echo "  [Bare-metal Debian 13]        python3 analysis/experiment_runner.py --help"
	@echo "  make host-setup               [Debian 13.8.0] Provision host packages, GRUB, and apt holds"
	@echo "  make host-kernel-sched-core   [Debian 13.8.0] Rebuild Debian linux-source-6.12 with CONFIG_SCHED_CORE=y"
	@echo "  make preflight                [Debian 13.8.0] Confine host slices, fix frequency, and audit invariants (sudo)"
	@echo "  make vms-build                [Debian 13.8.0] Build read-only Debian Trixie base image and CoW QCOW2 overlays"
	@echo "  make vms-reset                [Debian 13.8.0] Recreate fresh CoW overlays without rebuilding base image"
	@echo "  make vms-start TOPO=smt SMP=1 [Debian 13.8.0] Start victim & observer VMs"
	@echo "  make vms-stop                 [Debian 13.8.0] Gracefully shut down VMs and clean stale files"
	@echo "  make vms-status               [Debian 13.8.0] Show VM status, SSH reachability, and vCPU affinity"
	@echo "  make run-suite REPEATS=10     [Debian 13.8.0] Headless capture & analysis (B1-B8b x REPEATS, B9 x 30)"
	@echo "  make render-graphics          Render all summary PDFs, 8 infographics & local HTML gallery from data/"

check-asm: $(PROBE_BIN) $(VICTIM_BIN)
	$(PYTHON) -m unittest tests.test_squip_binaries.TestSquipBinaries.test_objdump_preserves_exact_alu1_probe_sequence tests.test_squip_binaries.TestSquipBinaries.test_objdump_preserves_victim_workload_chains -v

check-sanitizers:
	@set -e; \
	TDIR=$$(mktemp -d); \
	trap 'rm -rf "$$TDIR"' EXIT; \
	$(CC) -std=gnu11 -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer -Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror src/coresched_ctl.c -o "$$TDIR/coresched_ctl"; \
	$(CC) -std=gnu11 -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer -Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror src/squip_probe.c -o "$$TDIR/squip_probe"; \
	$(CC) -std=gnu11 -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer -Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror src/victim_workload.c -o "$$TDIR/victim_workload"; \
	$(CC) -std=gnu11 -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer -Wall -Wextra -Wpedantic -Wshadow -Wconversion -Werror src/ptp_sync.c -o "$$TDIR/ptp_sync"; \
	"$$TDIR/coresched_ctl" audit-self >/dev/null; \
	"$$TDIR/squip_probe" --timer rdtsc --mode observe --n 18 --samples 20 --out "$$TDIR/obs.csv"; \
	"$$TDIR/victim_workload" --trials 20 --class1-iters 50 --calibrate-equal-time --out "$$TDIR/lbl.csv"; \
	"$$TDIR/ptp_sync" --help >/dev/null; \
	echo "ASan+UBSan smoke checks passed."

analyze-secondary:
	$(PYTHON) analysis/contention_analyzer.py meta-summary \
		--secondary-dir data/raw/secondary \
		--out-csv data/processed/secondary_meta_summary.csv
	$(PYTHON) analysis/contention_analyzer.py analyze-run \
		--samples-csv data/raw/secondary/divide_and_surrender_timings_10k.csv \
		--mode unisolated \
		--permutations 1000 \
		--out-json data/processed/div_smt_welch_t_results.json

host-setup:
	./env/bootstrap_host.sh

host-kernel-sched-core:
	./env/build_sched_core_kernel.sh

preflight:
	sudo $(PYTHON) $(LABCTL) preflight

vms-build:
	$(PYTHON) $(LABCTL) build-vms

vms-reset:
	$(PYTHON) $(LABCTL) build-vms --reset-overlays

vms-start:
	$(PYTHON) $(LABCTL) start --topology $(TOPO) --smp $(SMP)

vms-stop:
	$(PYTHON) $(LABCTL) stop

vms-status:
	$(PYTHON) $(LABCTL) status

run-suite:
	./env/run_full_suite.sh --repeats $(REPEATS) --perf-repeats $(PERF_REPEATS)

render-graphics:
	./env/render_graphics.sh

lint: $(ALL_BINS)
	bash -n env/bootstrap_host.sh
	bash -n env/build_sched_core_kernel.sh
	bash -n env/run_full_suite.sh
	bash -n env/render_graphics.sh
	@if command -v shellcheck >/dev/null 2>&1; then \
		shellcheck env/bootstrap_host.sh env/build_sched_core_kernel.sh env/run_full_suite.sh env/render_graphics.sh; \
	else \
		echo "shellcheck not installed; skipping shellcheck."; \
	fi
	$(PYTHON) -m py_compile env/labctl.py analysis/trace_overlap_verifier.py analysis/contention_analyzer.py analysis/experiment_runner.py analysis/infographic_generator.py tests/*.py

test: $(ALL_BINS)
	$(PYTHON) -m unittest discover -s tests -v

clean:
	rm -rf $(BIN_DIR)
	rm -f vms/logs/*.log
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
