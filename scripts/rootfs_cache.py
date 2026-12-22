#!/usr/bin/env python3
"""Rootfs reuse: fingerprint of everything that influences the OpenWrt rootfs (stdlib only).

The built rootfs.tar.gz is stored in the Release tagged `rootfs_cache` as `<fp>-rootfs.tar.gz`
(+ `<fp>-config`, `<fp>-packages.manifest`). When a new run computes the same
fingerprint, the 3-5 hour OpenWrt build is skipped and the stored rootfs is used.

What is in the fingerprint (change any of it => rebuild):
  * OpenWrt ref + the exact commit it points to
  * config/openwrt/{seed.config,packages.txt,sources.txt,diy-part1.sh,diy-part2.sh} and files/**,
    after the config_profile was applied (including diy-part1.extra.sh / diy-part2.extra.sh)
  * workflow inputs: extra_packages, extra_sources, extra_config, uci_defaults_inline, openwrt_ip
  * what is baked into the image: repository slug, whether kernel_mode=ophub, OPHUB constants
  * HEAD commit of luci-app-amlogic and of every third-party feed/package source
  * the build logic itself (scripts/openwrt-build.sh, openwrt_config.py) and FORMAT
NOT covered (use rootfs_reuse=rebuild): upstream OpenWrt feeds moving while the ref stays the same.

Sub-commands: fingerprint | lookup | prune
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys

FORMAT = "1"
CACHE_TAG = "rootfs_cache"
FP_RE = re.compile(r"^([0-9a-f]{16})[-.]")


def read(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def sha(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def tree_hash(root):
    """Hash of config/openwrt/files, mirroring the overlay rules (no *.sample / README* / .gitkeep)."""
    items = []
    for dirpath, dirs, files in os.walk(root):
        dirs.sort()
        links = [d for d in dirs if os.path.islink(os.path.join(dirpath, d))]
        for f in sorted(files + links):
            if f.endswith(".sample") or f.startswith("README") or f == ".gitkeep":
                continue
            full = os.path.join(dirpath, f)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if os.path.islink(full):  # hash the target: it may only exist on the device
                items.append(f"{rel}:link:{sha(os.readlink(full))}")
                continue
            mode = os.stat(full).st_mode & 0o111
            items.append(f"{rel}:{mode}:{sha(read(full))}")
    return sha("\n".join(items))


def ls_remote_sha(url, ref, offline):
    if offline:
        return "offline"
    cmd = ["git", "ls-remote", url] + ([f"refs/heads/{ref}", f"refs/tags/{ref}"] if ref else ["HEAD"])
    try:
        out = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=90).stdout
    except Exception:  # noqa: BLE001
        return "unresolved"
    line = out.splitlines()[0] if out.strip() else ""
    return line.split()[0] if line else "unresolved"


def parse_sources(*texts):
    entries = []
    for text in texts:
        for line in re.split(r"[\n;]+", text or ""):
            line = re.sub(r"(^|\s)#.*$", "", line).strip()
            parts = line.split()
            if len(parts) >= 3 and parts[0] in ("feed", "pkg"):
                entries.append((parts[0], parts[1], parts[2], parts[3] if len(parts) > 3 else ""))
    return entries


def load_env_file(path):
    env = {}
    for line in read(path).decode("utf-8", "replace").splitlines():
        m = re.match(r"^([A-Z0-9_]+)='(.*)'\s*$", line.strip())
        if m:
            env[m.group(1)] = m.group(2)
    return env


def cmd_fingerprint(args):
    ws = args.workspace
    cfg = os.path.join(ws, "config", "openwrt")
    up = load_env_file(os.path.join(ws, "scripts", "ophub-upstream.env"))
    env = os.environ
    parts = {
        "format": FORMAT,
        "ref": f"{env.get('OWRT_REF', '')}@{env.get('OWRT_SHA', '')}",
        "seed": sha(read(os.path.join(cfg, "seed.config"))),
        "packages": sha(read(os.path.join(cfg, "packages.txt"))),
        "sources_file": sha(read(os.path.join(cfg, "sources.txt"))),
        "diy1": sha(read(os.path.join(cfg, "diy-part1.sh"))),
        "diy2": sha(read(os.path.join(cfg, "diy-part2.sh"))),
        "files": tree_hash(os.path.join(cfg, "files")),
        "in_packages": sha(env.get("EXTRA_PACKAGES", "")),
        "in_sources": sha(env.get("EXTRA_SOURCES", "")),
        "in_config": sha(env.get("EXTRA_CONFIG", "")),
        "in_uci": sha(env.get("UCI_INLINE", "")),
        "ip": env.get("OWRT_IP", ""),
        "baked": f"{env.get('REPO_SLUG', '')}|ophub={env.get('KERNEL_MODE', '') == 'ophub'}",
        "ophub_env": sha("\n".join(f"{k}={v}" for k, v in sorted(up.items()))),
        "logic": sha(read(os.path.join(ws, "scripts", "openwrt-build.sh")) +
                     read(os.path.join(ws, "scripts", "openwrt_config.py"))),
    }
    for n in (1, 2):  # only present with a config_profile
        extra = os.path.join(cfg, f"diy-part{n}.extra.sh")
        if os.path.isfile(extra):
            parts[f"diy{n}_extra"] = sha(read(extra))
    luci_url, luci_branch = up.get("LUCI_AMLOGIC_URL", ""), up.get("LUCI_AMLOGIC_BRANCH", "main")
    parts["luci_app_amlogic"] = ls_remote_sha(luci_url, luci_branch, args.offline) if luci_url else "none"
    srcs = parse_sources(read(os.path.join(cfg, "sources.txt")).decode("utf-8", "replace"),
                         env.get("EXTRA_SOURCES", ""))
    for kind, name, url, branch in srcs:
        parts[f"src:{kind}:{name}"] = f"{url}@{branch}={ls_remote_sha(url, branch, args.offline)}"
    fp = sha(json.dumps(parts, sort_keys=True))[:16]
    print(f"rootfs fingerprint: {fp}")
    for k in sorted(parts):
        print(f"  {k:22s} {str(parts[k])[:72]}")
    if args.parts_out:
        with open(args.parts_out, "w", encoding="utf-8") as fh:
            json.dump({"fingerprint": fp, "parts": parts}, fh, indent=2, sort_keys=True)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"fp={fp}\n")


def gh_assets():
    """Assets of the cache release: list of dicts (id, name, created_at); [] when no release."""
    repo = os.environ.get("GH_REPO", "")
    cmd = ["gh", "api", f"repos/{repo}/releases/tags/{CACHE_TAG}"] if repo else ["gh", "api", "--help"]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return []
    try:
        return json.loads(res.stdout).get("assets", [])
    except ValueError:
        return []


def cmd_lookup(args):
    names = {a["name"] for a in gh_assets()}
    hit = f"{args.fp}-rootfs.tar.gz" in names
    print(f"rootfs cache: {'HIT' if hit else 'miss'} for {args.fp}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"cached={'true' if hit else 'false'}\n")


def cmd_prune(args):
    assets = gh_assets()
    groups = {}
    for a in assets:
        m = FP_RE.match(a["name"])
        if m:
            g = groups.setdefault(m.group(1), {"newest": "", "assets": []})
            g["assets"].append(a)
            g["newest"] = max(g["newest"], a.get("created_at", ""))
    ordered = sorted(groups.items(), key=lambda kv: kv[1]["newest"], reverse=True)
    drop = ordered[args.keep:]
    repo = os.environ.get("GH_REPO", "")
    for fp, g in drop:
        for a in g["assets"]:
            print(f"prune: deleting {a['name']}")
            if not args.dry_run:
                subprocess.run(["gh", "api", "-X", "DELETE", f"repos/{repo}/releases/assets/{a['id']}"],
                               capture_output=True, text=True)
    print(f"prune: kept {min(len(ordered), args.keep)} rootfs build(s), removed {len(drop)}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fingerprint")
    f.add_argument("--workspace", default=os.environ.get("GITHUB_WORKSPACE", "."))
    f.add_argument("--offline", action="store_true", help="do not query remotes (tests)")
    f.add_argument("--parts-out", default="")
    f.set_defaults(fn=cmd_fingerprint)
    l = sub.add_parser("lookup")
    l.add_argument("--fp", required=True)
    l.set_defaults(fn=cmd_lookup)
    p = sub.add_parser("prune")
    p.add_argument("--keep", type=int, default=5)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_prune)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
