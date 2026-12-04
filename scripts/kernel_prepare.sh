#!/bin/bash
#==============================================================================
# kernel_prepare.sh - host side preparation before the OPHUB kernel compile.
#
# Reads customisations (files in config/kernel + workflow inputs) and produces:
#   * normalized external module list + removal list   (in <build root>/compile-kernel/ext)
#   * patched kernel config templates (.kernel-config) when a config fragment exists
#   * decisions exported to $GITHUB_OUTPUT for the compile step
#
# Environment (all optional unless noted):
#   WORKSPACE (default $GITHUB_WORKSPACE or cwd) | BUILD_ROOT (default /builder)
#   KERNEL_CONFIG_EXTRA, KERNEL_MODULES_EXTRA, KERNEL_MODULES_REMOVE (inputs)
#   CONFIG_FLAVOR, USE_PATCHES, KERNEL_PACKAGE, DELETE_SOURCE
#==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
[[ -f "${SCRIPT_DIR}/ophub-upstream.env" ]] && source "${SCRIPT_DIR}/ophub-upstream.env"
WORKSPACE="${WORKSPACE:-${GITHUB_WORKSPACE:-$(pwd)}}"
BUILD_ROOT="${BUILD_ROOT:-/builder}"
CFG="${WORKSPACE}/config/kernel"
EXT="${BUILD_ROOT}/compile-kernel/ext"
CONFIG_FLAVOR="${CONFIG_FLAVOR:-${KCFG_DEFAULT_FLAVOR:-stable}}"
KCFG_REPO="${KCFG_REPO:-https://github.com/ophub/kernel}"
KCFG_BRANCH="${KCFG_BRANCH:-main}"
KCFG_PATH="${KCFG_PATH:-kernel-config/release}"
OUT="${GITHUB_OUTPUT:-/dev/stdout}"
TMP="${RUNNER_TEMP:-/tmp}"

mkdir -p "${EXT}/src"
rm -rf "${EXT}/stage" "${EXT}/work" "${EXT}/modules.list" "${EXT}/remove.list"

#---- recipes (bundles from config/recipes/*.conf) ----------------------------------
RECIPE_DIR="${EXT}/recipes"
rm -rf "${RECIPE_DIR}"
python3 "${SCRIPT_DIR}/recipes.py" expand --kind kernel --names "${RECIPES:-}" \
    --dir "${WORKSPACE}/config/recipes" --out "${RECIPE_DIR}"

#---- external modules + removal list (order: config file, recipes, workflow input) -----
python3 "${SCRIPT_DIR}/kernel_ext.py" modules --file "${CFG}/modules.txt" --file "${RECIPE_DIR}/modules.txt" \
    --spec "${KERNEL_MODULES_EXTRA:-}" --out "${EXT}/modules.list"
python3 "${SCRIPT_DIR}/kernel_ext.py" remove --file "${CFG}/modules-remove.txt" --file "${RECIPE_DIR}/modules-remove.txt" \
    --spec "${KERNEL_MODULES_REMOVE:-}" --out "${EXT}/remove.list"

while IFS='|' read -r name kind src _rest; do
    [[ "${kind:-}" == "local" ]] || continue
    [[ -d "${WORKSPACE}/${src}" ]] || { echo "::error::Local module source not found: ${src}"; exit 1; }
    rm -rf "${EXT}/src/${name}"
    cp -a "${WORKSPACE}/${src}" "${EXT}/src/${name}"
done <"${EXT}/modules.list"

need_ext_build="false"
need_post="false"
if [[ -s "${EXT}/modules.list" ]]; then
    need_ext_build="true"
    need_post="true"
    # Patches: download / copy now and test them against the module sources BEFORE the long compile.
    python3 "${SCRIPT_DIR}/kernel_ext.py" fetch --ext "${EXT}" --workspace "${WORKSPACE}"
    if [[ "${SKIP_PREFLIGHT:-false}" != "true" ]]; then
        python3 "${SCRIPT_DIR}/kernel_ext.py" preflight --ext "${EXT}" --series "${KERNEL_SERIES:-}" \
            --workspace "${WORKSPACE}"
    fi
