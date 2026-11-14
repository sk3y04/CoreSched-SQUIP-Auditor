# Lab-as-Code Provisioning (`env/`)

The `env/` directory provides deterministic, headless Debian 13 ("Trixie", Linux 6.12 LTS) host and KVM/QEMU guest provisioning for evaluating AMD Zen 3 SQUIP contention (`CVE-2021-46778` / `AMD-SB-1039`) and Linux Core Scheduling (`PR_SCHED_CORE`).

---

## 1. Architecture & Engineering Rationale

- **`Makefile`** (`../Makefile`) as the single operational front door.
- **`env/lab.toml`** as the single source of truth for CPU topology IDs, GRUB flags, VM sizing, SSH ports, and manifest paths, parsed via Python 3 standard-library `tomllib`.
- **`env/bootstrap_host.sh`** to install and `apt-mark hold`-lock QEMU/KVM tooling and the Debian APT scientific Python stack (`python3-numpy`, `python3-scipy`, `python3-pandas`, `python3-sklearn`, `python3-matplotlib` — omitting `pip`/`venv` to prevent unpinned drift while keeping guest VMs C-only).
- **`env/labctl.py`** as a pure-Python standard-library CLI (`preflight`, `build-vms`, `start`, `stop`, `status`).
- **Direct `qemu-system-x86_64` invocation** (no `libvirt`, `virt-manager`, or configuration-management daemons) so no intermediary daemon sits between the auditor and the QEMU `PID`/`TID` hierarchy tagged by `prctl(PR_SCHED_CORE)`.

### Design Choices
- **Kernel & Scheduler Predictability:** Targets Linux 6.12 LTS with `CONFIG_HZ=250` (4.00 ms tick) and `EEVDF`. If your running kernel leaves `CONFIG_SCHED_CORE` unset, [`env/build_sched_core_kernel.sh`](build_sched_core_kernel.sh) (`make host-kernel-sched-core`) rebuilds Debian's `linux-source-6.12` from `/boot/config-$(uname -r)` with `CONFIG_SCHED_CORE=y` and saves `env/manifests/kernel_sched_core_config.diff`.
- **Headless Operation:** Desktop compositors inject periodic wakeups across integer scheduler queues; both host and KVM guests run CLI-only.
- **No `isolcpus=`:** `isolcpus` detaches test CPUs from standard EEVDF load balancing and distorts Core Scheduling's forced-idle sibling selection. Instead, `irqaffinity` and runtime `systemctl set-property` confinement on `system.slice` and `user.slice` move housekeeping and IRQs to designated housekeeping CPUs while keeping normal EEVDF + `PR_SCHED_CORE` semantics intact.

---

## 2. Bare-Metal Host Prerequisites (Debian 13 "Trixie")

> See [`env/HOST_INSTALL.md`](HOST_INSTALL.md) for the complete bare-metal installation walkthrough (`debootstrap` + `chroot` and `netinst.iso`).

Install headless **Debian 13 ("Trixie")** in UEFI mode on the target workstation:

1. **Partitioning:** Dedicated EFI System Partition (`1 GiB`, FAT32), dedicated root partition (`ext4`, `>= 50 GiB`), and **0 GB swap** (eliminates page-fault and `kswapd` timing jitter during nanosecond probes).
2. **Software selection (`tasksel`):** Uncheck all desktop environments and install strictly `SSH server` and `standard system utilities`.
3. **Operator privileges:** Leave the root password blank during installation (or add your non-root user to `sudo` and `kvm` via `./env/bootstrap_host.sh <username>`).
4. **Customize [`env/lab.toml`](lab.toml):** Inspect your host topology via `lscpu -e` and update `victim_primary`, `observer_presets`, `housekeeping_cpus`, `expected_smt_siblings`, and `l3_same_domain_cpus` to match your CPU layout.

---

## 3. Default Topology Layout (`env/lab.toml` Example: 16C/32T Zen 3)

| Role | Default Logical CPU(s) | Purpose |
| --- | --- | --- |
| Victim Primary (`CPU 0/KVM`) | `7` | Target physical Zen 3 core (`ALU1` / Scheduler 1 queue). |
| Observer `smt` preset (`CPU 0/KVM`) | `23` | SMT sibling on the same physical core as CPU 7 (primary contention & forced-idle target). |
| Observer `same_l3` preset (`CPU 0/KVM`) | `6` (sibling `22`) | Separate physical core in the same L3 cache domain (negative control). |
| Observer `cross_ccx` preset (`CPU 0/KVM`) | `8` | Separate CCX and L3 domain (system-wide noise floor control). |
| Host Housekeeping & IRQs | `0-5,9-21` | `irqaffinity`, `system.slice`, `user.slice`, and non-vCPU QEMU threads. |
| 2-vCPU Aux (`CPU 1/KVM`, `SMP=2`) | Victim `4` / Observer `5` | Optional second vCPU per guest to offload guest OS housekeeping interrupts. |

---

## 4. Provisioning & VM Lifecycle Workflow

