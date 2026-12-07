#!/bin/bash
#==============================================================================
# kernel_post.sh - host side post-processing after the OPHUB kernel compile.
#   1. build external modules inside the (still running) OPHUB container
#   2. verify requested kernel options survived Kconfig
#   3. repack kernel tarballs (remove modules, add external ones, depmod, sha256sums)
#   4. optional cleanup of the kernel source trees we kept alive for step 1
#
# Environment: KERNEL_SIGN, KERNEL_TOOLCHAIN, NEED_EXT_BUILD, NEED_POST, KERNEL_DELETE_SOURCE,
#   KERNEL_CONFIG_EXTRA, MODULE_FAILURE, PACKAGED_OUTPUTPATH (set by the OPHUB action), BUILD_ROOT, EXT_ALLOW_FAIL
#==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
[[ -f "${SCRIPT_DIR}/ophub-upstream.env" ]] && source "${SCRIPT_DIR}/ophub-upstream.env"
WORKSPACE="${WORKSPACE:-${GITHUB_WORKSPACE:-$(pwd)}}"
BUILD_ROOT="${BUILD_ROOT:-/builder}"
CONTAINER="${OPHUB_CONTAINER:-armbian-ophub}"
CPATH="${OPHUB_CONTAINER_PATH:-/opt/kernel/compile-kernel}"
EXT="${BUILD_ROOT}/compile-kernel/ext"
OUTDIR="${PACKAGED_OUTPUTPATH:-${BUILD_ROOT}/compile-kernel/output}"
[[ -d "${OUTDIR}" ]] || { echo "::error::Kernel output directory not found: ${OUTDIR}"; exit 1; }

# Normalise the signature exactly like OPHUB does (spaces -> '-', leading '-').
sign="${KERNEL_SIGN:--ophub}"
sign="${sign// /-}"
[[ "${sign:0:1}" == "-" ]] || sign="-${sign}"

if [[ "${NEED_POST:-false}" != "true" ]]; then
    echo "No external modules or removals requested; kernel output left untouched."
else
    if [[ "${NEED_EXT_BUILD:-false}" == "true" ]]; then
        if [[ -z "$(docker ps -q -f "name=${CONTAINER}")" ]]; then
            docker start "${CONTAINER}" >/dev/null 2>&1 || {
                echo "::error::OPHUB container '${CONTAINER}' is not running; cannot build external modules."
                exit 1
            }
            sleep 3
        fi
        cp -f "${SCRIPT_DIR}/kernel_modules_build.sh" "${EXT}/kernel_modules_build.sh"
        # Decide, per compiled kernel, which modules to build and which patches to apply.
        python3 "${SCRIPT_DIR}/kernel_ext.py" plan --ext "${EXT}" --trees "${BUILD_ROOT}/compile-kernel/kernel"
        echo "::group::Build external kernel modules"
        docker exec \
            -e KSRC_ROOT="${CPATH}/kernel" -e EXT_DIR="${CPATH}/ext" \
            -e SIGN="${sign}" -e TOOLCHAIN="${KERNEL_TOOLCHAIN:-gcc}" \
            -e EXT_ALLOW_FAIL="$([[ "${MODULE_FAILURE:-stop}" == "skip" ]] && echo true || echo false)" \
            "${CONTAINER}" bash "${CPATH}/ext/kernel_modules_build.sh"
        echo "::endgroup::"
        if [[ -s "${EXT}/failed.txt" ]]; then
            echo "::warning::Modul gagal dibangun dan DILEWATI (module_failure=skip): $(tr '\n' ' ' <"${EXT}/failed.txt")"
            if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
                { echo "### Modul kernel yang dilewati"; sed 's/^/- /' "${EXT}/failed.txt"; } >>"${GITHUB_STEP_SUMMARY}"
            fi
        fi
    fi

    # Verify kernel options requested through the config fragment (best effort, warnings only)
    if [[ -d "${BUILD_ROOT}/compile-kernel/kernel" ]]; then
        for tree in "${BUILD_ROOT}"/compile-kernel/kernel/*/; do
            [[ -f "${tree}.config" ]] || continue
            ver="$(grep -m1 -oE '^# Linux/arm64 [0-9]+\.[0-9]+' "${tree}.config" | awk '{print $3}')"
            [[ -n "${ver}" ]] || continue
            python3 "${SCRIPT_DIR}/kernel_config.py" verify --config "${tree}.config" --series "${ver}" \
                --file "${WORKSPACE}/config/kernel/config.fragment" \
                --spec "${KERNEL_CONFIG_EXTRA:-}" || true
        done
    fi

    echo "::group::Repack kernel packages"
    sudo python3 "${SCRIPT_DIR}/kernel_repack.py" --output "${OUTDIR}" --stage "${EXT}/stage" \
        --remove-file "${EXT}/remove.list" --manifest-dir "${OUTDIR}"
    echo "::endgroup::"
fi

# We forced delete_source=false to keep trees for the module build; honour the user's choice now.
if [[ "${KERNEL_DELETE_SOURCE:-false}" == "true" && -d "${BUILD_ROOT}/compile-kernel/kernel" ]]; then
    echo "Cleaning kernel source trees (delete_source=true)."
    sudo rm -rf "${BUILD_ROOT}"/compile-kernel/kernel/* || true
fi
sudo rm -rf "${EXT}/work" || true
ls -lh "${OUTDIR}" || true
