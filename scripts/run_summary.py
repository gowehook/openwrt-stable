#!/usr/bin/env python3
"""Run description: job summary + notice annotation shown on the workflow run page (stdlib only).

    run_summary.py image      # workflow: Build OpenWrt stable system image
    run_summary.py kernel     # workflow: Compile kernel (custom)

Workflow inputs arrive as IN_<NAME>, values computed by earlier steps as PLAN_<NAME> and
PROFILE_<NAME>. Only inputs that were actually filled in are listed; the rest are named in one line.
(`run-name:` cannot show computed values such as the rootfs fingerprint, so they appear here.)
"""
import os
import re
import sys

# inputs shown in the "extra content" section: name -> how to split it into list items
ROOTFS_INPUTS = (("extra_packages", "packages"), ("extra_sources", "lines"),
                 ("extra_config", "lines"), ("uci_defaults_inline", "raw"))
KERNEL_INPUTS = (("kernel_modules_extra", "lines"), ("kernel_modules_remove", "words"),
                 ("kernel_config_extra", "lines"))


def env(name, default=""):
    return os.environ.get(name, "").strip() or default


def inp(name, default=""):
    return env("IN_" + name.upper(), default)


def code(value):
    value = " ".join(str(value).split())
    return f"`` {value} ``" if "`" in value else f"`{value}`"


def table(rows):
    lines = ["| Item | Nilai |", "|---|---|"]
    for key, value in rows:
        escaped = value.replace("|", "\\|")
        lines.append(f"| **{key}** | {escaped} |")
    return lines


def items_of(value, how):
    if how == "raw":
        return [value]
    pattern = r"[;\n]+" if how == "lines" else r"[\s,;]+"
    return [x.strip() for x in re.split(pattern, value) if x.strip()]


def package_lines(value):
    added, removed, module = [], [], []
    for token in items_of(value, "words"):
        if token.startswith("-"):
            removed.append(token[1:])
        elif token.endswith(":m"):
            module.append(token.lstrip("+")[:-2])
        else:
            added.append(token.lstrip("+"))
    out = []
    for label, names in (("Paket ditambah", added), ("Paket dihapus", removed), ("Paket hanya dibuild (:m)", module)):
        if names:
            out.append(f"**{label}:** " + ", ".join(code(n) for n in names))
            out.append("")
    return out


def extras_section(inputs):
    out, empty = [], []
    for name, how in inputs:
        value = inp(name)
        if not value:
            empty.append(name)
            continue
        if how == "packages":
            out += package_lines(value)
            continue
        out.append(f"**{name}**")
        out.append("")
        out += [f"- {code(item)}" for item in items_of(value, how)]
        out.append("")
    if out:
        out = ["#### Tambahan pada run ini", ""] + out
    if empty:
        out.append("Tidak diisi: " + ", ".join(f"`{n}`" for n in empty))
    return out


def profile_rows():
    url = inp("config_profile")
    if not url:
        return [("Config profile", "tidak dipakai (hanya folder `config/` repo ini)")]
    detail = code(url)
    if env("PROFILE_COMMIT"):
        detail += f" · `MODE={env('PROFILE_MODE', 'append')}` · commit `{env('PROFILE_COMMIT')[:12]}`"
    rows = [("Config profile", detail)]
    if env("PROFILE_ITEMS"):
        rows.append(("Isi profil", ", ".join(code(i) for i in env("PROFILE_ITEMS").split())))
    return rows


def signature_name():
    return (env("PLAN_SIGNATURE") or inp("signature", "custom")).lstrip("-") or "custom"