Run static checks and offline unit tests on any host before touching target hardware:

```bash
make clean && make
make check-asm
make check-sanitizers
make lint
make test
```

On the headless **Debian 13 ("Trixie")** target host:

1. **One-time host provisioning (requires `sudo`):**
   ```bash
   IRQ_AFFINITY="0-5,9-21" ./env/bootstrap_host.sh
   ```
   Installs toolchain packages (`--no-install-recommends`), adds the target user to `sudo` and `kvm`, writes `/etc/default/grub.d/99-coresched-auditor.cfg` (`amd_pstate=disable irqaffinity=...`), updates GRUB, locks active packages via `apt-mark hold`, and exports host package locks. (Once `make` is installed, `make host-setup` invokes this script.)

2. **Reboot manually** so the kernel boots with `amd_pstate=disable` and `irqaffinity=...`.

3. **Enable `CONFIG_SCHED_CORE=y` if unset (requires `sudo` + reboot):**
   ```bash
   make host-kernel-sched-core
   sudo reboot
   ```
   Rebuilds `linux-source-6.12` from `/boot/config-$(uname -r)` with `CONFIG_SCHED_CORE=y` (`+deb13-squip-amd64`), writes `env/manifests/kernel_sched_core_config.diff`, installs the resulting `linux-image-*.deb`, updates GRUB, and locks it via `apt-mark hold`. After rebooting, verify `CONFIG_SCHED_CORE=y` and `CONFIG_HZ=250`, then re-run `./env/bootstrap_host.sh` to refresh `env/manifests/` locks.

4. **Preflight host stabilisation & audit (requires `sudo`):**
   ```bash
   make preflight
   ```
   Confines `system.slice` and `user.slice`, sets `acpi-cpufreq` `performance` governor and `boost=0`, verifies boot flags and CPU/topology invariants, and writes `env/manifests/environment_audit.json`.

5. **Build guest base image and CoW overlays:**
   ```bash
   make vms-build
   ```
   Uses `debvm-create -r trixie -z 2G` with `--include=gcc,libc6-dev,util-linux,kmod`, extracts `vms/boot/vmlinuz` and `vms/boot/initrd.img`, marks the base image read-only (`0444`), creates `vms/victim_vm.qcow2` and `vms/observer_vm.qcow2`, and writes `env/manifests/vm_manifest.json`.

6. **Run and inspect KVM guests:**
   ```bash
   make vms-start TOPO=smt SMP=1
   make vms-status
   make vms-stop
   make vms-reset   # Recreates clean CoW overlays without rebuilding base image
   ```
   Because `make preflight` confines `user.slice` to housekeeping CPUs via cgroup v2 `cpuset`, `env/labctl.py start` launches `qemu-system-x86_64` inside `coresched-auditor.slice` via `systemd-run --quiet --scope --slice=coresched-auditor.slice --same-dir -- setpriv --reuid=<uid> --regid=<gid> --init-groups --reset-env`. Use the same wrapper when launching native binaries on test CPUs after `make preflight`:
   ```bash
   sudo systemd-run --quiet --scope --slice=coresched-auditor.slice --same-dir -- \
     setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups --reset-env -- taskset -c 7 ./your_binary
   ```

---

## 5. Verification Commands

```bash
# 1. Confirm zero swap and Debian 13 / Linux 6.12 LTS
/usr/sbin/swapon --show --noheadings   # Must produce empty output
cat /etc/debian_version && uname -r

# 2. Verify held packages and package-lock integrity
apt-mark showhold
(cd env/manifests && sha256sum -c debian13_8_dpkg_lock.tsv.sha256)
(cd env/manifests && sha256sum -c guest_debian13_8_dpkg_lock.tsv.sha256)

# 3. Verify runtime slice confinement, governor, and boost
systemctl show -p AllowedCPUs --value system.slice user.slice
cat /sys/devices/system/cpu/cpufreq/boost
cat /proc/cmdline

# 4. Verify live QEMU thread pinning and guest timer capability
# (KVM masks rdpru via INTERCEPT_RDPRU, so guests advertise tsc for --timer auto)
make vms-status
ssh -i ~/.ssh/id_ed25519 -p 2221 root@127.0.0.1 "grep -Eow 'rdpru|tsc' /proc/cpuinfo"
ssh -i ~/.ssh/id_ed25519 -p 2222 root@127.0.0.1 "grep -Eow 'rdpru|tsc' /proc/cpuinfo"
```

---

## 6. Generated Runtime Manifests (`env/manifests/`)

When provisioned, host-specific manifests are written under `env/manifests/` (ignored by `.gitignore` to keep local hardware identifiers out of version control):

- `env/manifests/debian13_8_dpkg_lock.tsv` (+ `.sha256`) & `debian13_8_apt_holds.txt`
- `env/manifests/kernel_sched_core_config.diff`
- `env/manifests/environment_audit.json`
- `env/manifests/guest_debian13_8_dpkg_lock.tsv` (+ `.sha256`) & `vm_manifest.json`
- `env/manifests/vcpu_affinity_map.json`
