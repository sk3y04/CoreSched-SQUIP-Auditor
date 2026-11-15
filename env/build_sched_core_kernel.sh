#!/usr/bin/env bash
set -euo pipefail

FORCE=0
while [[ $# -gt 0 ]]; do
    case "$1" in
        --force)
            FORCE=1
            shift
            ;;
        -h|--help)
            cat <<'EOF'
Usage: ./env/build_sched_core_kernel.sh [--force]

Rebuilds Debian 13 (trixie) linux-source-6.12 with CONFIG_SCHED_CORE=y enabled
from the running /boot/config-$(uname -r) baseline, archives the exact Kconfig
diff to env/manifests/kernel_sched_core_config.diff, installs only the
resulting linux-image-<krel> .deb, updates GRUB, and locks it via apt-mark hold.
EOF
            exit 0
            ;;
        *)
            echo "ERROR: Unknown argument '$1'." >&2
            exit 2
            ;;
    esac
done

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
mkdir -p "$MANIFEST_DIR"

BASE_CONFIG="/boot/config-$(uname -r)"
if [[ ! -r "$BASE_CONFIG" ]]; then
    echo "ERROR: Readable baseline kernel config not found at '$BASE_CONFIG'." >&2
    exit 1
fi

if [[ "$FORCE" -eq 0 ]] && grep -qx 'CONFIG_SCHED_CORE=y' "$BASE_CONFIG"; then
    echo "INFO: Running kernel $(uname -r) already enables CONFIG_SCHED_CORE=y ($BASE_CONFIG). Pass --force to rebuild."
    exit 0
fi

if [[ "$EUID" -eq 0 ]]; then
    SUDO=()
else
    SUDO=(sudo)
fi

BUILD_ROOT="${SQUIP_KERNEL_BUILD_DIR:-/var/tmp}"
mkdir -p "$BUILD_ROOT"
AVAIL_KB="$(df -Pk "$BUILD_ROOT" | awk 'NR==2 {print $4}')"
REQUIRED_KB=$((15 * 1024 * 1024))
if [[ -z "$AVAIL_KB" || "$AVAIL_KB" -lt "$REQUIRED_KB" ]]; then
    echo "ERROR: Insufficient free space on '$BUILD_ROOT' (${AVAIL_KB:-0} KiB free; need >= $REQUIRED_KB KiB / 15 GiB)." >&2
    exit 1
fi

