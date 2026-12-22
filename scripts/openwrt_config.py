#!/usr/bin/env python3
"""Build a version-agnostic OpenWrt .config from a seed + package list (stdlib only).

Why: the OPHUB `openwrt_main` config is a full snapshot .config. Symbols and package
names drift between snapshot and stable releases, so instead we write a *minimal*
.config (target + rootfs type + selected packages) and let `make defconfig` resolve
every dependency for the chosen OpenWrt 25.12+ (apk) version. Unknown packages are
dropped by defconfig and reported by the `verify` sub-command.

Sub-commands
  compose  build .config (before `make defconfig`)
  verify   check the resolved .config (after `make defconfig`)
  sources  add extra feeds / clone extra package repositories
  audit-kmod  advisory: third-party kmod-* packages that are compiled for the stock OpenWrt kernel

Package token syntax (files and inputs; separators: space, comma, semicolon, newline)
  pkg      select (built into rootfs)       CONFIG_PACKAGE_pkg=y
  pkg:m    build only, not in rootfs        CONFIG_PACKAGE_pkg=m
  -pkg     remove (also removes defaults)   # CONFIG_PACKAGE_pkg is not set
Raw config tokens (extra-config; separators: newline or semicolon)
  CONFIG_FOO=y | CONFIG_FOO="text" | -CONFIG_FOO | # CONFIG_FOO is not set
"""
import argparse
import os
import re
import subprocess
import sys

NOT_SET_RE = re.compile(r"^#\s*(CONFIG_[A-Za-z0-9_+\-.]+) is not set\s*$")
SET_RE = re.compile(r"^(CONFIG_[A-Za-z0-9_+\-.]+)=(.*)$")
PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_+.\-]*$")
NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def die(msg):
    print(f"::error::{msg}", file=sys.stderr)
    sys.exit(1)


def warn(msg):
    print(f"::warning::{msg}")


def strip_comments(text):
    out = []
    for line in text.splitlines():
        out.append(line.split("#", 1)[0])
    return "\n".join(out)


def read_file(path):
    if not path or not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def parse_packages(*chunks):
    """Return ordered dict name -> 'y'|'m'|'n' (later tokens override earlier)."""
    state = {}
    for chunk in chunks:
        for tok in re.split(r"[\s,;]+", strip_comments(chunk or "")):
            if not tok:
                continue
            mode = "y"
            if tok.startswith("-"):
                mode, tok = "n", tok[1:]
            elif tok.startswith("+"):
                tok = tok[1:]
            if tok.endswith(":m"):
                mode, tok = ("m" if mode == "y" else mode), tok[:-2]
            if not PKG_RE.match(tok):
                warn(f"Ignoring invalid package token: {tok!r}")
                continue
            state.pop(tok, None)
            state[tok] = mode
    return state


def parse_raw_config(text):
    """Return list of (symbol, line) from raw config tokens / lines."""
    items = []
    for line in re.split(r"[\n;]+", text or ""):
        line = line.strip()
        if not line:
            continue
        m = NOT_SET_RE.match(line)
        if m:
            items.append((m.group(1), f"# {m.group(1)} is not set"))
            continue
        if line.startswith("#"):
            continue
        if line.startswith("-"):
            sym = line[1:].strip()
            if not sym.startswith("CONFIG_"):
                sym = "CONFIG_" + sym
            items.append((sym, f"# {sym} is not set"))
            continue
        if "=" in line:
            key, val = line.split("=", 1)
            key = key.strip()
            if not key.startswith("CONFIG_"):
                key = "CONFIG_" + key
            if val.strip() == "n":
                items.append((key, f"# {key} is not set"))
            else:
                items.append((key, f"{key}={val.strip()}"))
            continue
        warn(f"Ignoring unrecognised config token: {line!r}")
    return items


def parse_seed(text):
    items = []
    for line in text.splitlines():
        line = line.rstrip()
        if not line.strip():
            continue
        m = NOT_SET_RE.match(line)
        if m:
            items.append((m.group(1), line))
            continue
        if line.lstrip().startswith("#"):
            continue
        m = SET_RE.match(line)
        if m:
            items.append((m.group(1), line))
    return items


