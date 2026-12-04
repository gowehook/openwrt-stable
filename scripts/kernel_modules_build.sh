#!/bin/bash
#==============================================================================
# kernel_modules_build.sh - build external (out-of-tree) kernel modules.
#
# Runs INSIDE the OPHUB docker container (after the OPHUB kernel compile finished and
# while the compiled kernel source trees still exist), with the same toolchain
# settings OPHUB used, so the modules match the kernel's vermagic / CRCs.
#
# Environment:
#   KSRC_ROOT   dir containing the compiled kernel source trees  (default /opt/kernel/compile-kernel/kernel)
#   EXT_DIR     dir with modules.list, src/ (local sources); stage/ is written here
#   SIGN        kernel signature used for compile, e.g. -custom
#   TOOLCHAIN   gcc | gcc-15.3 | clang  (same value passed to the OPHUB compile)
#   JOBS        parallel jobs (default: nproc)
#   EXT_ALLOW_FAIL  true -> keep going when a module fails (default false)
#
# modules.list line: name|type|source|ref|subdir|make_args|autoload
#==============================================================================
set -uo pipefail

KSRC_ROOT="${KSRC_ROOT:-/opt/kernel/compile-kernel/kernel}"
EXT_DIR="${EXT_DIR:-/opt/kernel/compile-kernel/ext}"
SIGN="${SIGN:--custom}"
TOOLCHAIN="${TOOLCHAIN:-gcc}"
JOBS="${JOBS:-$(nproc)}"
EXT_ALLOW_FAIL="${EXT_ALLOW_FAIL:-false}"
TOOLCHAIN_ROOT="${TOOLCHAIN_ROOT:-/usr/local/toolchain}"
LIST="${EXT_DIR}/modules.list"
STAGE="${EXT_DIR}/stage"
WORK="${EXT_DIR}/work"
failures=0

info() { echo -e "[ \033[94mINFO\033[0m ] $*"; }
ok() { echo -e "[ \033[92mOK\033[0m ] $*"; }
err() { echo -e "[ \033[91mERROR\033[0m ] $*"; }

[[ -s "${LIST}" ]] || { info "No external modules requested."; exit 0; }
command -v make >/dev/null || { err "make not found"; exit 1; }

#---- toolchain (mirrors armbian_compile_kernel.sh) -----------------------------
MFLAGS=""
if [[ "${TOOLCHAIN}" == clang* ]]; then
    export PATH="${HOME}/.cargo/bin:${PATH}"
    CROSS_COMPILE="aarch64-linux-gnu-"
    CC="ccache clang"
    LD="ld.lld"
    MFLAGS="LLVM=1 LLVM_IAS=1"
    STRIP_BIN="llvm-strip"
