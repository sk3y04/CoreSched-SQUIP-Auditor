#!/usr/bin/env bash
set -euo pipefail

if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
fi
if [[ "${ID:-}" != "debian" || "${VERSION_CODENAME:-}" != "trixie" ]]; then
    echo "ERROR: Expected Debian 13 (trixie); got ID='${ID:-unknown}' VERSION_CODENAME='${VERSION_CODENAME:-unknown}'." >&2
    exit 1
fi

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"
MANIFEST_DIR="$REPO_ROOT/env/manifests"
TARGET_USER="${1:-${SUDO_USER:-${USER:-root}}}"
IRQ_AFFINITY="${IRQ_AFFINITY:-0-5,9-21}"
GRUB_CFG="/etc/default/grub.d/99-coresched-auditor.cfg"
GRUB_LINE="GRUB_CMDLINE_LINUX_DEFAULT=\"quiet amd_pstate=disable irqaffinity=${IRQ_AFFINITY}\""

if [[ "$EUID" -eq 0 ]]; then
    SUDO=()
else
    SUDO=(sudo)
fi

mkdir -p "$MANIFEST_DIR"
REQUIRED_PKGS=(
    qemu-system-x86 qemu-utils debvm mmdebstrap uidmap build-essential make binutils
    git tmux sudo openssh-client trace-cmd linux-perf linux-cpupower util-linux pciutils
    python3 python3-numpy python3-scipy python3-pandas python3-sklearn python3-matplotlib
)
MISSING_PKGS=()
for pkg in "${REQUIRED_PKGS[@]}"; do
    if ! dpkg-query -W -f='${Status}\n' "$pkg" 2>/dev/null | grep -qx 'install ok installed'; then
        MISSING_PKGS+=("$pkg")
    fi
done
if [[ "${#MISSING_PKGS[@]}" -gt 0 ]]; then
    "${SUDO[@]}" apt-get update
    "${SUDO[@]}" apt-get install -y --no-install-recommends "${MISSING_PKGS[@]}"
fi

if [[ "$TARGET_USER" != "root" ]]; then
    "${SUDO[@]}" usermod -aG sudo,kvm "$TARGET_USER"
    if ! grep -q "^${TARGET_USER}:" /etc/subuid 2>/dev/null; then
        "${SUDO[@]}" usermod --add-subuids 100000-165535 "$TARGET_USER"
    fi
    if ! grep -q "^${TARGET_USER}:" /etc/subgid 2>/dev/null; then
        "${SUDO[@]}" usermod --add-subgids 100000-165535 "$TARGET_USER"
    fi
fi

if [[ ! -f "$GRUB_CFG" ]] || ! printf '%s\n' "$GRUB_LINE" | cmp -s - "$GRUB_CFG"; then
    printf '%s\n' "$GRUB_LINE" | "${SUDO[@]}" tee "$GRUB_CFG" >/dev/null
    "${SUDO[@]}" chmod 0644 "$GRUB_CFG"
    "${SUDO[@]}" update-grub
fi

HOLD_PKGS=(
    linux-image-amd64 qemu-system-x86 qemu-utils
    debvm mmdebstrap uidmap gcc binutils trace-cmd linux-perf linux-cpupower
    python3-numpy python3-scipy python3-pandas python3-sklearn python3-matplotlib
)
ACTIVE_KERNEL_PKG="linux-image-$(uname -r)"
if dpkg-query -W "$ACTIVE_KERNEL_PKG" >/dev/null 2>&1; then
    HOLD_PKGS=("$ACTIVE_KERNEL_PKG" "${HOLD_PKGS[@]}")
fi
"${SUDO[@]}" apt-mark hold "${HOLD_PKGS[@]}"

dpkg-query -W -f='${Package}\t${Version}\t${Architecture}\n' \
    | LC_ALL=C sort > "$MANIFEST_DIR/debian13_8_dpkg_lock.tsv"
(cd "$MANIFEST_DIR" && sha256sum debian13_8_dpkg_lock.tsv > debian13_8_dpkg_lock.tsv.sha256)
apt-mark showhold | LC_ALL=C sort > "$MANIFEST_DIR/debian13_8_apt_holds.txt"

if [[ -n "${SUDO_USER:-}" && "$TARGET_USER" != "root" ]]; then
    chown -R "${TARGET_USER}:${TARGET_USER}" "$MANIFEST_DIR"
fi

echo "Host bootstrap complete. Reboot manually, then run: make preflight"
