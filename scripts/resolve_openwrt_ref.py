#!/usr/bin/env python3
"""Resolve an OpenWrt release selector into a git ref plus metadata (stdlib only).

Targets OpenWrt >= 25.12 (apk package manager) only:
  latest-stable | v25.12.x | openwrt-25.12 | custom (uses --custom, must be >= 25.12)

Results are written to $GITHUB_OUTPUT (and printed).
Set OPENWRT_TAGS_FILE to a file with `git ls-remote` style lines for offline tests.
"""
import argparse
import os
import re
import subprocess
import sys

REPO = os.environ.get("OPENWRT_REPO_URL", "https://github.com/openwrt/openwrt")
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
BRANCH_RE = re.compile(r"^openwrt-(\d+)\.(\d+)$")
MIN_SERIES = (25, 12)


def die(msg):
    print(f"::error::{msg}", file=sys.stderr)
    sys.exit(1)


def ls_remote(pattern):
    """Return list of full ref names matching pattern."""
    tags_file = os.environ.get("OPENWRT_TAGS_FILE")
    if tags_file:
        with open(tags_file, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    else:
        try:
            res = subprocess.run(
                ["git", "ls-remote", "--refs", REPO, pattern],
                check=True, capture_output=True, text=True, timeout=120)
        except Exception as exc:  # noqa: BLE001
            die(f"git ls-remote failed for {REPO}: {exc}")
        lines = res.stdout.splitlines()
    refs = []
    for line in lines:
        parts = line.split()
        if len(parts) == 2:
            refs.append(parts[1])
    return refs


def ref_sha(name, kind):
    """Commit SHA of a tag (peeled) or branch head."""
    tags_file = os.environ.get("OPENWRT_TAGS_FILE")
    if tags_file:
        with open(tags_file, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    else:
        pat = f"refs/{'tags' if kind == 'tag' else 'heads'}/{name}*"
        try:
            lines = subprocess.run(["git", "ls-remote", REPO, pat], check=True, capture_output=True,
                                   text=True, timeout=120).stdout.splitlines()
        except Exception as exc:  # noqa: BLE001
            die(f"git ls-remote failed for {REPO}: {exc}")
    direct = peeled = ""
    prefix = "refs/tags/" if kind == "tag" else "refs/heads/"
    for line in lines:
        parts = line.split()
        if len(parts) != 2:
            continue
        if parts[1] == prefix + name:
            direct = parts[0]
        elif parts[1] == prefix + name + "^{}":
            peeled = parts[0]
    return peeled or direct


def stable_tags():
    tags = []
    for ref in ls_remote("refs/tags/v*"):
        name = ref.replace("refs/tags/", "", 1)
        m = TAG_RE.match(name)
        if m:
            ver = tuple(int(x) for x in m.groups())
            if ver[:2] >= MIN_SERIES:
                tags.append(ver)
    return sorted(set(tags))


def ref_kind(name):
    """Return 'tag', 'branch' or None for an exact ref name."""
    tag = ls_remote(f"refs/tags/{name}")
    if f"refs/tags/{name}" in tag:
        return "tag"
    head = ls_remote(f"refs/heads/{name}")
    if f"refs/heads/{name}" in head:
        return "branch"
    return None


def slugify(text):
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-") or "custom"


def resolve(selector, custom):
    sel = (selector or "latest-stable").strip()
    if sel == "old-stable":
        die("old-stable (OpenWrt <= 24.10 dengan opkg) tidak didukung; project ini hanya menargetkan OpenWrt 25.12+ (apk).")
    if sel == "custom":
        sel = (custom or "").strip()
        if not sel:
            die("openwrt_release=custom needs openwrt_custom_ref (mis. v25.12.6 atau openwrt-25.12).")

    if sel == "latest-stable":
        tags = stable_tags()
        if not tags:
            die("No stable v25.12+ tags found on the OpenWrt repository.")
        want = max({(a, b) for a, b, _ in tags})
        best = max(t for t in tags if (t[0], t[1]) == want)
        sel = "v%d.%d.%d" % best

    m_chk = TAG_RE.match(sel)
    b_chk = BRANCH_RE.match(sel)
    if m_chk and (int(m_chk.group(1)), int(m_chk.group(2))) < MIN_SERIES:
        die(f"Versi '{sel}' masih memakai opkg. Project ini hanya menargetkan OpenWrt >= 25.12 (apk).")
    if b_chk and (int(b_chk.group(1)), int(b_chk.group(2))) < MIN_SERIES:
        die(f"Branch '{sel}' masih memakai opkg. Project ini hanya menargetkan OpenWrt >= 25.12 (apk).")

    kind = ref_kind(sel)
    if not kind:
        hint = ""
        if m_chk:
            wanted = tuple(int(x) for x in m_chk.groups()[:2])
            near = [t for t in stable_tags() if t[:2] == wanted]
            if near:
                hint = " Available in that series: " + ", ".join("v%d.%d.%d" % t for t in near[-5:])
        die(f"Ref '{sel}' was not found as a tag or branch in {REPO}.{hint}")

    out = {"ref": sel, "ref_type": kind, "repo_url": REPO, "sha": ref_sha(sel, kind)}
    m = TAG_RE.match(sel)
    b = BRANCH_RE.match(sel)
    if kind == "tag" and m:
        ver = "%s.%s.%s" % m.groups()
        series = "%s.%s" % m.groups()[:2]
        out.update(version=ver, series=series, series_branch="openwrt-" + series,
                   feeds_url=f"https://downloads.openwrt.org/releases/{ver}")
    elif kind == "branch" and b:
        series = "%s.%s" % b.groups()
        out.update(version=series + "-SNAPSHOT", series=series, series_branch=sel,
                   feeds_url="")
    else:
        out.update(version=sel, series="", series_branch=slugify(sel), feeds_url="")
    out["slug"] = slugify(out["version"])
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("selector", nargs="?", default="latest-stable")
    ap.add_argument("--custom", default="")
    args = ap.parse_args()
    res = resolve(args.selector, args.custom)
    lines = [f"{k}={v}" for k, v in res.items()]
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