def cmd_compose(args):
    cfg = {}

    def put(items):
        for sym, line in items:
            cfg.pop(sym, None)
            cfg[sym] = line

    put(parse_seed(read_file(args.seed)))
    if args.version and re.match(r"^\d+\.\d+\.\d+$", args.version):
        ver_items = [("CONFIG_VERSIONOPT", "CONFIG_VERSIONOPT=y"),
                     ("CONFIG_VERSION_NUMBER", f'CONFIG_VERSION_NUMBER="{args.version}"')]
        if args.feeds_url:
            ver_items.append(("CONFIG_VERSION_REPO", f'CONFIG_VERSION_REPO="{args.feeds_url}"'))
        put(ver_items)

    pkgs = parse_packages(read_file(args.packages), args.extra_packages)
    for name, mode in pkgs.items():
        sym = f"CONFIG_PACKAGE_{name}"
        put([(sym, f"{sym}={mode}" if mode in ("y", "m") else f"# {sym} is not set")])

    put(parse_raw_config(args.extra_config))

    if args.ccache.lower() in ("true", "yes", "1"):
        put([("CONFIG_DEVEL", "CONFIG_DEVEL=y"), ("CONFIG_CCACHE", "CONFIG_CCACHE=y")])
        if args.ccache_dir:
            put([("CONFIG_CCACHE_DIR", f'CONFIG_CCACHE_DIR="{args.ccache_dir}"')])

    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write("# Generated by openwrt_config.py - minimal seed, resolved by `make defconfig`\n")
        fh.write("\n".join(cfg.values()) + "\n")
    if args.requested_out:
        with open(args.requested_out, "w", encoding="utf-8") as fh:
            for name, mode in pkgs.items():
                fh.write(f"{mode} {name}\n")
    n_y = sum(1 for m in pkgs.values() if m == "y")
    n_m = sum(1 for m in pkgs.values() if m == "m")
    n_n = sum(1 for m in pkgs.values() if m == "n")
    print(f"compose: {len(cfg)} symbols | packages: {n_y} selected, {n_m} module-only, {n_n} removed")


def load_resolved(path):
    resolved = {}
    for line in read_file(path).splitlines():
        m = SET_RE.match(line)
        if m:
            resolved[m.group(1)] = m.group(2)
    return resolved


def cmd_verify(args):
    cfg = load_resolved(args.config)
    if not cfg:
        die(f"{args.config} is empty or missing; did `make defconfig` run?")
    must = ["CONFIG_TARGET_armsr_armv8_DEVICE_generic", "CONFIG_TARGET_ROOTFS_TARGZ", "CONFIG_USE_APK"]
    bad = [s for s in must if cfg.get(s) != "y"]
    if bad:
        die("Resolved config lost required symbols: " + ", ".join(bad) +
            ". Pastikan OpenWrt yang dipilih adalah seri >= 25.12 (armsr/armv8 + apk).")

    dropped, kept = [], []
    for line in read_file(args.requested).splitlines():
        if not line.strip():
            continue
        mode, name = line.split(" ", 1)
        val = cfg.get(f"CONFIG_PACKAGE_{name}")
        if mode in ("y", "m") and val not in ("y", "m"):
            dropped.append(name)
        elif mode == "n" and val in ("y", "m"):
            kept.append(name)

    essential = [e for e in re.split(r"[\s,]+", args.essential or "") if e]
    lost = [e for e in essential if cfg.get(f"CONFIG_PACKAGE_{e}") not in ("y", "m")]
    if lost:
        die("Essential package(s) missing from the resolved config: " + ", ".join(lost))

    if dropped:
        warn("Not available / dropped by defconfig (typo, not in this OpenWrt version, "
             "or unmet dependency): " + ", ".join(dropped))
    if kept:
        warn("Requested for removal but still present (another selected package depends on it): "
             + ", ".join(kept))
    if args.strict and (dropped or kept):
        die("strict package mode is enabled and some packages could not be honoured.")
    n_pkg = sum(1 for k, v in cfg.items() if k.startswith("CONFIG_PACKAGE_") and v in ("y", "m"))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("### Hasil resolusi paket OpenWrt (make defconfig)\n")
            fh.write(f"- Total simbol paket aktif (termasuk dependensi): **{n_pkg}**\n")
            fh.write("- Paket yang Anda minta tetapi **gugur** (salah nama / tidak ada di versi ini / dependensi): "
                     + (", ".join(f"`{d}`" for d in dropped) if dropped else "tidak ada") + "\n")
            fh.write("- Paket yang diminta dihapus tetapi **tetap ada** (dibutuhkan paket lain): "
                     + (", ".join(f"`{k}`" for k in kept) if kept else "tidak ada") + "\n")
    print(f"verify: OK | {n_pkg} package symbols enabled | dropped={len(dropped)} kept={len(kept)}")
    ver = cfg.get("CONFIG_VERSION_NUMBER")
    if ver:
        print(f"verify: version string baked into image = {ver}")


