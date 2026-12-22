#!/usr/bin/env python3
"""Validate workflow inputs, detect conflicts and print an "effective inputs" summary (stdlib only).

Inputs arrive as environment variables IN_<NAME> (upper-case input name). Usage:
    check_inputs.py image      # workflow: Build OpenWrt stable system image
    check_inputs.py kernel     # workflow: Compile kernel (custom)

Errors stop the run in seconds (exit 1); warnings are annotations. Results (normalised values,
matrices, tag names) are written to $GITHUB_OUTPUT; a summary is appended to $GITHUB_STEP_SUMMARY.
"""
import json
import os
import re
import subprocess
import sys
import time

from config_profile import parse_profile_url

IP_RE = re.compile(r"^((25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(25[0-5]|2[0-4]\d|1?\d?\d)$")
KERNEL_ITEM_RE = re.compile(r"^\d+\.\d+\.y$")
SIGNATURE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")  # uname -r is limited to 64 characters
SIZE_RE = re.compile(r"^(?:(\d{3,5})/)?(\d{3,5})$")  # OPHUB remake -s: rootfs  or  boot/rootfs

errors, warnings, used, ignored = [], [], [], []


def inp(name, default=""):
    return os.environ.get("IN_" + name.upper(), default).strip()


def err(msg):
    errors.append(msg)


def warn(msg):
    warnings.append(msg)


def blank(value):
    return not value or not value.strip()


def normalise_signature(raw):
    """One name for both signatures: kernel gets '-<name>', the image banner gets '<name>'."""
    name = (raw or "").strip().replace(" ", "-").lstrip("-") or "custom"
    if not SIGNATURE_RE.match(name):
        err("signature hanya boleh berisi huruf, angka, '.', '_', '-', diawali huruf/angka, maksimal 40 karakter.")
    return name


def check_profile():
    url = inp("config_profile")
    if not url:
        return
    try:
        parse_profile_url(url)
    except ValueError as exc:
        err(f"config_profile: {exc}")
        return
    used.append(f"config_profile `{url}`")


def gh_release_assets(repo, tag):
    if not repo:
        return None
    res = subprocess.run(["gh", "api", f"repos/{repo}/releases/tags/{tag}"], capture_output=True, text=True)
    if res.returncode != 0:
        return []
    try:
        return [a["name"] for a in json.loads(res.stdout).get("assets", [])]
    except ValueError:
        return []


def write_outputs(pairs):
    path = os.environ.get("GITHUB_OUTPUT")
    lines = [f"{k}={v}" for k, v in pairs.items()]
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    else:
        print("\n".join(lines))


def write_summary(title):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"### {title}\n")
        if used:
            fh.write("**Dipakai:**\n" + "".join(f"- {u}\n" for u in used))
        if ignored:
            fh.write("**Diabaikan pada run ini:**\n" + "".join(f"- {i}\n" for i in ignored))
        if warnings:
            fh.write("**Peringatan:**\n" + "".join(f"- {w}\n" for w in warnings))
        if errors:
            fh.write("**Error:**\n" + "".join(f"- {e}\n" for e in errors))


def finish(title):
    for w in warnings:
        print(f"::warning::{w}")
    for e in errors:
        print(f"::error::{e}")
    write_summary(title)
    if errors:
        sys.exit(1)