WORK_DIR="$(mktemp -d "$BUILD_ROOT/squip-kernel.XXXXXX")"
cleanup() {
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

BUILD_PKGS=(
    linux-source-6.12 bc bison flex gawk libssl-dev libelf-dev rsync kmod cpio debhelper zstd
)
MISSING_BUILD_PKGS=()
for pkg in "${BUILD_PKGS[@]}"; do
    if ! dpkg-query -W -f='${Status}\n' "$pkg" 2>/dev/null | grep -qx 'install ok installed'; then
        MISSING_BUILD_PKGS+=("$pkg")
    fi
done
if [[ "${#MISSING_BUILD_PKGS[@]}" -gt 0 ]]; then
    "${SUDO[@]}" apt-get update
    "${SUDO[@]}" apt-get install -y --no-install-recommends "${MISSING_BUILD_PKGS[@]}"
fi

SOURCE_TAR="/usr/src/linux-source-6.12.tar.xz"
if [[ ! -r "$SOURCE_TAR" ]]; then
    echo "ERROR: Debian kernel source archive missing at '$SOURCE_TAR'." >&2
    exit 1
fi

echo "Extracting $SOURCE_TAR into $WORK_DIR ..."
tar -xf "$SOURCE_TAR" -C "$WORK_DIR"
SRC_DIR="$WORK_DIR/linux-source-6.12"
if [[ ! -d "$SRC_DIR" ]]; then
    echo "ERROR: Expected extracted directory '$SRC_DIR' not found." >&2
    exit 1
fi

cd "$SRC_DIR"
cp "$BASE_CONFIG" .config

./scripts/config --enable CONFIG_SCHED_CORE
./scripts/config --disable CONFIG_LOCALVERSION_AUTO
./scripts/config --set-str CONFIG_LOCALVERSION "+deb13-squip-amd64"
./scripts/config --set-str CONFIG_SYSTEM_TRUSTED_KEYS ""
./scripts/config --set-str CONFIG_SYSTEM_REVOCATION_KEYS ""
./scripts/config --disable CONFIG_MODULE_SIG
./scripts/config --disable CONFIG_DEBUG_INFO
./scripts/config --disable CONFIG_DEBUG_INFO_BTF
./scripts/config --disable CONFIG_DEBUG_INFO_DWARF_TOOLCHAIN_DEFAULT
./scripts/config --disable CONFIG_DEBUG_INFO_DWARF4
./scripts/config --disable CONFIG_DEBUG_INFO_DWARF5
./scripts/config --enable CONFIG_DEBUG_INFO_NONE

make olddefconfig

if ! grep -qx 'CONFIG_SCHED_CORE=y' .config; then
    echo "ERROR: CONFIG_SCHED_CORE=y failed to stick after make olddefconfig." >&2
    exit 1
fi
if ! grep -qx 'CONFIG_HZ=250' .config; then
    echo "ERROR: CONFIG_HZ=250 invariant lost after make olddefconfig." >&2
    exit 1
fi

KREL="$(make -s kernelrelease | tail -n 1)"
if [[ "$KREL" != *+deb13-squip-amd64 ]]; then
    echo "ERROR: Unexpected kernelrelease '$KREL' (expected suffix '+deb13-squip-amd64')." >&2
    exit 1
fi
SRC_VER="$(dpkg-query -W -f='${Version}' linux-source-6.12)"
SRC_VER="${SRC_VER#*:}"

DIFF_OUT="$MANIFEST_DIR/kernel_sched_core_config.diff"
diff -u "$BASE_CONFIG" .config > "$DIFF_OUT" || true
if [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
    chown "${SUDO_USER}:${SUDO_USER}" "$MANIFEST_DIR" "$DIFF_OUT"
fi

echo "Building Debian kernel image package for $KREL (version ${SRC_VER}+squip1) ..."
make -j"$(nproc)" bindeb-pkg "KDEB_PKGVERSION=${SRC_VER}+squip1"

mapfile -t IMAGE_DEBS < <(
    find "$WORK_DIR" -maxdepth 1 -type f -name "linux-image-${KREL}_*.deb" ! -name "*-dbg_*.deb" | sort
)
if [[ "${#IMAGE_DEBS[@]}" -ne 1 ]]; then
    echo "ERROR: Expected exactly 1 non-dbg image .deb for linux-image-${KREL}, found ${#IMAGE_DEBS[@]}." >&2
    exit 1
fi
IMAGE_DEB="${IMAGE_DEBS[0]}"

echo "Installing $IMAGE_DEB ..."
"${SUDO[@]}" dpkg -i "$IMAGE_DEB"
"${SUDO[@]}" update-grub
DEFAULT_GRUB_ENTRY="$("${SUDO[@]}" grep -m1 "^menuentry " /boot/grub/grub.cfg || true)"
if [[ -n "$DEFAULT_GRUB_ENTRY" ]]; then
    echo "GRUB default menuentry: $DEFAULT_GRUB_ENTRY"
    if [[ "$DEFAULT_GRUB_ENTRY" != *"$KREL"* ]]; then
        echo "WARNING: Default GRUB menuentry does not reference '$KREL' — verify /boot/grub/grub.cfg before rebooting." >&2
    fi
fi
"${SUDO[@]}" apt-mark hold "linux-image-${KREL}"

INSTALLED_CFG="/boot/config-${KREL}"
if ! grep -qx 'CONFIG_SCHED_CORE=y' "$INSTALLED_CFG" || ! grep -qx 'CONFIG_HZ=250' "$INSTALLED_CFG"; then
    echo "ERROR: Installed kernel config '$INSTALLED_CFG' failed CONFIG_SCHED_CORE=y / CONFIG_HZ=250 check." >&2
    exit 1
fi

echo "Installed linux-image-${KREL} with CONFIG_SCHED_CORE=y and CONFIG_HZ=250."
echo "Config diff saved to: $DIFF_OUT"
echo "Next steps on the target host:"
echo "  1. sudo reboot"
echo "  2. uname -r && grep -E '^(CONFIG_SCHED_CORE|CONFIG_HZ)=' \"/boot/config-\$(uname -r)\""
echo "  3. ./env/bootstrap_host.sh   # refresh env/manifests/ locks with held squip kernel"
echo "  4. make clean && make && make check-asm && make check-sanitizers && make analyze-secondary && make lint && make test"
