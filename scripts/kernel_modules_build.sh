#!/bin/bash
#==============================================================================
# kernel_modules_build.sh - build external (out-of-tree) kernel modules.
#
# Runs INSIDE the OPHUB docker container (after the OPHUB kernel compile finished and
# while the compiled kernel source trees still exist), with the same toolchain
# settings OPHUB used, so the modules match the kernel's vermagic / CRCs.
#
# How ONE module is built (per kernel tree):
#   1. kbuild  make -C <kernel tree> M=<module dir> modules   (+ CONFIG_X=m found by `kernel_ext.py hints`)
#   2. native  only when step 1 ended with rc=0 but ZERO .ko ("nothing to build"): run the project's
#              own Makefile with KSRC/KDIR/KERNELDIR/KVER pointing at the kernel tree.
#   `@native` in make_args skips step 1.  Other special token: `@ksrc=NAME` (symlink to the kernel tree).
#
# Files written for the host side (kernel_post.sh) under ${EXT_DIR}:
#   failed.txt                    one line per failed module (existing format)
#   results.txt                   status|kernel|module|mode|detail      (ok / fail)
#   logs/<kernel>-<module>.log    full build log of a FAILED module
#   logs/<kernel>-<module>.hint   human readable advice (Indonesian) for a FAILED module
#==============================================================================
set -uo pipefail

export PATH="${PATH}:/usr/sbin:/sbin"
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
LOGS="${EXT_DIR}/logs"
RESULTS="${EXT_DIR}/results.txt"
HINTS_PY="${HINTS_PY:-${EXT_DIR}/kernel_ext.py}"
failures=0
BUILD_RC=0

info() { echo -e "[ \033[94mINFO\033[0m ] $*"; }
ok() { echo -e "[ \033[92mOK\033[0m ] $*"; }
err() { echo -e "[ \033[91mERROR\033[0m ] $*"; }
warn() { echo -e "[ \033[93mWARN\033[0m ] $*"; }
fail_mod() { # <module> <kernel> <reason>
    err "$1 ($2): $3"
    failures=$((failures + 1))
    echo "$1 [kernel $2]: $3" >>"${EXT_DIR}/failed.txt"
    echo "fail|$2|$1|${mode:-?}|$3" >>"${RESULTS}"
}

[[ -s "${LIST}" ]] || { info "No external modules requested."; exit 0; }
command -v make >/dev/null || { err "make not found"; exit 1; }

CCACHE_BIN=""
command -v ccache >/dev/null 2>&1 && CCACHE_BIN="ccache "
export CCACHE_DIR="${CCACHE_DIR:-/root/.ccache}"

