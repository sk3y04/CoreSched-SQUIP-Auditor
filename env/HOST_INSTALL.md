# Bare-Metal Debian 13 ("Trixie") Host Installation Guide

This guide covers clean, headless installation of **Debian 13 ("Trixie", Linux 6.12 LTS)** in UEFI mode with **0 GB swap** as the bare-metal testbed for `CoreSched-SQUIP-Auditor`.

---

## 1. Target Bare-Metal Specification

| Parameter | Target Setting | Rationale |
| --- | --- | --- |
| **Boot Mode & Partition Table** | UEFI + GPT (`1 GiB` FAT32 `/boot/efi`, `>= 50 GiB` `ext4` `/`) | Keeps the testbed bootloader and root filesystem isolated on dedicated partitions. |
| **Swap Space** | **0 GB** *(no swap partition or swapfile)* | Eliminates page-fault and `kswapd` latency spikes during cycle-level probing. |
| **Package Footprint** | Minimal CLI-only (`SSH server` + `standard system utilities`) | Avoids desktop compositors and background GUI timers on scheduler queues. |
| **Hostname / Timezone / Locale** | `<hostname>` / `UTC` / `en_US.UTF-8` | Uniform, reproducible locale and UTC clock alignment. |

---

## 2. Method A: Headless `debootstrap` + `chroot` (From Any UEFI Linux Host / Live USB)

Use this method when installing into unallocated GPT space (or a dedicated disk) from an existing UEFI Linux environment. Replace `<EFI_PART>`, `<ROOT_PART>`, `<HOSTNAME>`, and `<USERNAME>` with your target values.

1. **Create filesystems (skip if already formatted) and mount:**
   ```bash
   # Example only — verify target devices with `lsblk -f` before formatting:
   # mkfs.fat -F32 -n DEBIAN-EFI /dev/<EFI_PART>
   mkfs.ext4 -L debian-lab /dev/<ROOT_PART>

   export MOUNT_DIR=/mnt/debian-lab
   mkdir -p "$MOUNT_DIR"
   mount /dev/<ROOT_PART> "$MOUNT_DIR"
   mkdir -p "$MOUNT_DIR/boot/efi"
   mount /dev/<EFI_PART> "$MOUNT_DIR/boot/efi"
   ```

2. **Bootstrap base Debian 13 (`trixie`) rootfs:**
   ```bash
   debootstrap --arch=amd64 trixie "$MOUNT_DIR" https://deb.debian.org/debian
   ```

3. **Bind virtual filesystems and enter `chroot`:**
   ```bash
   for fs in dev dev/pts proc sys sys/firmware/efi/efivars; do
     mount --bind "/$fs" "$MOUNT_DIR/$fs"
   done
   cp /etc/resolv.conf "$MOUNT_DIR/etc/resolv.conf"
   chroot "$MOUNT_DIR" /usr/bin/env -i \
     HOME=/root TERM="$TERM" PATH=/usr/sbin:/usr/bin:/sbin:/bin /bin/bash
   ```

4. **Configure APT sources, locales, timezone, and hostname inside `chroot`:**
   ```bash
   cat <<'EOF' > /etc/apt/sources.list
   deb https://deb.debian.org/debian trixie main contrib non-free-firmware
   deb https://deb.debian.org/debian trixie-updates main contrib non-free-firmware
   deb https://security.debian.org/debian-security trixie-security main contrib non-free-firmware
   EOF
   apt-get update
   apt-get install -y --no-install-recommends locales tzdata
   sed -i 's/^# *en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen
   locale-gen
   echo 'LANG=en_US.UTF-8' > /etc/default/locale
   ln -sf /usr/share/zoneinfo/UTC /etc/localtime
   echo "UTC" > /etc/timezone
   echo "<HOSTNAME>" > /etc/hostname
   printf '127.0.0.1\tlocalhost\n127.0.1.1\t<HOSTNAME>\n' > /etc/hosts
   ```

5. **Write `/etc/fstab` (strictly without swap) using `blkid` UUIDs:**
   ```bash
   blkid /dev/<ROOT_PART> /dev/<EFI_PART>
   cat <<'EOF' > /etc/fstab
   UUID=<ROOT_EXT4_UUID>  /          ext4  errors=remount-ro          0  1
   UUID=<EFI_VFAT_UUID>   /boot/efi  vfat  umask=0077,shortname=winnt 0  2
   EOF
   ```

6. **Install kernel, GRUB EFI, SSH, and `sudo`, then create operator user:**
   ```bash
   apt-get install -y --no-install-recommends \
     linux-image-amd64 grub-efi-amd64 efibootmgr openssh-server sudo \
     ca-certificates curl systemd-resolved

   useradd -m -s /bin/bash -G sudo "<USERNAME>"
   passwd "<USERNAME>"
   # Optionally pre-stage SSH public keys in the new user's ~/.ssh/authorized_keys (chmod 700/600)
   # and lock root login (`passwd -l root`) to enforce sudo-only administration.

   systemctl enable systemd-networkd systemd-resolved ssh
   cat <<'EOF' > /etc/systemd/network/20-wired.network
   [Match]
   Type=ether

   [Network]
   DHCP=yes
   EOF

   grub-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id=debian-lab --recheck
   update-grub
   ```

7. **Exit `chroot`, unmount cleanly, and reboot:**
   ```bash
   exit
   umount -R /mnt/debian-lab
   reboot
   ```

---

## 3. Method B: Portable `debian-13.8.0-amd64-netinst.iso` Installer

1. **Boot mode:** Boot `debian-13.8.0-amd64-netinst.iso` in **UEFI mode** (disable Legacy/CSM).
2. **Hostname, timezone & locale:** Set `<hostname>`, `UTC`, and `en_US.UTF-8`.
3. **Privilege setup:** Leave the **root password blank** when prompted so Debian installs `sudo` and adds your user account to the `sudo` group automatically.
4. **Manual partitioning (GPT):**
   - EFI System Partition: `1 GiB`, `FAT32`, mount `/boot/efi`
   - Root partition: `>= 50 GiB`, `ext4`, mount `/`
   - **0 GB swap:** Do not create a swap partition; proceed past the installer's "no swap" notice.
5. **Software selection (`tasksel`):** Uncheck all desktop environments and select **only** `[x] SSH server` and `[x] standard system utilities`.

---

## 4. First-Boot Verification & Lab-as-Code Handoff

After booting into Debian 13, verify the baseline invariants before running provisioning:

```bash
cat /etc/debian_version                     # Expected: 13.x
uname -r                                    # Expected: 6.12.*-amd64
/usr/sbin/swapon --show --noheadings        # Expected: empty (0 GB swap)
grep -E '^(CONFIG_SCHED_CORE|CONFIG_HZ)=' "/boot/config-$(uname -r)"
lscpu -e                                    # Inspect CPU/Core/Node/L3 topology for env/lab.toml
cat /sys/devices/system/cpu/smt/active      # Expected: 1
ls -l /dev/kvm                              # Expected: crw-rw---- root kvm
```

Continue in [`env/README.md`](README.md) to run [`bootstrap_host.sh`](bootstrap_host.sh), enable `CONFIG_SCHED_CORE=y` via [`build_sched_core_kernel.sh`](build_sched_core_kernel.sh) if unset, run `make preflight`, and build the KVM guests.