def run(cmd, cwd=None):
    print("+ " + " ".join(cmd))
    subprocess.run(cmd, cwd=cwd, check=True)


def cmd_sources(args):
    owrt = args.owrt
    text = (read_file(args.file) + "\n" + (args.spec or ""))
    entries = [e.strip() for e in re.split(r"[\n;]+", strip_comments(text)) if e.strip()]
    # A later line with the same kind + name replaces the earlier one (config_profile and the
    # extra_sources input are appended after config/openwrt/sources.txt).
    latest = {}
    for entry in entries:
        latest[tuple(entry.split()[:2])] = entry
    entries = list(latest.values())
    feeds_file = os.path.join(owrt, "feeds.conf.default")
    feeds_text = read_file(feeds_file)
    n_feed = n_pkg = 0
    for entry in entries:
        parts = entry.split()
        if len(parts) < 3 or parts[0] not in ("feed", "pkg"):
            die(f"Bad source line {entry!r}. Use: feed|pkg <name> <git-url> [branch]")
        kind, name, url = parts[0], parts[1], parts[2]
        branch = parts[3] if len(parts) > 3 else ""
        if not NAME_RE.match(name):
            die(f"Invalid name {name!r} in source line.")
        if not re.match(r"^(https://|git://|ssh://|git@)", url):
            die(f"Unsupported URL {url!r}; use https/git/ssh.")
        if branch and not re.match(r"^[A-Za-z0-9._/\-]+$", branch):
            die(f"Invalid branch {branch!r}.")
        if kind == "feed":
            if re.search(rf"^src-\w+\s+{re.escape(name)}\s", feeds_text, re.M):
                warn(f"Feed '{name}' already exists; skipped.")
                continue
            spec = url + (f";{branch}" if branch else "")
            feeds_text = feeds_text.rstrip("\n") + f"\nsrc-git {name} {spec}\n"
            n_feed += 1
        else:
            dest = os.path.join(owrt, "package", name)
            if os.path.isdir(dest):
                subprocess.run(["rm", "-rf", dest], check=True)
            cmd = ["git", "clone", "--depth=1"]
            if branch:
                cmd += ["-b", branch]
            run(cmd + [url, dest])
            n_pkg += 1
    if n_feed:
        with open(feeds_file, "w", encoding="utf-8") as fh:
            fh.write(feeds_text)
    print(f"sources: {n_feed} feed(s) added, {n_pkg} package repo(s) cloned")


KERNELPKG_RE = re.compile(r"^define\s+KernelPackage/([A-Za-z0-9._+-]+)", re.M)


