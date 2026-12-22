#!/bin/bash
#==============================================================================
# openwrt-build.sh <stage>  - build the OpenWrt (stable) rootfs for the OPHUB ecosystem
#
# Stages (run in this order by the workflow):
#   clone      shallow clone the selected OpenWrt tag/branch
#   feeds-pre  extra feeds / package repos (config/openwrt/sources.txt + input) + diy-part1(.extra).sh
#   feeds      scripts/feeds update + install
#   overlay    files/ overlay: config/openwrt/files, inline uci-defaults, OPHUB repo link
#   config     OPHUB compatibility tweaks, compose .config, diy-part2(.extra).sh
#   defconfig  make defconfig + verification of the resolved config + advisory audit of third-party kmod-*
#   download   make download
#   compile    make (parallel; on failure `make -j1 V=s` to expose the real error), logs kept in $OWRT_DIR/.build-logs
#   diagnose   (run after a failed compile) which package failed, first compiler error, advice -> job summary
#   collect    copy <fp>-rootfs.tar.gz / <fp>-config / <fp>-packages.manifest into $OUT_DIR
#
# Environment (set by the workflow):
#   OWRT_DIR OWRT_REPO_URL OWRT_REF OWRT_SHA OWRT_VERSION OWRT_SERIES_BRANCH OWRT_FEEDS_URL
#   OWRT_IP USE_CCACHE EXTRA_PACKAGES EXTRA_SOURCES EXTRA_CONFIG UCI_INLINE STRICT_PACKAGES
#   REPO_SLUG KERNEL_MODE KERNEL_REPO_SLUG ROOTFS_FP OUT_DIR
#==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
[[ -f "${SCRIPT_DIR}/ophub-upstream.env" ]] && source "${SCRIPT_DIR}/ophub-upstream.env"
WORKSPACE="${WORKSPACE:-${GITHUB_WORKSPACE:-$(pwd)}}"
CFG="${WORKSPACE}/config/openwrt"
OWRT_DIR="${OWRT_DIR:-/builder/openwrt}"
OWRT_REPO_URL="${OWRT_REPO_URL:-https://github.com/openwrt/openwrt}"
OWRT_REF="${OWRT_REF:?OWRT_REF is required}"
OWRT_VERSION="${OWRT_VERSION:-}"
OWRT_SERIES_BRANCH="${OWRT_SERIES_BRANCH:-${OWRT_REF}}"
OWRT_FEEDS_URL="${OWRT_FEEDS_URL:-}"
OWRT_IP="${OWRT_IP:-192.168.1.1}"
USE_CCACHE="${USE_CCACHE:-true}"
EXTRA_PACKAGES="${EXTRA_PACKAGES:-}"
EXTRA_SOURCES="${EXTRA_SOURCES:-}"
EXTRA_CONFIG="${EXTRA_CONFIG:-}"
UCI_INLINE="${UCI_INLINE:-}"
STRICT_PACKAGES="${STRICT_PACKAGES:-false}"
REPO_SLUG="${REPO_SLUG:-${GITHUB_REPOSITORY:-}}"
KERNEL_MODE="${KERNEL_MODE:-compile}"
KERNEL_REPO_SLUG="${KERNEL_REPO_SLUG:-${REPO_SLUG}}"
OUT_DIR="${OUT_DIR:-${WORKSPACE}/output}"
LUCI_AMLOGIC_URL="${LUCI_AMLOGIC_URL:-https://github.com/ophub/luci-app-amlogic.git}"
LUCI_AMLOGIC_BRANCH="${LUCI_AMLOGIC_BRANCH:-main}"
ROOT_SHADOW_HASH="${ROOT_SHADOW_HASH:-\$1\$V4UetPzk\$CYXluq4wUazHjmCDBCqXF.}"
export OWRT_DIR OWRT_VERSION OWRT_REF

log() { echo -e "[ \033[94mINFO\033[0m ] $*"; }
fail() { echo "::error::$*"; exit 1; }