else
    hint=""
    if [[ "${TOOLCHAIN}" =~ ^gcc-([0-9]+\.[0-9]+) ]]; then hint="arm-gnu-toolchain-${BASH_REMATCH[1]}"; fi
    gccbin=""
    while IFS= read -r d; do
        if [[ -z "${hint}" || "${d}" == *"${hint}"* ]]; then gccbin="${d}"; break; fi
    done < <(ls -dt "${TOOLCHAIN_ROOT}"/*/bin 2>/dev/null)
    [[ -n "${gccbin}" ]] || { err "No GCC toolchain found in ${TOOLCHAIN_ROOT} (hint='${hint}')."; exit 1; }
    export PATH="${gccbin}:${PATH}"
    CROSS_COMPILE="${gccbin}/aarch64-none-linux-gnu-"
    CC="ccache ${CROSS_COMPILE}gcc"
    LD="${CROSS_COMPILE}ld.bfd"
    STRIP_BIN="${CROSS_COMPILE}strip"
fi
command -v "${STRIP_BIN}" >/dev/null 2>&1 || STRIP_BIN="strip"
export CCACHE_DIR="${CCACHE_DIR:-/root/.ccache}"
info "Toolchain: ${TOOLCHAIN} | CROSS_COMPILE=${CROSS_COMPILE} | jobs=${JOBS}"

mkdir -p "${STAGE}" "${WORK}"

#---- sources are fetched lazily, once per module ---------------------------------
declare -A SRC_DIR
declare -A SRC_FAILED
ensure_src() { # name kind src ref
    local name="$1" kind="$2" src="$3" ref="$4" dest="${WORK}/src-$1"
    [[ -n "${SRC_DIR[${name}]:-}" ]] && return 0
    [[ -n "${SRC_FAILED[${name}]:-}" ]] && return 1
    rm -rf "${dest}"
    if [[ "${kind}" == "git" ]]; then
        info "Fetching ${name} from ${src} ${ref:+(ref: ${ref})}"
        if [[ -n "${ref}" ]]; then
            git clone --depth=1 -b "${ref}" "${src}" "${dest}" 2>/dev/null ||
                { rm -rf "${dest}"; git clone "${src}" "${dest}" && git -C "${dest}" checkout -q "${ref}"; }
        else
            git clone --depth=1 "${src}" "${dest}"
        fi
        if [[ $? -ne 0 ]]; then
            err "Cannot fetch ${name}"
            SRC_FAILED["${name}"]=1
            return 1
        fi
    else
        if [[ ! -d "${EXT_DIR}/src/${name}" ]]; then
            err "Local source for ${name} missing"
            SRC_FAILED["${name}"]=1
            return 1
        fi
        cp -a "${EXT_DIR}/src/${name}" "${dest}"
    fi
    SRC_DIR["${name}"]="${dest}"
}

apply_patches() { # name dir patchfile...
    local name="$1" dir="$2" pf rc
    shift 2
    for pf in "$@"; do
        local file="${EXT_DIR}/patches/${name}/${pf}"
        [[ -f "${file}" ]] || { err "${name}: patch file ${pf} missing"; return 1; }
        rc=1
        for lvl in -p1 -p0; do
            if patch "${lvl}" --no-backup-if-mismatch -s -d "${dir}" -i "${file}"; then
                info "${name}: applied patch ${pf} (${lvl})"
                rc=0
                break
            fi
        done
        [[ ${rc} -eq 0 ]] || { err "${name}: patch ${pf} does not apply"; return 1; }
    done
}

#---- build against every compiled kernel tree -----------------------------------
built_any=0
trees_seen=0
for tree in "${KSRC_ROOT}"/*/; do
    tree="${tree%/}"
    [[ -f "${tree}/.config" && -f "${tree}/Module.symvers" ]] || continue
    trees_seen=1
    if [[ -s "${tree}/include/config/kernel.release" ]]; then
        kver="$(cat "${tree}/include/config/kernel.release")"
    else
        kver="$(make -s -C "${tree}" ARCH=arm64 CROSS_COMPILE="${CROSS_COMPILE}" LOCALVERSION="${SIGN}" kernelrelease 2>/dev/null | tail -n1)"
    fi
    [[ -n "${kver}" ]] || { err "Cannot determine kernel release for ${tree}"; failures=$((failures + 1)); continue; }
    info "== Kernel tree ${tree##*/}  (release ${kver})"
    plan="${EXT_DIR}/plan/${tree##*/}.list"
    [[ -f "${plan}" ]] || { err "No build plan for ${tree##*/} (run: kernel_ext.py plan)"; failures=$((failures + 1)); continue; }
    [[ -s "${plan}" ]] || { info "No external module applies to kernel ${kver}."; continue; }

    while IFS='|' read -r -u 3 name kind src ref subdir margs auto patches; do
        [[ -n "${name}" ]] || continue
        ensure_src "${name}" "${kind}" "${src}" "${ref}" || { failures=$((failures + 1)); continue; }
        bdir="${WORK}/build-${kver}/${name}"
        rm -rf "${bdir}"
        mkdir -p "$(dirname "${bdir}")"
        cp -a "${SRC_DIR[${name}]}" "${bdir}"
        # shellcheck disable=SC2086
        apply_patches "${name}" "${bdir}" ${patches} || { failures=$((failures + 1)); continue; }
        mdir="${bdir}${subdir:+/${subdir}}"
        [[ -d "${mdir}" ]] || { err "${name}: subdir '${subdir}' not found"; failures=$((failures + 1)); continue; }

        native=0
        args=()
        for a in ${margs}; do
            if [[ "${a}" == "@native" ]]; then native=1; else args+=("${a}"); fi
        done

        info "Building ${name} for ${kver} ($([[ ${native} -eq 1 ]] && echo native || echo kbuild))"
        if [[ ${native} -eq 1 ]]; then
            make -C "${mdir}" -j"${JOBS}" ARCH=arm64 CROSS_COMPILE="${CROSS_COMPILE}" ${MFLAGS} \
                KSRC="${tree}" KDIR="${tree}" KERNELDIR="${tree}" KERNEL_SRC="${tree}" KVER="${kver}" \
                LOCALVERSION="${SIGN}" CC="${CC}" LD="${LD}" "${args[@]}"
        else
            make -C "${tree}" -j"${JOBS}" ARCH=arm64 CROSS_COMPILE="${CROSS_COMPILE}" ${MFLAGS} \
                LOCALVERSION="${SIGN}" CC="${CC}" LD="${LD}" M="${mdir}" "${args[@]}" modules
        fi
        rc=$?
        mapfile -t kos < <(find "${bdir}" -type f -name '*.ko' 2>/dev/null | sort)
        if [[ ${rc} -ne 0 || ${#kos[@]} -eq 0 ]]; then
            err "${name}: build failed for ${kver} (rc=${rc}, ${#kos[@]} .ko produced)"
            failures=$((failures + 1))
            continue
        fi

        names=()
        for ko in "${kos[@]}"; do
            base="$(basename "${ko}")"
            "${STRIP_BIN}" --strip-debug "${ko}" 2>/dev/null || true
            vm="$(modinfo -F vermagic "${ko}" 2>/dev/null || true)"
            if [[ -n "${vm}" && "${vm%% *}" != "${kver}" ]]; then
                err "${name}/${base}: vermagic '${vm%% *}' != kernel '${kver}'"
                failures=$((failures + 1))
            fi
            install -D -m 0644 "${ko}" "${STAGE}/${kver}/extra/${name}/${base}"
            names+=("${base%.ko}")
        done
        names_csv="$(
            IFS=,
            echo "${names[*]}"
        )"
        echo "${name}|${auto:-yes}|${names_csv}" >>"${STAGE}/${kver}/manifest.txt"
        ok "${name}: ${#kos[@]} module(s) -> ${names_csv}"
        built_any=1
    done 3<"${plan}"
done

[[ ${trees_seen} -eq 1 ]] || { err "No compiled kernel tree was found to build against (is delete_source=true?)"; exit 1; }
if [[ ${failures} -gt 0 ]]; then
    err "${failures} problem(s) while building external modules."
    [[ "${EXT_ALLOW_FAIL}" == "true" ]] || exit 1
fi
ok "External module build finished."