setup_toolchain() { # <tree>
    local tree="$1" use_clang=0
    if [[ "${TOOLCHAIN}" == clang* ]] || grep -q '^CONFIG_CC_IS_CLANG=y' "${tree}/.config" 2>/dev/null; then
        use_clang=1
    fi
    MFLAGS=""
    if [[ ${use_clang} -eq 1 ]]; then
        export PATH="${HOME}/.cargo/bin:${PATH}"
        CROSS_COMPILE="aarch64-linux-gnu-"
        CC="${CCACHE_BIN}clang"
        LD="ld.lld"
        MFLAGS="LLVM=1 LLVM_IAS=1"
        STRIP_BIN="llvm-strip"
    else
        local hint="" gccbin="" d
        if [[ "${TOOLCHAIN}" =~ ^gcc-([0-9]+\.[0-9]+) ]]; then hint="arm-gnu-toolchain-${BASH_REMATCH[1]}"; fi
        while IFS= read -r d; do
            if [[ -z "${hint}" || "${d}" == *"${hint}"* ]]; then gccbin="${d}"; break; fi
        done < <(ls -dt "${TOOLCHAIN_ROOT}"/*/bin 2>/dev/null)
        if [[ -n "${gccbin}" ]]; then
            export PATH="${gccbin}:${PATH}"
            if [[ -x "${gccbin}/aarch64-none-linux-gnu-gcc" ]]; then
                CROSS_COMPILE="${gccbin}/aarch64-none-linux-gnu-"
            elif [[ -x "${gccbin}/aarch64-linux-gnu-gcc" ]]; then
                CROSS_COMPILE="${gccbin}/aarch64-linux-gnu-"
            else
                CROSS_COMPILE=""
            fi
        elif command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
            CROSS_COMPILE="aarch64-linux-gnu-"
        elif command -v gcc >/dev/null 2>&1; then
            CROSS_COMPILE=""
        else
            err "No GCC toolchain found in ${TOOLCHAIN_ROOT} or PATH."
            return 1
        fi
        CC="${CCACHE_BIN}${CROSS_COMPILE}gcc"
        LD="${CROSS_COMPILE}ld.bfd"
        command -v "${LD}" >/dev/null 2>&1 || LD="${CROSS_COMPILE}ld"
        STRIP_BIN="${CROSS_COMPILE}strip"
    fi
    command -v "${STRIP_BIN}" >/dev/null 2>&1 || STRIP_BIN="strip"
    info "Toolchain: ${TOOLCHAIN} | CC=${CC} | CROSS_COMPILE=${CROSS_COMPILE:-native} | jobs=${JOBS}"
}

mkdir -p "${STAGE}" "${WORK}" "${LOGS}"
: >"${RESULTS}"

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
            git clone --quiet --depth=1 -b "${ref}" "${src}" "${dest}" 2>/dev/null || {
                rm -rf "${dest}"
                git clone --quiet --filter=blob:none "${src}" "${dest}" 2>/dev/null || git clone --quiet "${src}" "${dest}"
                git -C "${dest}" checkout -q "${ref}"
            }
        else
            git clone --quiet --depth=1 "${src}" "${dest}"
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

# Remove prebuilt / leftover build products so everything is compiled from source.
# (find does not follow symlinks, so a @ksrc link into the kernel tree is never touched.)
clean_outputs() { # <dir>
    find "$1" -type d -name '.tmp_versions' -exec rm -rf {} + 2>/dev/null || true
    find "$1" -type f \( -name '*.ko' -o -name '*.o' -o -name 'built-in.a' -o -name '*.mod' \
        -o -name '*.mod.c' -o -name '.*.cmd' -o -name 'Module.symvers' -o -name 'modules.order' \) -delete 2>/dev/null || true
}

build_kbuild() { # <tree> <mdir> <log> [extra make args...]   -> BUILD_RC
    local tree="$1" mdir="$2" log="$3"
    shift 3
    echo "+ make -C ${tree##*/} M=${mdir##*/} modules $*" | tee -a "${log}"
    make -C "${tree}" -j"${JOBS}" ARCH=arm64 CROSS_COMPILE="${CROSS_COMPILE}" ${MFLAGS} \
        LOCALVERSION="${SIGN}" CC="${CC}" LD="${LD}" M="${mdir}" "$@" modules 2>&1 | tee -a "${log}"
    BUILD_RC=${PIPESTATUS[0]}
}

build_native() { # <tree> <kver> <mdir> <log> [extra make args...]   -> BUILD_RC
    local tree="$1" kver="$2" mdir="$3" log="$4"
    shift 4
    echo "+ (cd ${mdir##*/} && make KSRC=${tree##*/} KVER=${kver} $*)" | tee -a "${log}"
    # Run inside a subshell cd so Makefiles using $(PWD) receive ${mdir}.
    ( cd "${mdir}" && make -j"${JOBS}" ARCH=arm64 CROSS_COMPILE="${CROSS_COMPILE}" ${MFLAGS} \
        KSRC="${tree}" KDIR="${tree}" KERNELDIR="${tree}" KERNEL_SRC="${tree}" KVER="${kver}" \
        LOCALVERSION="${SIGN}" CC="${CC}" LD="${LD}" "$@" ) 2>&1 | tee -a "${log}"
    BUILD_RC=${PIPESTATUS[0]}
}

# Extra CONFIG_X=m arguments for a kbuild build (stdout = arguments).  The explanation goes to the log
# and to <hintfile>, which diagnose() reuses when the module still fails.
auto_args() { # <mdir> <root> <tree> <make_args> <hintfile>
    : >"$5"
    command -v python3 >/dev/null 2>&1 && [[ -f "${HINTS_PY}" ]] || return 0
    python3 "${HINTS_PY}" hints --dir "$1" --root "$2" --kconfig "$3/.config" --args "$4" 2>"$5" || true
    cat "$5" >&2 || true
}

# Turn a failed build into advice. Prints to the log and writes ${LOGS}/<kver>-<name>.hint
diagnose() { # <name> <kver> <log> <rc> <nko> <mode> [<hintfile>]
    local name="$1" kver="$2" log="$3" rc="$4" nko="$5" bmode="$6" hfile="${7:-}" hint="" l
    add() { hint+="- $1"$'\n'; }
    if [[ -n "${hfile}" && -s "${hfile}" ]]; then # warnings/errors found by the static analysis
        while IFS= read -r l; do
            [[ "${l}" =~ ^hint\[(error|warn)\]:\ (.*)$ ]] && add "${BASH_REMATCH[2]}"
        done <"${hfile}"
    fi
    if [[ "${rc}" -eq 0 && "${nko}" -eq 0 ]]; then
        add "Build selesai (rc=0) tetapi TIDAK ada .ko: Makefile tidak mendeklarasikan modul untuk kbuild."
        add "Periksa kolom subdir (folder yang memuat obj-m), atau isi make_args dengan CONFIG_<CHIP>=m (mis. CONFIG_RTL8189FS=m)."
        add "Jika proyek dibangun lewat 'make' miliknya sendiri, tambahkan @native (opsional @ksrc=kernel)."
    fi
    if grep -qE "No rule to make target 'modules'|No targets specified|Makefile:[0-9]+: \*\*\* .*(KSRC|KERNELDIR|KDIR)" "${log}" 2>/dev/null; then
        add "Makefile proyek tampak bukan kbuild murni: gunakan @native di make_args."
    fi
    if grep -qE "error: (implicit declaration|.*has no member named|too (many|few) arguments to function|incompatible (function )?pointer|.*undeclared)|fatal error: .*\.h: No such file" "${log}" 2>/dev/null; then
        add "Kode modul tidak cocok dengan API kernel ${kver%.*}: pakai patch bersyarat (kolom patches, mis. '>=6.12.101:URL'), pin ref/commit yang cocok, atau batasi kolom kernel (mis. '=6.12'); sementara itu bisa module_failure=skip."
    fi
    if grep -qE "\[-Werror=|cc1: (all|some) warnings being treated as errors" "${log}" 2>/dev/null; then
        add "Peringatan compiler dijadikan error: tambahkan KCFLAGS=-Wno-error di make_args."
        add "Bila Kbuild/Makefile modul sendiri memuat -Werror (ccflags-y), flag itu datang SETELAH KCFLAGS dan menang: hapus -Werror lewat patch pada source modul."
    fi
    if grep -qE "modpost: .*undefined!|ERROR: modpost: .*undefined" "${log}" 2>/dev/null; then
        add "Simbol kernel tidak tersedia: aktifkan opsi kernel yang dibutuhkan lewat config/kernel/config.fragment (mis. CONFIG_CFG80211=m)."
    fi
    if grep -qE "Permission denied|No space left on device" "${log}" 2>/dev/null; then
        add "Masalah izin/ruang disk di runner (lihat log di atas)."
    fi
    [[ -n "${hint}" ]] || add "Lihat 20-35 baris terakhir log di atas; perbaiki make_args/patch/subdir lalu jalankan ulang (ccache membuat re-run kernel jauh lebih cepat)."
    echo "--- Saran untuk ${name} (${kver}, mode ${bmode}) ---"
    printf '%s' "${hint}"
    {
        echo "Modul ${name} (kernel ${kver}) gagal - mode build: ${bmode}"
        printf '%s' "${hint}"
    } >"${LOGS}/${kver}-${name}.hint"
    cp -f "${log}" "${LOGS}/${kver}-${name}.log" 2>/dev/null || true
}

trees_seen=0
for tree in "${KSRC_ROOT}"/*/; do
    tree="${tree%/}"
    [[ -f "${tree}/.config" && -f "${tree}/Module.symvers" ]] || continue
    trees_seen=1
    setup_toolchain "${tree}" || { failures=$((failures + 1)); continue; }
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
        mode="kbuild"
        hint_file=""
        echo "::group::[ext] ${name} (${kver})"
        ensure_src "${name}" "${kind}" "${src}" "${ref}" || { echo "::endgroup::"; fail_mod "${name}" "${kver}" "source cannot be fetched"; continue; }
        bdir="${WORK}/build-${kver}/${name}"
        rm -rf "${bdir}"
        mkdir -p "$(dirname "${bdir}")"
        cp -a "${SRC_DIR[${name}]}" "${bdir}"
        # shellcheck disable=SC2086
        apply_patches "${name}" "${bdir}" ${patches} || { echo "::endgroup::"; fail_mod "${name}" "${kver}" "patch does not apply"; continue; }
        mdir="${bdir}${subdir:+/${subdir}}"
        [[ -d "${mdir}" ]] || { echo "::endgroup::"; fail_mod "${name}" "${kver}" "subdir '${subdir}' not found"; continue; }

        clean_outputs "${bdir}"

        native=0
        ksrc_link=""
        args=()
        for a in ${margs}; do
            if [[ "${a}" == "@native" ]]; then
                native=1
            elif [[ "${a}" == @ksrc=* ]]; then
                ksrc_link="${a#@ksrc=}"
            else
                args+=("${a}")
            fi
        done
        if [[ -n "${ksrc_link}" ]]; then
            [[ "${ksrc_link}" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "::endgroup::"; fail_mod "${name}" "${kver}" "invalid @ksrc name"; continue; }
            ln -sfn "${tree}" "${mdir}/${ksrc_link}"
            info "${name}: ${ksrc_link} -> ${tree##*/}"
        fi

        build_log="${bdir}/build.log"
        : >"${build_log}"
        extra=()
        if [[ ${native} -eq 1 ]]; then
            mode="native"
            info "Building ${name} for ${kver} (native: project Makefile)"
            build_native "${tree}" "${kver}" "${mdir}" "${build_log}" "${args[@]}"
        else
            # CONFIG_<CHIP>=m that kbuild would otherwise never see (Realtek-style Makefiles).
            hint_file="${bdir}.hints"
            while IFS= read -r a; do
                [[ "${a}" =~ ^CONFIG_[A-Za-z0-9_]+=m$ ]] && extra+=("${a}")
            done < <(auto_args "${mdir}" "${bdir}" "${tree}" "${margs}" "${hint_file}")
            info "Building ${name} for ${kver} (kbuild${extra[*]:+ + ${extra[*]}})"
            build_kbuild "${tree}" "${mdir}" "${build_log}" "${args[@]}" "${extra[@]}"
        fi
        rc=${BUILD_RC}
        mapfile -t kos < <(find "${bdir}" -type f -name '*.ko' 2>/dev/null | sort)

        # kbuild "succeeded" without building anything -> the project builds through its own Makefile.
        if [[ ${native} -eq 0 && ${rc} -eq 0 && ${#kos[@]} -eq 0 ]]; then
            warn "${name}: kbuild selesai (rc=0) tanpa menghasilkan .ko -> mencoba Makefile proyek (native fallback)"
            clean_outputs "${bdir}"
            mode="kbuild -> native fallback"
            build_native "${tree}" "${kver}" "${mdir}" "${build_log}" "${args[@]}"
            rc=${BUILD_RC}
            mapfile -t kos < <(find "${bdir}" -type f -name '*.ko' 2>/dev/null | sort)
        fi
        echo "::endgroup::"

        if [[ ${rc} -ne 0 || ${#kos[@]} -eq 0 ]]; then
            echo "--- Last 35 lines of ${name} (${kver}) build log ---"
            tail -n 35 "${build_log}" || true
            diagnose "${name}" "${kver}" "${build_log}" "${rc}" "${#kos[@]}" "${mode}" "${hint_file}"
            fail_mod "${name}" "${kver}" "build failed (rc=${rc}, ${#kos[@]} .ko produced, mode: ${mode})"
            continue
        fi

        bad=0
        for ko in "${kos[@]}"; do
            "${STRIP_BIN}" --strip-debug "${ko}" 2>/dev/null || true
            vm="$(modinfo -F vermagic "${ko}" 2>/dev/null || true)"
            if [[ -n "${vm}" && "${vm%% *}" != "${kver}" ]]; then
                fail_mod "${name}" "${kver}" "$(basename "${ko}") vermagic '${vm%% *}' != kernel '${kver}'"
                bad=1
            fi
        done
        [[ ${bad} -eq 0 ]] || continue

        names=()
        for ko in "${kos[@]}"; do
            base="$(basename "${ko}")"
            install -D -m 0644 "${ko}" "${STAGE}/${kver}/extra/${name}/${base}"
            names+=("${base%.ko}")
        done
        names_csv="$(
            IFS=,
            echo "${names[*]}"
        )"
        echo "${name}|${auto:-yes}|${names_csv}" >>"${STAGE}/${kver}/manifest.txt"
        echo "ok|${kver}|${name}|${mode}|${names_csv}" >>"${RESULTS}"
        ok "${name}: ${#kos[@]} module(s) -> ${names_csv} [${mode}]"
    done 3<"${plan}"
done

[[ ${trees_seen} -eq 1 ]] || { err "No compiled kernel tree was found to build against (is delete_source=true?)"; exit 1; }

echo "== Ringkasan modul eksternal =="
while IFS='|' read -r st kv nm md detail; do
    [[ -n "${st}" ]] || continue
    if [[ "${st}" == "ok" ]]; then
        printf '  [ OK ]  %-14s kernel %-22s %s (%s)\n' "${nm}" "${kv}" "${detail}" "${md}"
    else
        printf '  [GAGAL] %-14s kernel %-22s %s\n' "${nm}" "${kv}" "${detail}"
    fi
done <"${RESULTS}"

if [[ ${failures} -gt 0 ]]; then
    err "${failures} problem(s) while building external modules (see failed.txt)."
    [[ "${EXT_ALLOW_FAIL}" == "true" ]] || exit 1
    warn "module_failure=skip: ${failures} module(s) DILEWATI, kernel tetap dilanjutkan tanpa modul tersebut."
else
    ok "External module build finished: semua modul berhasil."
fi