# --------------------------------------------------------------------------- image workflow
def check_image():
    mode = inp("kernel_mode", "compile")
    release = inp("openwrt_release", "latest-stable")
    custom_ref = inp("openwrt_custom_ref")
    check_only = inp("check_only", "false") == "true"
    kernels = inp("openwrt_kernel", "6.12.y_6.18.y")
    usage = inp("kernel_usage", "stable")
    builder = normalise_signature(inp("signature"))
    sign = "-" + builder
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    series_branch = os.environ.get("SERIES_BRANCH", "openwrt")
    def_source = os.environ.get("DEFAULT_KERNEL_SOURCE", "")
    def_toolchain = os.environ.get("DEFAULT_KERNEL_TOOLCHAIN", "")

    if check_only:
        used.append("**check_only**: hanya validasi - tidak ada compile, upload, atau Release")

    # --- compile-only inputs vs kernel_mode
    compile_only = []
    for name in ("kernel_config_extra", "kernel_modules_extra", "kernel_modules_remove"):
        if not blank(inp(name)):
            compile_only.append(name)
    if inp("module_failure", "stop") != "stop":
        compile_only.append("module_failure=skip")
    if def_source and inp("kernel_source", def_source) != def_source:
        compile_only.append("kernel_source")
    if def_toolchain and inp("kernel_toolchain", def_toolchain) != def_toolchain:
        compile_only.append("kernel_toolchain")
    if mode != "compile":
        if compile_only:
            err(f"kernel_mode={mode} memakai kernel yang sudah jadi, sehingga input berikut TIDAK berlaku: "
                f"{', '.join(compile_only)}. Pilih kernel_mode=compile, atau kosongkan/kembalikan ke default.")
        ignored.append(f"opsi [KUSTOM-KERNEL] (kernel_mode={mode})")
        used.append(f"signature `{builder}` hanya untuk banner image (kernel_mode={mode} memakai kernel jadi)")
        if inp("kernel_publish", "true") == "true" and mode == "release":
            ignored.append("kernel_publish (tidak ada kernel yang dibangun)")
    else:
        used.append(f"kernel_mode=compile: kernel dibangun pada run ini, signature `{sign}`")

    # --- openwrt release / ref (OpenWrt 25.12+ / apk only)
    if release == "old-stable":
        err("old-stable (OpenWrt <= 24.10 dengan opkg) tidak didukung; project ini hanya menargetkan OpenWrt 25.12+ (apk).")
    if release == "custom" and blank(custom_ref):
        err("openwrt_release=custom membutuhkan openwrt_custom_ref (tag atau branch >= 25.12, mis. v25.12.5).")
    if release != "custom" and not blank(custom_ref):
        warn("openwrt_custom_ref diabaikan karena openwrt_release bukan 'custom'.")
        ignored.append("openwrt_custom_ref")

    # --- simple formats
    ip = inp("openwrt_ip", "192.168.1.1")
    if not IP_RE.match(ip):
        err(f"openwrt_ip '{ip}' bukan alamat IPv4 yang valid.")
    size = inp("openwrt_size")
    if size:
        match = SIZE_RE.match(size)
        if not match or int(match.group(2)) < 1024 or (match.group(1) and int(match.group(1)) < 256):
            err(f"openwrt_size '{size}' tidak valid: isi rootfs MiB (>= 1024, mis. 2048) "
                f"atau boot/rootfs (boot >= 256, mis. 512/2048).")
    check_profile()
    if blank(inp("openwrt_board", "all")):
        err("openwrt_board tidak boleh kosong (isi 'all' atau nama board).")
    items = [k for k in re.split(r"[_,\s]+", kernels) if k]
    for k in items:
        if not KERNEL_ITEM_RE.match(k):
            err(f"openwrt_kernel berisi '{k}': format yang benar seperti 6.12.y atau 6.12.y_6.18.y.")

    # --- kernel_mode=release needs a Release in THIS repo
    if mode == "release" and not errors:
        assets = gh_release_assets(repo, f"kernel_{usage}")
        if assets is not None:
            if not assets:
                err(f"kernel_mode=release membutuhkan Release 'kernel_{usage}' di repo ini, tetapi belum ada. "
                    f"Jalankan dulu kernel_mode=compile (dengan kernel_publish) atau workflow 'Compile kernel'.")
            else:
                for k in items:
                    series = k[:-2]
                    if not any(re.match(rf"^{re.escape(series)}\.\d+\.tar\.gz$", a) for a in assets):
                        avail = sorted(a for a in assets if not a.startswith('deb-') and not a.endswith('.ext-modules.txt'))
                        err(f"Release kernel_{usage} belum berisi kernel seri {series}. Tersedia: "
                            f"{', '.join(avail) or '(kosong)'}")

    # --- derived values
    matrix = {"include": [{"kernel_version": "none"}]}
    if mode == "compile":
        matrix = {"include": [{"kernel_version": k} for k in items]}
    kernel_repo = "ophub/kernel" if mode == "ophub" else repo
    build_tag = f"OpenWrt_openwrt_{series_branch}_{time.strftime('%Y.%m')}"
    used.append(f"OpenWrt `{release if release != 'custom' else custom_ref}`; board `{inp('openwrt_board', 'all')}`")
    used.append(f"kernel `{mode}`, seri `{kernels}`, tag keluarga `{usage}`")
    if inp("rootfs_reuse", "auto") == "rebuild":
        used.append("rootfs_reuse=rebuild: rootfs dibangun ulang walau identik")

    finish("Ringkasan input (hasil validasi)")
    write_outputs({
        "kernel_matrix": json.dumps(matrix, separators=(",", ":")),
        "kernel_sign": sign, "kernel_repo_slug": kernel_repo, "build_tag": build_tag, "builder": builder,
    })


# --------------------------------------------------------------------------- kernel workflow
def check_kernel():
    version = inp("kernel_version", "6.18.y")
    sign = "-" + normalise_signature(inp("signature"))
    check_profile()
    package = inp("kernel_package", "all")
    all_versions = [v for v in os.environ.get("ALL_KERNEL_VERSIONS", "").split() if v]
    if version != "all" and not KERNEL_ITEM_RE.match(version):
        err(f"kernel_version '{version}' tidak valid (contoh 6.12.y).")
    if package == "dtbs":
        having = [n for n in ("kernel_modules_extra", "kernel_modules_remove") if not blank(inp(n))]
        if having:
            warn(f"kernel_package=dtbs tidak membangun modul; input berikut diabaikan: {', '.join(having)}.")
            ignored.extend(having)
    if inp("check_only", "false") == "true":
        used.append("**check_only**: hanya validasi - tidak ada compile, upload, atau Release")
    used.append(f"kernel `{version}`, signature `{sign}`, tag rilis `kernel_{inp('kernel_usage', 'stable')}`")
    if version == "all":
        items = all_versions
    else:
        items = [version]
    matrix = {"include": [{"kernel_version": v} for v in items]}
    finish("Ringkasan input (hasil validasi)")
    write_outputs({"matrix": json.dumps(matrix, separators=(",", ":")), "sign": sign})


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("image", "kernel"):
        print(__doc__)
        sys.exit(2)
    (check_image if sys.argv[1] == "image" else check_kernel)()


if __name__ == "__main__":
    main()
