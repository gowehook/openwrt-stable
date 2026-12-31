#!/bin/bash
# Menuconfig interaktif di GitHub Codespaces. Simpan di scripts/menuconfig.sh
# Pakai: bash scripts/menuconfig.sh [minimal|ophub|file] [ref] [path-config]
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="${1:-minimal}"
export OWRT_REF="${2:-openwrt-25.12}"
CONFIG_FILE="${3:-${REPO}/config/openwrt/full.config}"
export OWRT_DIR="/workspaces/openwrt-${BASE}-${OWRT_REF}"
export USE_CCACHE=false

case "${BASE}" in minimal|ophub|file) ;; *) echo "base: minimal|ophub|file"; exit 1 ;; esac

if ! dpkg -s libncurses-dev gawk gettext >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y build-essential clang flex bison g++ gawk gettext git \
        libncurses-dev libssl-dev python3-setuptools rsync swig unzip zlib1g-dev file wget
fi

# Persiapan hanya sekali per kombinasi base + ref, agar pilihan lama tidak terhapus
if [[ ! -f "${OWRT_DIR}/.prepared" ]]; then
    export WORKSPACE="$(mktemp -d)"
    cp -a "${REPO}/config" "${WORKSPACE}/"
    case "${BASE}" in
        ophub)
            curl -fsSL -o "${WORKSPACE}/config/openwrt/seed.config" \
                https://raw.githubusercontent.com/ophub/amlogic-s9xxx-openwrt/main/config/openwrt_main/config
            : >"${WORKSPACE}/config/openwrt/packages.txt" ;;
        file)
            cp -f "${CONFIG_FILE}" "${WORKSPACE}/config/openwrt/seed.config"
            : >"${WORKSPACE}/config/openwrt/packages.txt" ;;
    esac
    if [[ "${OWRT_REF}" =~ ^v([0-9]+\.[0-9]+\.[0-9]+)$ ]]; then
        export OWRT_VERSION="${BASH_REMATCH[1]}"
    fi
    for stage in clone feeds-pre feeds overlay config defconfig; do
        bash "${REPO}/scripts/openwrt-build.sh" "${stage}"
    done
    touch "${OWRT_DIR}/.prepared"
fi

cd "${OWRT_DIR}"
make menuconfig
make defconfig
cp .config "${REPO}/config/openwrt/full.config"
./scripts/diffconfig.sh >"${REPO}/config/openwrt/diff.config"
echo "Tersimpan: config/openwrt/full.config dan diff.config"