fi
[[ -s "${EXT}/remove.list" ]] && need_post="true"
if [[ "${KERNEL_PACKAGE:-all}" == "dtbs" && "${need_post}" == "true" ]]; then
    echo "::warning::kernel_package=dtbs builds no modules; external modules / removals are ignored."
    need_ext_build="false"
    need_post="false"
fi

#---- kernel config templates ------------------------------------------------------
frag_file="${CFG}/config.fragment"
has_frag="false"
kce="${KERNEL_CONFIG_EXTRA:-}"
if [[ -n "${kce//[[:space:]]/}" ]]; then has_frag="true"; fi
if [[ -s "${RECIPE_DIR}/config.fragment" ]] && grep -qE '^\s*([^#[:space:]]|# CONFIG_[A-Za-z0-9_]+ is not set)' "${RECIPE_DIR}/config.fragment"; then
    has_frag="true"
fi
if [[ -f "${frag_file}" ]] && grep -qE '^\s*([^#[:space:]]|# CONFIG_[A-Za-z0-9_]+ is not set)' "${frag_file}"; then
    has_frag="true"
fi

kernel_config_dir=""
config_flavor_arg=""
if [[ "${has_frag}" == "true" ]]; then
    echo "Kernel config fragment detected; preparing patched templates (flavor: ${CONFIG_FLAVOR})."
    rm -rf "${TMP}/kcfg" "${WORKSPACE}/.kernel-config"
    git clone --quiet --depth=1 --filter=blob:none --sparse -b "${KCFG_BRANCH}" "${KCFG_REPO}" "${TMP}/kcfg"
    git -C "${TMP}/kcfg" sparse-checkout set "${KCFG_PATH}/${CONFIG_FLAVOR}"
    [[ -d "${TMP}/kcfg/${KCFG_PATH}/${CONFIG_FLAVOR}" ]] ||
        { echo "::error::Config flavor '${CONFIG_FLAVOR}' not found in ${KCFG_REPO}/${KCFG_PATH}"; exit 1; }
    python3 "${SCRIPT_DIR}/kernel_config.py" apply \
        --src "${TMP}/kcfg/${KCFG_PATH}/${CONFIG_FLAVOR}" --dst "${WORKSPACE}/.kernel-config" \
        --file "${frag_file}" --file "${RECIPE_DIR}/config.fragment" --spec "${KERNEL_CONFIG_EXTRA:-}"
    kernel_config_dir=".kernel-config"
else
    [[ "${CONFIG_FLAVOR}" != "${KCFG_DEFAULT_FLAVOR:-stable}" ]] && config_flavor_arg="${CONFIG_FLAVOR}"
fi

#---- patches ----------------------------------------------------------------------
kernel_patch_dir=""
auto_patch="false"
if [[ "${USE_PATCHES:-true}" == "true" ]] && find "${CFG}/patches" -name '*.patch' 2>/dev/null | grep -q .; then
    kernel_patch_dir="config/kernel/patches"
    auto_patch="true"
    echo "Custom kernel patches found:"
    find "${CFG}/patches" -name '*.patch' | sed "s|${WORKSPACE}/||"
fi

#---- source tree must survive when we build external modules ----------------------
delete_source_effective="${DELETE_SOURCE:-false}"
[[ "${need_ext_build}" == "true" ]] && delete_source_effective="false"

{
    echo "kernel_config_dir=${kernel_config_dir}"
    echo "config_flavor_arg=${config_flavor_arg}"
    echo "kernel_patch_dir=${kernel_patch_dir}"
    echo "auto_patch=${auto_patch}"
    echo "need_ext_build=${need_ext_build}"
    echo "need_post=${need_post}"
    echo "has_fragment=${has_frag}"
    echo "delete_source_effective=${delete_source_effective}"
} >>"${OUT}"