# diy-partN.sh (built-in) then diy-partN.extra.sh (from a config_profile). Each runs in its own bash
# process, so `set -e` or `exit 0` in one cannot cut the other short.
run_diy() { # <1|2>
    local script
    for script in "${CFG}/diy-part$1.sh" "${CFG}/diy-part$1.extra.sh"; do
        [[ -f "${script}" ]] || continue
        log "Running ${script##*/}"
        bash "${script}"
    done
}

stage_clone() {
    log "Cloning ${OWRT_REPO_URL} @ ${OWRT_REF}"
    rm -rf "${OWRT_DIR}"
    mkdir -p "$(dirname "${OWRT_DIR}")"
    git clone --depth=1 --branch "${OWRT_REF}" "${OWRT_REPO_URL}" "${OWRT_DIR}"
    # A branch may move between the prepare job and this one. Build exactly the commit that is part
    # of the rootfs fingerprint.
    if [[ -n "${OWRT_SHA:-}" && "$(git -C "${OWRT_DIR}" rev-parse HEAD)" != "${OWRT_SHA}" ]]; then
        log "${OWRT_REF} moved since the prepare job; checking out ${OWRT_SHA}"
        git -C "${OWRT_DIR}" fetch --depth=1 origin "${OWRT_SHA}"
        git -C "${OWRT_DIR}" checkout --quiet --detach "${OWRT_SHA}"
    fi
    local sha
    sha="$(git -C "${OWRT_DIR}" rev-parse HEAD)"
    log "OpenWrt commit: ${sha}"
    [[ -n "${GITHUB_OUTPUT:-}" ]] && echo "commit=${sha}" >>"${GITHUB_OUTPUT}"
    [[ -d "${OWRT_DIR}/target/linux/armsr" ]] ||
        fail "This OpenWrt ref has no target/linux/armsr."
    [[ -d "${OWRT_DIR}/package/system/apk" ]] ||
        fail "This OpenWrt ref does not use apk (requires OpenWrt >= 25.12)."
}

stage_feeds_pre() {
    cd "${OWRT_DIR}"
    python3 "${SCRIPT_DIR}/openwrt_config.py" sources --owrt . \
        --file "${CFG}/sources.txt" --spec="${EXTRA_SOURCES}"
    run_diy 1
}

stage_feeds() {
    cd "${OWRT_DIR}"
    echo "::group::feeds update & install"
    ./scripts/feeds update -a
    ./scripts/feeds install -a
    echo "::endgroup::"
}

write_uci_default() { # <name> ; content from stdin
    local f="${OWRT_DIR}/files/etc/uci-defaults/$1"
    mkdir -p "$(dirname "${f}")"
    cat >"${f}"
    chmod 0755 "${f}"
}

stage_overlay() {
    cd "${OWRT_DIR}"
    rm -rf files
    mkdir -p files/etc/uci-defaults
    if [[ -d "${CFG}/files" ]]; then
        # *.sample / README files are documentation, never shipped (uci-defaults runs every file!)
        cp -a "${CFG}/files/." files/
        find files -type f \( -name '*.sample' -o -name 'README*' -o -name '.gitkeep' \) -delete
    fi

    # Let luci-app-amlogic online update/kernel update use *this* repository.
    if [[ -n "${REPO_SLUG}" ]]; then
        {
            echo '#!/bin/sh'
            echo "uci -q get amlogic.config >/dev/null 2>&1 || exit 0"
            echo "uci -q set amlogic.config.amlogic_firmware_repo='https://github.com/${REPO_SLUG}'"
            if [[ "${KERNEL_MODE}" != "ophub" && -n "${KERNEL_REPO_SLUG}" ]]; then
                echo "uci -q set amlogic.config.amlogic_kernel_path='https://github.com/${KERNEL_REPO_SLUG}'"
            fi
            echo "uci -q commit amlogic"
            echo "exit 0"
        } | write_uci_default 97-ophub-repo
    fi

    if [[ -n "${UCI_INLINE//[[:space:]]/}" ]]; then
        log "Adding inline uci-defaults script"
        {
            echo '#!/bin/sh'
            # literal \n typed in the one-line workflow input becomes a real newline
            printf '%b\n' "${UCI_INLINE}"
            echo "exit 0"
        } | write_uci_default 98-workflow-inline
    fi
    find files -type f -path '*/etc/uci-defaults/*' -exec chmod 0755 {} +
    log "uci-defaults that will ship: $(ls files/etc/uci-defaults | tr '\n' ' ')"
}