def image_report():
    mode = inp("kernel_mode", "compile")
    signature = signature_name()
    ref = env("PLAN_REF", inp("openwrt_release", "latest-stable"))
    boards = env("PLAN_BOARDS", "?")
    fp = env("PLAN_FP")
    cached = env("PLAN_CACHED") == "true"
    rootfs = "dipakai ulang dari `rootfs_cache`" if cached else "dibangun pada run ini"
    sign_text = (f"kernel `-{signature}` · banner image `{signature}`" if mode == "compile"
                 else f"banner image `{signature}` (kernel `{mode}` memakai nama aslinya)")
    rows = [
        ("OpenWrt", code(ref) + (f" · commit `{env('PLAN_SHA')[:12]}`" if env("PLAN_SHA") else "")),
        ("Rootfs", f"{rootfs} · sidik jari `{fp}`" if fp else rootfs),
        ("Board", f"{code(inp('openwrt_board', 'all'))} → **{boards}** board"),
        ("Kernel", f"mode `{mode}` · seri `{inp('openwrt_kernel', '?')}` · keluarga `kernel_{inp('kernel_usage', 'stable')}`"),
        ("Signature", sign_text),
        ("LAN IP", code(inp("openwrt_ip", "192.168.1.1"))),
        ("Ukuran rootfs", code(inp("openwrt_size") + " MiB") if inp("openwrt_size") else "default OPHUB"),
    ]
    if mode == "compile":
        rows.append(("Publikasi kernel", "Release `kernel_" + inp("kernel_usage", "stable") + "`"
                     if inp("kernel_publish", "true") == "true" else "tidak (hanya artifact)"))
        if inp("module_failure", "stop") != "stop":
            rows.append(("Modul gagal", "dilewati (`module_failure=skip`)"))
    rows += profile_rows()
    title = f"OpenWrt {ref} · -{signature}"
    notice = f"OpenWrt {ref} · {boards} board · signature -{signature}"
    if fp:
        notice += f" · rootfs {fp} ({'dipakai ulang' if cached else 'dibangun'})"
    inputs = ROOTFS_INPUTS + (KERNEL_INPUTS if mode == "compile" else ())
    return title, rows, extras_section(inputs), notice


def kernel_report():
    signature = signature_name()
    version = inp("kernel_version", "6.18.y")
    usage = inp("kernel_usage", "stable")
    rows = [
        ("Seri kernel", code(version)),
        ("Signature", f"`uname -r` berakhiran `-{signature}`"),
        ("Tujuan", f"Release `kernel_{usage}` + artifact" if inp("upload_release", "true") == "true"
         else "artifact saja"),
        ("Sumber · toolchain", f"{code(inp('kernel_source', '?'))} · {code(inp('kernel_toolchain', '?'))}"),
        ("Paket · flavor", f"{code(inp('kernel_package', 'all'))} · {code(inp('config_flavor', 'stable'))}"),
        ("Docker image", code(inp("docker_image", "?"))),
    ]
    if inp("module_failure", "stop") != "stop":
        rows.append(("Modul gagal", "dilewati (`module_failure=skip`)"))
    rows += profile_rows()
    title = f"Kernel {version} · -{signature}"
    notice = f"Kernel {version} · signature -{signature} · kernel_{usage}"
    return title, rows, extras_section(KERNEL_INPUTS), notice


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("image", "kernel"):
        print(__doc__)
        sys.exit(2)
    title, rows, extras, notice = (image_report if sys.argv[1] == "image" else kernel_report)()

    out = ["", f"## {title}", ""]  # leading blank line: other steps may have written a list just before
    if inp("check_only") == "true":
        out += ["> **MODE CEK SAJA** - tidak ada compile, upload, atau Release.", ""]
    out += table(rows) + [""] + extras
    text = "\n".join(out) + "\n"

    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
    else:
        print(text)
    for label, value in (("", notice), ("Config profile", inp("config_profile"))):
        if not value:
            continue
        if label and env("PROFILE_COMMIT"):
            value = f"{value} (MODE={env('PROFILE_MODE')}, commit {env('PROFILE_COMMIT')[:12]})"
        escaped = value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        print(f"::notice title={label or 'Rencana run'}::{escaped}")


if __name__ == "__main__":
    main()