def cmd_audit_kmod(args):
    """Advisory (never fails): which kmod-* packages from YOUR feeds / package repos are built into the rootfs?

    Every kmod-* compiled in the OpenWrt build targets the stock OpenWrt kernel, and `remake` throws all of
    /lib/modules away and installs the OPHUB kernel modules instead. Such a package is only useful as an
    apk dependency of another package; when it is requested explicitly and nobody depends on it, it just adds
    compile time and a possible build failure (e.g. -Werror in a vendor module) for nothing.
    """
    cfg = load_resolved(args.config)
    if not cfg:
        return
    text = read_file(args.file) + "\n" + (args.spec or "")
    roots = []
    for entry in [e.strip() for e in re.split(r"[\n;]+", strip_comments(text)) if e.strip()]:
        parts = entry.split()
        if len(parts) >= 3 and parts[0] in ("feed", "pkg"):
            roots.append((parts[1], os.path.join(args.owrt, "feeds" if parts[0] == "feed" else "package", parts[1])))
    owned, makefiles = {}, []
    for src, root in roots:
        for base, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d != ".git"]
            for f in files:
                if f == "Makefile" or f.endswith(".mk"):
                    path = os.path.join(base, f)
                    body = read_file(path)
                    makefiles.append((path, body))
                    for m in KERNELPKG_RE.findall(body):
                        owned.setdefault("kmod-" + m, (src, path))
    selected = {k[len("CONFIG_PACKAGE_"):] for k, v in cfg.items()
                if k.startswith("CONFIG_PACKAGE_kmod-") and v in ("y", "m")}
    requested = set()
    for line in read_file(args.requested).splitlines():
        if line.strip() and " " in line:
            mode, name = line.split(" ", 1)
            if mode in ("y", "m"):
                requested.add(name.strip())
    rows = []
    for name in sorted(n for n in owned if n in selected):
        src, own_path = owned[name]
        dep_re = re.compile(r"\+" + re.escape(name) + r"(?![A-Za-z0-9._+-])")
        users = sorted({os.path.relpath(p, args.owrt) for p, body in makefiles if p != own_path and dep_re.search(body)})
        rows.append((name, src, name in requested, users))
    if not rows:
        print("audit-kmod: no third-party kmod-* package is built into the rootfs.")
        return
    useless = [r for r in rows if r[2] and not r[3]]
    for name, src, req, users in rows:
        print(f"audit-kmod: {name} (from '{src}'): requested={'yes' if req else 'no'}, "
              f"needed by: {', '.join(users) if users else 'nobody in your sources'}")
    for name, src, _req, _users in useless:
        warn(f"{name} (dari '{src}') dikompilasi untuk kernel OpenWrt stok yang DIBUANG oleh remake dan tidak "
             f"dibutuhkan paket lain dari sumber Anda. Hapus dari packages.txt bila tidak diperlukan: lebih cepat "
             f"dan menghindari kegagalan compile (-Werror dll.). Modul yang dipakai di image berasal dari "
             f"config/kernel/modules.txt.")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("### kmod pihak ketiga di rootfs OpenWrt\n")
            fh.write("Dikompilasi untuk kernel OpenWrt stok (hasilnya diganti modul kernel OPHUB oleh `remake`).\n\n")
            fh.write("| Paket | Sumber | Diminta eksplisit | Dibutuhkan paket |\n|---|---|---|---|\n")
            for name, src, req, users in rows:
                fh.write(f"| `{name}` | {src} | {'ya' if req else 'tidak'} | "
                         f"{', '.join(f'`{u}`' for u in users) if users else '**tidak ada**'} |\n")
            if useless:
                fh.write("\nKandidat dihapus dari `config/openwrt/packages.txt`: "
                         + ", ".join(f"`{r[0]}`" for r in useless) + "\n")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("compose")
    c.add_argument("--seed", required=True)
    c.add_argument("--packages", default="")
    c.add_argument("--extra-packages", default="")
    c.add_argument("--extra-config", default="")
    c.add_argument("--version", default="")
    c.add_argument("--feeds-url", default="")
    c.add_argument("--ccache", default="false")
    c.add_argument("--ccache-dir", default="")
    c.add_argument("--out", required=True)
    c.add_argument("--requested-out", default="")
    c.set_defaults(fn=cmd_compose)

    v = sub.add_parser("verify")
    v.add_argument("--config", required=True)
    v.add_argument("--requested", default="")
    v.add_argument("--essential", default="luci-app-amlogic")
    v.add_argument("--strict", action="store_true")
    v.set_defaults(fn=cmd_verify)

    a = sub.add_parser("audit-kmod")
    a.add_argument("--owrt", required=True)
    a.add_argument("--config", required=True)
    a.add_argument("--requested", default="")
    a.add_argument("--file", default="")
    a.add_argument("--spec", default="")
    a.set_defaults(fn=cmd_audit_kmod)

    s = sub.add_parser("sources")
    s.add_argument("--owrt", required=True)
    s.add_argument("--file", default="")
    s.add_argument("--spec", default="")
    s.set_defaults(fn=cmd_sources)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