stage_config() {
    cd "${OWRT_DIR}"

    # --- OPHUB compatibility tweaks (same as OPHUB diy-part2.sh) -------------------
    local ip_regex='^((25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)$'
    if [[ "${OWRT_IP}" != "192.168.1.1" && "${OWRT_IP}" =~ ${ip_regex} ]]; then
        log "Default LAN IP -> ${OWRT_IP}"
        # shellcheck disable=SC2016
        sed -i "/lan) ipad=\${ipaddr:-/s/\${ipaddr:-\"[^\"]*\"}/\${ipaddr:-\"${OWRT_IP}\"}/" package/base-files/*/bin/config_generate
        grep -q "${OWRT_IP}" package/base-files/*/bin/config_generate ||
            echo "::warning::Could not patch default IP in config_generate (remake still sets it at packaging time)."
    fi

    log "Default root password hash (OPHUB default: password)"
    sed -i "s|root:::0:99999:7:::|root:${ROOT_SHADOW_HASH}::0:99999:7:::|g" package/base-files/files/etc/shadow
    grep -qF "root:${ROOT_SHADOW_HASH}" package/base-files/files/etc/shadow ||
        echo "::warning::Default root password was not applied (shadow file layout changed?). Set it via uci-defaults."

    local rel="package/base-files/files/etc/openwrt_release"
    [[ -f "${rel}" ]] || fail "${rel} not found"
    {
        echo "DISTRIB_SOURCEREPO='github.com/openwrt/openwrt'"
        echo "DISTRIB_SOURCECODE='openwrt'"
        echo "DISTRIB_SOURCEBRANCH='${OWRT_SERIES_BRANCH}'"
    } >>"${rel}"

    log "Adding luci-app-amlogic (${LUCI_AMLOGIC_URL} @ ${LUCI_AMLOGIC_BRANCH})"
    rm -rf package/luci-app-amlogic
    git clone --depth=1 -b "${LUCI_AMLOGIC_BRANCH}" "${LUCI_AMLOGIC_URL}" package/luci-app-amlogic

    # --- compose minimal .config -----------------------------------------------------
    local version_arg=()
    [[ "${OWRT_VERSION}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] && version_arg=(--version "${OWRT_VERSION}" --feeds-url "${OWRT_FEEDS_URL}")
    python3 "${SCRIPT_DIR}/openwrt_config.py" compose \
        --seed "${CFG}/seed.config" --packages "${CFG}/packages.txt" \
        --extra-packages="${EXTRA_PACKAGES}" --extra-config="${EXTRA_CONFIG}" \
        "${version_arg[@]}" --ccache "${USE_CCACHE}" --ccache-dir '$(TOPDIR)/.ccache' \
        --out .config --requested-out "${RUNNER_TEMP:-/tmp}/requested-packages.txt"

    run_diy 2
}

stage_defconfig() {
    cd "${OWRT_DIR}"
    make defconfig
    local strict=()
    [[ "${STRICT_PACKAGES}" == "true" ]] && strict=(--strict)
    python3 "${SCRIPT_DIR}/openwrt_config.py" verify --config .config \
        --requested "${RUNNER_TEMP:-/tmp}/requested-packages.txt" "${strict[@]}"
    # Advisory only: third-party kmod-* built for the stock kernel (discarded by remake) -> early warning
    # here (also in check_only mode) instead of a compile failure after hours.
    python3 "${SCRIPT_DIR}/openwrt_config.py" audit-kmod --owrt . --config .config \
        --requested "${RUNNER_TEMP:-/tmp}/requested-packages.txt" \
        --file "${CFG}/sources.txt" --spec="${EXTRA_SOURCES}" || true
}

stage_download() {
    cd "${OWRT_DIR}"
    echo "::group::make download"
    make download -j8
    find dl -size -1024c -exec ls -l {} \; -exec rm -f {} \; 2>/dev/null || true
    echo "::endgroup::"
}

stage_compile() {
    cd "${OWRT_DIR}"
    local logdir="${OWRT_DIR}/.build-logs" jobs
    mkdir -p "${logdir}"
    jobs=$(($(nproc) + 1))
    log "Compiling with $(nproc) threads (make -j${jobs})"
    local rc=0
    make -j"${jobs}" 2>&1 | tee "${logdir}/make.log" || rc=${PIPESTATUS[0]}
    if [[ ${rc} -ne 0 ]]; then
        # A parallel build hides the failing command. Re-run single threaded + verbose: everything that
        # already compiled is skipped, so this normally takes minutes and shows the real compiler error.
        echo "::warning::make -j${jobs} gagal (rc=${rc}); mengulang dengan make -j1 V=s untuk melihat error sebenarnya"
        rc=0 # the retry decides: without this a successful retry was still reported as a failure
        make -j1 V=s 2>&1 | tee "${logdir}/make-retry.log" || rc=${PIPESTATUS[0]}
        [[ ${rc} -eq 0 ]] || { echo "ccache statistics:"; ccache -s 2>/dev/null || true; return "${rc}"; }
    fi
    echo -e "ccache statistics:"
    ccache -s 2>/dev/null || true
}

stage_diagnose() {
    local logdir="${OWRT_DIR}/.build-logs" args=() f
    for f in "${logdir}/make.log" "${logdir}/make-retry.log"; do
        [[ -f "${f}" ]] && args+=(--log "${f}")
    done
    [[ ${#args[@]} -gt 0 ]] || { log "No make logs found in ${logdir}; nothing to diagnose."; return 0; }
    python3 "${SCRIPT_DIR}/openwrt_diag.py" "${args[@]}" || true
}

stage_collect() {
    cd "${OWRT_DIR}"
    mkdir -p "${OUT_DIR}"
    local rootfs prefix manifest
    prefix="${ROOTFS_FP:+${ROOTFS_FP}-}"
    rootfs="$(find bin/targets -type f -name '*-generic-rootfs.tar.gz' | head -n 1)"
    [[ -n "${rootfs}" ]] || fail "rootfs.tar.gz was not produced (see build log)."
    # Names carry the fingerprint so a later run with identical inputs can reuse them (rootfs_cache).
    cp -f "${rootfs}" "${OUT_DIR}/${prefix}rootfs.tar.gz"
    cp -f .config "${OUT_DIR}/${prefix}config"
    manifest="$(find bin/targets -type f -name '*.manifest' | head -n 1 || true)"
    [[ -n "${manifest}" ]] && cp -f "${manifest}" "${OUT_DIR}/${prefix}packages.manifest"
    ls -lh "${OUT_DIR}"
}

case "${1:-}" in
    clone) stage_clone ;;
    feeds-pre) stage_feeds_pre ;;
    feeds) stage_feeds ;;
    overlay) stage_overlay ;;
    config) stage_config ;;
    defconfig) stage_defconfig ;;
    download) stage_download ;;
    compile) stage_compile ;;
    diagnose) stage_diagnose ;;
    collect) stage_collect ;;
    *) fail "Usage: $0 {clone|feeds-pre|feeds|overlay|config|defconfig|download|compile|diagnose|collect}" ;;
esac
