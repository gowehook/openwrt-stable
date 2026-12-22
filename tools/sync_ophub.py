#!/usr/bin/env python3
"""sync_ophub.py - create / refresh the "OpenWrt stable on OPHUB" builder repository.

Pure Python 3.8+ standard library (no pip, no extra modules). Idempotent: running it again
with the same OPHUB snapshot rewrites nothing; with a newer OPHUB commit it updates only
what changed (workflow option lists, runner labels, action refs, constants, board docs...).

WHAT IT DOES
  1. Reads the OPHUB repositories (amlogic-s9xxx-openwrt, amlogic-s9xxx-armbian and,
     optionally, luci-app-amlogic and upload-to-releases) from local folders, .zip files
     or - when missing - downloads the latest `main` from GitHub.
  2. Parses what this builder must stay compatible with: workflow inputs/options, runner
     labels, action refs, init/disk scripts, kernel config repo, container name, board
     database, luci-app-amlogic source ... and validates that the OPHUB action inputs this
     repository relies on still exist (aborts with a clear message otherwise).
  3. Renders the repository from embedded templates and writes it to --out.
        generated files (always refreshed) : .github/**, scripts/**, docs/**, tools/**
        user-owned files (created only once): config/**, README.md, .gitignore, VERSION, CHANGELOG.md
                                              (--refresh-readme rewrites README.md only)
        obsolete files of older versions are removed (user-owned ones only if unmodified)
  4. Records the upstream fingerprint in .ophub-sync.json so the next run can tell you
     exactly which OPHUB parts changed.

EXAMPLES
  python3 tools/sync_ophub.py --out .                        # refresh repo from latest OPHUB
  python3 tools/sync_ophub.py --out . --openwrt ../amlogic-s9xxx-openwrt-main.zip \
                              --armbian ../amlogic-s9xxx-armbian-main.zip
  python3 tools/sync_ophub.py --out . --check                # CI: exit 1 when out of date
  python3 tools/sync_ophub.py --out . --dry-run              # show what would change
  python3 tools/sync_ophub.py --out . --zip ../openwrt-stable-v2.0.0.zip
"""
import argparse
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

GENERATOR_VERSION = 2
BUILDER_VERSION = "2.0.0"
LOCK_NAME = ".ophub-sync.json"

REPOS = {
    "openwrt": {"names": ["amlogic-s9xxx-openwrt-main", "amlogic-s9xxx-openwrt"],
                "slug": "ophub/amlogic-s9xxx-openwrt", "required": True, "marker": "remake"},
    "armbian": {"names": ["amlogic-s9xxx-armbian-main", "amlogic-s9xxx-armbian"],
                "slug": "ophub/amlogic-s9xxx-armbian", "required": True, "marker": "recompile"},
    "luci": {"names": ["luci-app-amlogic-main", "luci-app-amlogic"],
             "slug": "ophub/luci-app-amlogic", "required": False, "marker": "luci-app-amlogic"},
    "upload": {"names": ["upload-to-releases-main", "upload-to-releases"],
               "slug": "ophub/upload-to-releases", "required": False, "marker": "action.yml"},
}

# Values used when something cannot be parsed from the OPHUB snapshot (and warnings are printed).
DEFAULTS = {
    "runs_on_openwrt": "ubuntu-24.04",
    "runs_on_kernel": "ubuntu-26.04-arm",
    "action_checkout": "actions/checkout@v6",
    "action_cache": "actions/cache@v5",
    "action_upload_artifact": "actions/upload-artifact@v7",
    "action_download_artifact": "actions/download-artifact@v8",
    "action_openwrt": "ophub/amlogic-s9xxx-openwrt@main",
    "action_armbian": "ophub/amlogic-s9xxx-armbian@main",
    "action_upload": "ophub/upload-to-releases@main",
    "openwrt_kernel_options": ["5.10.y", "5.15.y", "6.1.y", "6.6.y", "6.12.y", "6.18.y",
                               "5.10.y_5.15.y", "6.1.y_6.6.y", "6.12.y_6.18.y", "6.1.y_6.12.y",
                               "6.1.y_6.18.y"],
    "openwrt_kernel_default": "6.12.y_6.18.y",
    "kernel_usage_options": ["stable", "flippy", "beta"],
    "kernel_usage_default": "stable",
    "kernel_source_options": ["unifreq", "ophub"],
    "kernel_source_default": "ophub",
    "kernel_version_options": ["all", "5.10.y", "5.15.y", "6.1.y", "6.6.y", "6.12.y", "6.18.y"],
    "kernel_version_default": "6.18.y",
    "kernel_package_options": ["all", "dtbs"],
    "kernel_package_default": "all",
    "kernel_toolchain_options": ["clang", "gcc", "gcc-15.3.rel2", "gcc-15.3", "gcc-15.2",
                                 "gcc-14.3", "gcc-14.2"],
    "kernel_toolchain_default": "gcc",
    "docker_image_options": ["trixie", "bookworm", "resolute", "noble"],
    "docker_image_default": "resolute",
    "docker_image_expr": "ophub/armbian-${{ inputs.docker_image }}:arm64",
    "container": "armbian-ophub",
    "container_path": "/opt/kernel/compile-kernel",
    "kcfg_repo": "https://github.com/ophub/kernel",
    "kcfg_branch": "main",
    "kcfg_path": "kernel-config/release",
    "kcfg_default_flavor": "stable",
    "luci_url": "https://github.com/ophub/luci-app-amlogic.git",
    "luci_branch": "main",
    "shadow_hash": "$1$V4UetPzk$CYXluq4wUazHjmCDBCqXF.",
    "default_tags": "stable",
    "specific_5xy": "5.10.y 5.15.y",
    "specific_6xy": "6.1.y 6.6.y 6.12.y 6.18.y",
}
OPENWRT_RELEASE_DEFAULTS = ["v25.12.6"]
OPENWRT_RELEASE_KEYWORDS = ["latest-stable"]
OPENWRT_BRANCH_DEFAULTS = ["openwrt-25.12"]

# Inputs of the OPHUB actions this repository passes through (validated against upstream).
REQUIRED_ACTION_INPUTS = {
    "openwrt": ["openwrt_path", "openwrt_ip", "openwrt_size", "openwrt_board", "openwrt_kernel",
                "auto_kernel", "kernel_repo", "kernel_usage", "builder_name", "openwrt_files"],
    "armbian": ["build_target", "kernel_source", "kernel_version", "kernel_auto", "delete_source",
                "kernel_package", "kernel_sign", "kernel_toolchain", "ccache_clear",
                "compress_format", "config_flavor", "kernel_config", "kernel_patch", "auto_patch",
                "docker_hostpath", "docker_image"],
    "upload": ["tag", "artifacts", "allow_updates", "remove_artifacts", "replaces_artifacts",
               "make_latest", "gh_token"],
}
REQUIRED_GETOPTS = {"remake": "brukapsn", "kernel": "kanmprtcdzfhi"}  # letters that must exist

USER_OWNED_PREFIXES = ("config/", "README.md", ".gitignore", "VERSION", "CHANGELOG.md")

# Files that older versions of this repository shipped and that no longer exist.
OBSOLETE_GENERATED = ["scripts/recipes.py"]  # generated => always removed
# User-owned files are removed ONLY while their content is still exactly what v3 shipped.
OBSOLETE_USER_HASHED = {
    "config/recipes/README.md": "1b7789898fb259b7562ce485b42f5eeb5db88dd7797b92d3abc457c81d1ef8d5",
    "config/recipes/oaf.conf": "567440adc3aa4e96b11c8db07a5fc4a18ebe7e159a12b1be8f0948d58bc45756",
    "config/recipes/rtl8189fs.conf": "b885f721c5811c7ba32729f066726fda26338669f4ebb2c4e141778c6d298637",
}
EXECUTABLE_SUFFIXES = (".sh", ".py")

EMBEDDED_SCRIPTS = {}  # filled by the build tool: fallbacks for init/disk steps
TEMPLATES = {}  # filled by the build tool: path -> content


class SyncError(Exception):
    pass


def info(msg):
    print(f"[ INFO ] {msg}")


def warn(msg):
    print(f"[ WARN ] {msg}", file=sys.stderr)


def err(msg):
    print(f"[ ERROR ] {msg}", file=sys.stderr)


# --------------------------------------------------------------------------- sources
class DirSource:
    def __init__(self, root, label):
        self.root, self.label = root, label

    def read(self, rel):
        path = os.path.join(self.root, rel)
        if not os.path.isfile(path):
            return None
        with open(path, "rb") as fh:
            return fh.read().decode("utf-8", errors="replace")


class ZipSource:
    def __init__(self, data, label):
        self.zf = zipfile.ZipFile(data)
        names = [n for n in self.zf.namelist() if n and not n.startswith("__MACOSX")]
        tops = {n.split("/", 1)[0] for n in names}
        self.prefix = (tops.pop() + "/") if len(tops) == 1 else ""
        self.names = set(names)
        self.label = label

    def read(self, rel):
        name = self.prefix + rel
        if name not in self.names:
            return None
        return self.zf.read(name).decode("utf-8", errors="replace")


def _normalise_dir(path):
    if os.path.isfile(os.path.join(path, "action.yml")) or os.path.isfile(os.path.join(path, "remake")) \
            or os.path.isfile(os.path.join(path, "recompile")):
        return path
    subs = [d for d in os.listdir(path) if os.path.isdir(os.path.join(path, d)) and not d.startswith(".")]
    if len(subs) == 1:
        return os.path.join(path, subs[0])
    return path


def open_source(spec, label):
    if os.path.isdir(spec):
        return DirSource(_normalise_dir(spec), label)
    if os.path.isfile(spec) and zipfile.is_zipfile(spec):
        return ZipSource(spec, label)
    raise SyncError(f"{label}: '{spec}' is neither a directory nor a zip file")


def download_source(key, branch="main", timeout=90):
    slug = REPOS[key]["slug"]
    url = f"https://codeload.github.com/{slug}/zip/refs/heads/{branch}"
    info(f"Downloading {slug}@{branch} ...")
    req = urllib.request.Request(url, headers={"User-Agent": "sync_ophub.py"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec - fixed GitHub host
        data = resp.read()
    return ZipSource(io.BytesIO(data), f"{slug}@{branch} (downloaded)")


def locate_sources(args):
    search = [os.getcwd(), os.path.dirname(os.path.abspath(__file__)),
              os.path.dirname(os.path.dirname(os.path.abspath(__file__)))] + list(args.search_dir or [])
    found = {}
    for key, meta in REPOS.items():
        spec = getattr(args, key)
        if spec and spec.lower() == "github":
            found[key] = download_source(key, args.branch)
            continue
        if spec:
            found[key] = open_source(spec, key)
            continue
        src = None
        for base in search:
            for name in meta["names"]:
                for cand in (os.path.join(base, name), os.path.join(base, name + ".zip")):
                    if (os.path.isdir(cand) or os.path.isfile(cand)):
                        try:
                            s = open_source(cand, key)
                        except SyncError:
                            continue
                        if s.read(meta["marker"]) is not None or s.read("action.yml") is not None:
                            src = s
                            break
                if src:
                    break
            if src:
                break
        if src is None and not args.offline:
            try:
                src = download_source(key, args.branch)
            except (urllib.error.URLError, OSError, zipfile.BadZipFile) as exc:
                if meta["required"]:
                    raise SyncError(f"Cannot find or download {meta['slug']}: {exc}. "
                                    f"Pass --{key} <dir|zip>.")
                warn(f"{meta['slug']} not available ({exc}); related validation is skipped.")
        elif src is None and meta["required"]:
            raise SyncError(f"{meta['slug']} not found locally and --offline was given. Pass --{key}.")
        if src is not None:
            info(f"{key:8s}: {getattr(src, 'label', key)}")
            found[key] = src
    return found


# --------------------------------------------------------------------------- parsing helpers
def indent_of(line):
    return len(line) - len(line.lstrip(" "))


def clean_scalar(val):
    val = val.strip()
    val = re.sub(r"\s+#.*$", "", val)
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        val = val[1:-1]
    return val


def parse_dispatch_inputs(text):
    """Return {name: {default,type,options,description}} of the workflow_dispatch inputs."""
    lines = text.splitlines()
    start = None
    for i, ln in enumerate(lines):
        if re.match(r"^\s*workflow_dispatch:\s*$", ln):
            start = i
            break
    if start is None:
        return {}
    base = indent_of(lines[start])
    i = start + 1
    while i < len(lines) and not re.match(r"^\s*inputs:\s*$", lines[i]):
        if lines[i].strip() and indent_of(lines[i]) <= base:
            return {}
        i += 1
    if i >= len(lines):
        return {}
    in_indent = indent_of(lines[i])
    i += 1
    result, cur, cur_indent, in_options = {}, None, None, False
    while i < len(lines):
        ln = lines[i]
        i += 1
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        ind = indent_of(ln)
        if ind <= in_indent:
            break
        if cur_indent is None:
            cur_indent = ind
        if ind == cur_indent:
            m = re.match(r"^\s*([A-Za-z0-9_]+):\s*$", ln)
            if m:
                cur = m.group(1)
                result[cur] = {"default": None, "type": None, "options": [], "description": ""}
                in_options = False
            continue
        if cur is None:
            continue
        stripped = ln.strip()
        if stripped.startswith("- ") and in_options:
            result[cur]["options"].append(clean_scalar(stripped[2:]))
            continue
        m = re.match(r"^([A-Za-z_]+):\s*(.*)$", stripped)
        if m:
            key, val = m.group(1), m.group(2)
            in_options = key == "options"
            if key in ("default", "type", "description"):
                result[cur][key] = clean_scalar(val)
    return result


def extract_step_run(text, name_prefix):
    """Return the `run: |` script (dedented) of the step whose name starts with name_prefix."""
    lines = text.splitlines()
    for idx, ln in enumerate(lines):
        m = re.match(r"^(\s*)- name:\s*(.*)$", ln)
        if not m or not clean_scalar(m.group(2)).startswith(name_prefix):
            continue
        step_indent = len(m.group(1))
        j = idx + 1
        while j < len(lines):
            cur = lines[j]
            if cur.strip() and indent_of(cur) <= step_indent:
                break
            rm = re.match(r"^(\s*)run:\s*\|[-+]?\s*$", cur)
            if rm:
                run_indent = len(rm.group(1))
                body = []
                k = j + 1
                while k < len(lines):
                    b = lines[k]
                    if b.strip() and indent_of(b) <= run_indent:
                        break
                    body.append(b)
                    k += 1
                nonblank = [indent_of(b) for b in body if b.strip()]
                if not nonblank:
                    return None
                cut = min(nonblank)
                out = [b[cut:] if b.strip() else "" for b in body]
                while out and not out[-1].strip():
                    out.pop()
                return "\n".join(out)
            j += 1
    return None


def first_match(pattern, text, default=None, flags=re.M):
    m = re.search(pattern, text or "", flags)
    return m.group(1) if m else default


def sha256_text(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def action_inputs(text):
    m = re.search(r"^inputs:\n(.*?)^(?:outputs|runs):", text or "", re.S | re.M)
    return re.findall(r"^  ([A-Za-z0-9_]+):\s*$", m.group(1), re.M) if m else []


# --------------------------------------------------------------------------- upstream model
def collect_upstream(srcs):
    """Parse every OPHUB fact this repository depends on. Returns (values, fingerprints, problems)."""
    v = {}
    fp = {}
    problems = []
    notes = []

    def need(cond, msg):
        if not cond:
            problems.append(msg)

    ow, ar = srcs["openwrt"], srcs["armbian"]
    wf_img = ow.read(".github/workflows/build-openwrt-system-image.yml")
    wf_ker = ow.read(".github/workflows/compile-kernel.yml")
    act_ow = ow.read("action.yml")
    remake = ow.read("remake")
    diy2 = ow.read("config/openwrt_main/diy-part2.sh")
    db = ow.read("make-openwrt/openwrt-files/common-files/etc/model_database.conf")
    act_ar = ar.read("action.yml")
    recompile = ar.read("recompile")
    kscript = ar.read("compile-kernel/tools/script/armbian_compile_kernel.sh")
    act_up = srcs["upload"].read("action.yml") if "upload" in srcs else None
    act_lu = srcs["luci"].read("Makefile") if "luci" in srcs else None

    for key, txt in (("openwrt/build-openwrt-system-image.yml", wf_img),
                     ("openwrt/compile-kernel.yml", wf_ker), ("openwrt/action.yml", act_ow),
                     ("openwrt/remake", remake), ("openwrt/diy-part2.sh", diy2),
                     ("openwrt/model_database.conf", db), ("armbian/action.yml", act_ar),
                     ("armbian/recompile", recompile),
                     ("armbian/armbian_compile_kernel.sh", kscript),
                     ("upload/action.yml", act_up)):
        if txt is not None:
            fp[key] = sha256_text(txt)

    need(wf_img, "amlogic-s9xxx-openwrt: .github/workflows/build-openwrt-system-image.yml not found")
    need(wf_ker, "amlogic-s9xxx-openwrt: .github/workflows/compile-kernel.yml not found")
    need(act_ow, "amlogic-s9xxx-openwrt: action.yml not found")
    need(remake, "amlogic-s9xxx-openwrt: remake not found")
    need(act_ar, "amlogic-s9xxx-armbian: action.yml not found")
    need(db, "amlogic-s9xxx-openwrt: model_database.conf not found")
    if problems:
        return v, fp, problems

    img_in = parse_dispatch_inputs(wf_img)
    ker_in = parse_dispatch_inputs(wf_ker)

    def pick(inputs, name, opt_key, def_key, opt=True):
        spec = inputs.get(name)
        if spec and spec["options"]:
            v[opt_key] = list(spec["options"])
        else:
            if opt:
                notes.append(f"input '{name}' not found upstream; using built-in options")
            v[opt_key] = list(DEFAULTS[opt_key])
        dflt = spec["default"] if spec and spec["default"] else None
        v[def_key] = dflt if dflt in v[opt_key] else (DEFAULTS[def_key] if DEFAULTS[def_key] in v[opt_key] else v[opt_key][0])

    pick(img_in, "openwrt_kernel", "openwrt_kernel_options", "openwrt_kernel_default")
    pick(img_in, "kernel_usage", "kernel_usage_options", "kernel_usage_default")
    pick(ker_in, "kernel_source", "kernel_source_options", "kernel_source_default")
    pick(ker_in, "kernel_version", "kernel_version_options", "kernel_version_default")
    pick(ker_in, "kernel_package", "kernel_package_options", "kernel_package_default")
    pick(ker_in, "kernel_toolchain", "kernel_toolchain_options", "kernel_toolchain_default")
    pick(ker_in, "docker_image", "docker_image_options", "docker_image_default")
    if "all" not in v["kernel_version_options"]:
        v["kernel_version_options"].insert(0, "all")

    v["runs_on_openwrt"] = first_match(r"^\s+runs-on:\s*(\S+)", wf_img, DEFAULTS["runs_on_openwrt"])
    v["runs_on_kernel"] = first_match(r"^\s+runs-on:\s*(\S+)", wf_ker, DEFAULTS["runs_on_kernel"])
    v["action_checkout"] = first_match(r"uses:\s*(actions/checkout@\S+)", wf_img, DEFAULTS["action_checkout"])
    v["action_cache"] = first_match(r"uses:\s*(actions/cache@\S+)", wf_img, DEFAULTS["action_cache"])
    v["action_upload_artifact"] = first_match(r"uses:\s*(actions/upload-artifact@\S+)", wf_img + wf_ker,
                                              DEFAULTS["action_upload_artifact"])
    v["action_download_artifact"] = first_match(r"uses:\s*(actions/download-artifact@\S+)", wf_img + wf_ker,
                                                DEFAULTS["action_download_artifact"])
    v["action_openwrt"] = first_match(r"uses:\s*(ophub/amlogic-s9xxx-openwrt@\S+)", wf_img, DEFAULTS["action_openwrt"])
    v["action_armbian"] = first_match(r"uses:\s*(ophub/amlogic-s9xxx-armbian@\S+)", wf_ker, DEFAULTS["action_armbian"])
    v["action_upload"] = first_match(r"uses:\s*(ophub/upload-to-releases@\S+)", wf_img, DEFAULTS["action_upload"])
    v["openwrt_repo"] = v["action_openwrt"].split("@")[0]
    v["openwrt_action_path"] = v["action_openwrt"].replace("@", "/")
    v["docker_image_expr"] = first_match(r"^\s*docker_image:\s*(ophub/armbian-\S*inputs\.docker_image\S*)", wf_ker,
                                         DEFAULTS["docker_image_expr"])

    # scripts mirrored verbatim from upstream (fallback: embedded snapshot)
    scripts = {}
    for key, text, prefix, fb in (
            ("init_openwrt", wf_img, "Initialize the build environment", "init_openwrt"),
            ("init_kernel", wf_ker, "Initialize the build environment", "init_kernel"),
            ("disk", wf_img, "Create virtual disk", "disk")):
        body = extract_step_run(text, prefix)
        if not body:
            notes.append(f"step '{prefix}' not parsed from upstream; using embedded copy")
            body = EMBEDDED_SCRIPTS.get(fb)
        scripts[key] = body
    v["scripts"] = scripts
    need(all(scripts.values()), "could not obtain the init/disk scripts (upstream changed and no embedded copy)")

    # armbian side
    v["container"] = first_match(r'^docker_container="([^"]+)"', recompile, DEFAULTS["container"]) if recompile else DEFAULTS["container"]
    v["container_path"] = (first_match(r"-v\s+\$\{compile_path\}:(/[^\s\\]+)", recompile, DEFAULTS["container_path"])
                           if recompile else DEFAULTS["container_path"])
    if kscript:
        v["kcfg_repo"] = first_match(r'^kernel_config_repo="([^"]+)"', kscript, DEFAULTS["kcfg_repo"])
        v["kcfg_branch"] = first_match(r'^kernel_config_repo_branch="([^"]+)"', kscript, DEFAULTS["kcfg_branch"])
        v["kcfg_path"] = first_match(r'^kernel_config_path="([^"]+)"', kscript, DEFAULTS["kcfg_path"])
        v["kcfg_default_flavor"] = first_match(r'^config_flavor="([^"]+)"', kscript, DEFAULTS["kcfg_default_flavor"])
        fp["armbian/kernel-opts"] = sha256_text(first_match(r'local options="([^"]+)"', kscript, ""))
        opts = first_match(r'local options="([^"]+)"', kscript, "")
        missing = [c for c in REQUIRED_GETOPTS["kernel"] if c + ":" not in opts]
        need(not opts or not missing, f"armbian_compile_kernel.sh no longer supports options: {missing}")
    else:
        for k in ("kcfg_repo", "kcfg_branch", "kcfg_path", "kcfg_default_flavor"):
            v[k] = DEFAULTS[k]
        notes.append("armbian_compile_kernel.sh not found; using built-in kernel config constants")

    # remake side
    opts = first_match(r'local options="([^"]+)"', remake, "")
    missing = [c for c in REQUIRED_GETOPTS["remake"] if c + ":" not in opts]
    need(not opts or not missing, f"remake no longer supports options: {missing}")
    v["default_tags"] = first_match(r'^default_tags="([^"]+)"', remake, DEFAULTS["default_tags"])
    v["specific_5xy"] = " ".join(re.findall(r'"([^"]+)"', first_match(r"^specific_5xy=\((.*)\)", remake, "") or "")) or DEFAULTS["specific_5xy"]
    v["specific_6xy"] = " ".join(re.findall(r'"([^"]+)"', first_match(r"^specific_6xy=\((.*)\)", remake, "") or "")) or DEFAULTS["specific_6xy"]

    # DIY2 (luci-app-amlogic source + default password)
    luci_url, luci_branch = DEFAULTS["luci_url"], DEFAULTS["luci_branch"]
    if diy2:
        m = re.search(r"git clone\s+(?:-b\s+(\S+)\s+)?(\S*luci-app-amlogic\S*)\s+package/luci-app-amlogic", diy2)
        if m:
            luci_branch = m.group(1) or luci_branch
            luci_url = m.group(2)
        else:
            notes.append("luci-app-amlogic clone line not found in diy-part2.sh; using defaults")
        v["shadow_hash"] = first_match(r"root:(\$1\$[A-Za-z0-9./$]+?)::0:99999", diy2, DEFAULTS["shadow_hash"])
    else:
        v["shadow_hash"] = DEFAULTS["shadow_hash"]
    v["luci_url"], v["luci_branch"] = luci_url, luci_branch

    # board database sanity + doc
    rows = []
    for raw in db.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        cols = re.sub(r" +", "", re.sub(r"NA|NULL", "", raw)).split(":")
        if len(cols) >= 15:
            rows.append(cols)
    need(len(rows) > 10 and all(r[14] in ("yes", "no") for r in rows),
         "model_database.conf layout changed (expected >=15 ':' columns, BUILD yes/no in column 15)")
    v["boards"] = [{"board": r[13], "platform": r[9], "soc": r[2], "tags": r[8], "build": r[14],
                    "model": r[1]} for r in rows]
    v["board_count"] = len({b["board"] for b in v["boards"]})

    # action input validation
    for key, text in (("openwrt", act_ow), ("armbian", act_ar), ("upload", act_up)):
        if text is None:
            notes.append(f"{key} action.yml not available: input validation skipped")
            continue
        have = set(action_inputs(text))
        lacking = [i for i in REQUIRED_ACTION_INPUTS[key] if i not in have]
        need(not lacking, f"OPHUB {key} action no longer has input(s): {', '.join(lacking)}")
    if act_lu:
        need("luci.mk" in act_lu or "LUCI_" in act_lu, "luci-app-amlogic Makefile looks unexpected")

    v["notes"] = notes
    return v, fp, problems


# --------------------------------------------------------------------------- rendering
def yaml_q(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def cache_subaction(action, kind):
    """actions/cache@v5 -> actions/cache/restore@v5 (or /save): restore and save as separate steps so
    the cache can be saved even when the job fails (`if: always()`)."""
    repo, sep, ref = action.partition("@")
    return f"{repo}/{kind}{sep}{ref}"


def build_token_map(v, openwrt_releases):
    rel = list(OPENWRT_RELEASE_KEYWORDS) + list(openwrt_releases) + list(OPENWRT_BRANCH_DEFAULTS) + ["custom"]
    seen, rel_u = set(), []
    for r in rel:
        if r not in seen:
            seen.add(r)
            rel_u.append(r)
    kv = [x for x in v["kernel_version_options"] if x != "all"]
    matrix_all = json.dumps({"include": [{"kernel_version": x} for x in kv]}, separators=(",", ":"))
    scalars = {
        "RUNS_ON_OPENWRT": v["runs_on_openwrt"], "RUNS_ON_KERNEL": v["runs_on_kernel"],
        "ACTION_CHECKOUT": v["action_checkout"], "ACTION_CACHE": v["action_cache"],
        "ACTION_CACHE_RESTORE": cache_subaction(v["action_cache"], "restore"),
        "ACTION_CACHE_SAVE": cache_subaction(v["action_cache"], "save"),
        "ACTION_UPLOAD_ARTIFACT": v["action_upload_artifact"],
        "ACTION_DOWNLOAD_ARTIFACT": v["action_download_artifact"],
        "OPHUB_OPENWRT_ACTION": v["action_openwrt"], "OPHUB_ARMBIAN_ACTION": v["action_armbian"],
        "OPHUB_UPLOAD_ACTION": v["action_upload"], "OPHUB_OPENWRT_REPO": v["openwrt_repo"],
        "OPHUB_OPENWRT_ACTION_PATH": v["openwrt_action_path"],
        "OPHUB_ARMBIAN_REPO": v["action_armbian"].split("@")[0],
        "OPHUB_UPLOAD_REPO": v["action_upload"].split("@")[0],
        "KERNEL_VERSIONS_ALL": " ".join(kv),
        "DEFAULT_OPENWRT_KERNEL": v["openwrt_kernel_default"],
        "DEFAULT_KERNEL_USAGE": v["kernel_usage_default"],
        "DEFAULT_KERNEL_SOURCE": v["kernel_source_default"],
        "DEFAULT_KERNEL_VERSION": v["kernel_version_default"],
        "DEFAULT_KERNEL_PACKAGE": v["kernel_package_default"],
        "DEFAULT_KERNEL_TOOLCHAIN": v["kernel_toolchain_default"],
        "DEFAULT_DOCKER_IMAGE": v["docker_image_default"],
        "DEFAULT_CONFIG_FLAVOR": v["kcfg_default_flavor"],
        "DOCKER_IMAGE_EXPR": v["docker_image_expr"],
        "KERNEL_MATRIX_ALL": matrix_all,
    }
    lists = {
        "OPTIONS_OPENWRT_RELEASE": rel_u,
        "OPTIONS_OPENWRT_KERNEL": v["openwrt_kernel_options"],
        "OPTIONS_KERNEL_USAGE": v["kernel_usage_options"],
        "OPTIONS_KERNEL_SOURCE": v["kernel_source_options"],
        "OPTIONS_KERNEL_VERSION": v["kernel_version_options"],
        "OPTIONS_KERNEL_PACKAGE": v["kernel_package_options"],
        "OPTIONS_KERNEL_TOOLCHAIN": v["kernel_toolchain_options"],
        "OPTIONS_DOCKER_IMAGE": v["docker_image_options"],
    }
    blocks = {
        "SCRIPT_INIT_OPENWRT": v["scripts"]["init_openwrt"],
        "SCRIPT_INIT_KERNEL": v["scripts"]["init_kernel"],
        "SCRIPT_DISK": v["scripts"]["disk"],
    }
    return scalars, lists, blocks


def render(text, scalars, lists, blocks, path):
    out = []
    for line in text.split("\n"):
        m = re.match(r"^(\s*)@@([A-Z0-9_]+)@@\s*$", line)
        if m:
            ind, name = m.group(1), m.group(2)
            if (name in lists or name in blocks) and not ind:
                raise SyncError(f"{path}: token @@{name}@@ must be indented (template bug)")
            if name in lists:
                out.extend(f"{ind}- {yaml_q(o)}" for o in lists[name])
                continue
            if name in blocks:
                out.extend((ind + b) if b.strip() else "" for b in blocks[name].split("\n"))
                continue
        out.append(line)
    text = "\n".join(out)

    def sub(m):
        name = m.group(1)
        if name not in scalars:
            raise SyncError(f"{path}: unknown template token @@{name}@@")
        return scalars[name]

    text = re.sub(r"@@([A-Z0-9_]+)@@", sub, text)
    if "@@" in text:
        raise SyncError(f"{path}: unresolved template token left after rendering")
    return text


def shq(value):
    if "'" in value:
        raise SyncError(f"value {value!r} contains a quote and cannot be written to ophub-upstream.env")
    return "'" + value + "'"


def make_upstream_env(v):
    rows = [
        ("OPHUB_CONTAINER", v["container"]), ("OPHUB_CONTAINER_PATH", v["container_path"]),
        ("KCFG_REPO", v["kcfg_repo"]), ("KCFG_BRANCH", v["kcfg_branch"]), ("KCFG_PATH", v["kcfg_path"]),
        ("KCFG_DEFAULT_FLAVOR", v["kcfg_default_flavor"]),
        ("LUCI_AMLOGIC_URL", v["luci_url"]), ("LUCI_AMLOGIC_BRANCH", v["luci_branch"]),
        ("ROOT_SHADOW_HASH", v["shadow_hash"]),
        ("OPHUB_DEFAULT_TAGS", v["default_tags"]),
        ("OPHUB_SPECIFIC_5XY", v["specific_5xy"]), ("OPHUB_SPECIFIC_6XY", v["specific_6xy"]),
    ]
    head = ("# Generated by tools/sync_ophub.py - constants mirrored from the OPHUB repositories.\n"
            "# Do not edit: it is rewritten on every sync.\n")
    return head + "".join(f"{k}={shq(val)}\n" for k, val in rows)


def make_boards_doc(v):
    rows = sorted(v["boards"], key=lambda r: (r["board"], r["model"]))
    head = ("# Boards known to the OPHUB build chain (generated by tools/sync_ophub.py)\n"
            "# Use the BOARD column in the `openwrt_board` workflow input, e.g. s905x3,h68k\n"
            "# BUILD=no boards are only built when named explicitly.\n"
            "# KERNEL_TAGS: boards with the 'stable' tag accept custom/self-built kernels;\n"
            "#              vendor tags (rk3588, rk35xx, s905x4, ...) need kernel_mode=ophub.\n"
            f"# {v['board_count']} unique boards\n")
    w = max([len(r["board"]) for r in rows] + [5]) + 2
    lines = [f"{'BOARD':<{w}}{'PLATFORM':<11}{'SOC':<10}{'BUILD':<6}{'KERNEL_TAGS':<20}MODEL"]
    for r in rows:
        lines.append(f"{r['board']:<{w}}{r['platform']:<11}{r['soc']:<10}{r['build']:<6}{r['tags']:<20}{r['model']}")
    return head + "\n".join(lines) + "\n"


def build_file_set(v, releases, self_text):
    scalars, lists, blocks = build_token_map(v, releases)
    files = {}
    for path, content in TEMPLATES.items():
        files[path] = render(content, scalars, lists, blocks, path) if "@@" in content else content
    files["scripts/ophub-upstream.env"] = make_upstream_env(v)
    files["docs/boards.txt"] = make_boards_doc(v)
    if self_text is not None:
        files["tools/sync_ophub.py"] = self_text
    return files


# --------------------------------------------------------------------------- writing
def is_user_owned(rel):
    return any(rel == p or rel.startswith(p) for p in USER_OWNED_PREFIXES)


def want_exec(rel):
    return rel.endswith(EXECUTABLE_SUFFIXES) and (rel.startswith("scripts/") or rel.startswith("tools/") or
                                                   rel.startswith("config/openwrt/diy") or "/uci-defaults/" in rel)


def write_files(out, files, args):
    stats = {"created": [], "updated": [], "unchanged": [], "kept": []}
    for rel in sorted(files):
        content = files[rel]
        dest = os.path.join(out, rel)
        exists = os.path.isfile(dest)
        refresh = getattr(args, "refresh_readme", False) and rel == "README.md"
        if exists and is_user_owned(rel) and not args.force_user_files and not refresh:
            stats["kept"].append(rel)
            continue
        if exists:
            with open(dest, "rb") as fh:
                same = fh.read() == content.encode("utf-8")
            mode_ok = (not want_exec(rel)) or os.access(dest, os.X_OK)
            if same and mode_ok:
                stats["unchanged"].append(rel)
                continue
            status = "updated"
        else:
            status = "created"
        stats[status].append(rel)
        if args.dry_run or args.check:
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        if want_exec(rel):
            os.chmod(dest, os.stat(dest).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stats


def cleanup_obsolete(out, args):
    removed, notes = [], []
    for rel in OBSOLETE_GENERATED:
        path = os.path.join(out, rel)
        if os.path.isfile(path):
            removed.append(rel)
            if not (args.dry_run or args.check):
                os.remove(path)
    for rel, known in OBSOLETE_USER_HASHED.items():
        path = os.path.join(out, rel)
        if not os.path.isfile(path):
            continue
        with open(path, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        if digest == known:
            removed.append(rel)
            if not (args.dry_run or args.check):
                os.remove(path)
        else:
            notes.append(rel)
    if not (args.dry_run or args.check):
        for d in ("config/recipes",):
            full = os.path.join(out, d)
            if os.path.isdir(full) and not os.listdir(full):
                os.rmdir(full)
    return removed, notes


def make_zip(out_dir, zip_path, prefix):
    """Reproducible zip (sorted entries, fixed timestamps) so repeated runs are byte-identical."""
    entries = []
    for root, dirs, fnames in os.walk(out_dir):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        for f in sorted(fnames):
            full = os.path.join(root, f)
            entries.append((os.path.relpath(full, out_dir).replace(os.sep, "/"), full))
    tmp = zip_path + ".tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel, full in sorted(entries):
            zi = zipfile.ZipInfo(f"{prefix}/{rel}", date_time=(2026, 1, 1, 0, 0, 0))
            executable = os.access(full, os.X_OK)
            zi.external_attr = ((0o755 if executable else 0o644) | stat.S_IFREG) << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            with open(full, "rb") as fh:
                zf.writestr(zi, fh.read())
    os.replace(tmp, zip_path)
    info(f"zip written: {zip_path} ({len(entries)} files)")


# --------------------------------------------------------------------------- lock / openwrt versions
def load_lock(out):
    path = os.path.join(out, LOCK_NAME)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (ValueError, OSError):
            warn(f"{LOCK_NAME} is unreadable; treating this as a first sync")
    return {}


def fetch_openwrt_versions(timeout=60):
    """Latest 3 patch tags of the newest 25.12+ stable series (apk only)."""
    res = subprocess.run(["git", "ls-remote", "--refs", "--tags", "https://github.com/openwrt/openwrt", "refs/tags/v*"],
                         capture_output=True, text=True, timeout=timeout, check=True)
    tags = set()
    for line in res.stdout.splitlines():
        m = re.search(r"refs/tags/v(\d+)\.(\d+)\.(\d+)$", line)
        if m:
            ver = tuple(int(x) for x in m.groups())
            if ver[:2] >= (25, 12):
                tags.add(ver)
    series = sorted({t[:2] for t in tags}, reverse=True)[:1]
    out = []
    for s in series:
        out += ["v%d.%d.%d" % t for t in sorted((t for t in tags if t[:2] == s), reverse=True)[:3]]
    return out


def summarize_changes(prev, cur):
    if not prev:
        return ["first sync (no previous lock file)"]
    changes = []
    pf, cf = prev.get("fingerprints", {}), cur.get("fingerprints", {})
    for k in sorted(set(pf) | set(cf)):
        if pf.get(k) != cf.get(k):
            changes.append(f"upstream changed: {k}")
    pv, cv = prev.get("values", {}), cur.get("values", {})
    for k in sorted(set(pv) | set(cv)):
        if pv.get(k) != cv.get(k):
            a, b = pv.get(k), cv.get(k)
            if isinstance(a, list) and isinstance(b, list):
                add, rem = [x for x in b if x not in a], [x for x in a if x not in b]
                detail = (f" +{add}" if add else "") + (f" -{rem}" if rem else "")
                changes.append(f"value '{k}' changed{detail}")
            else:
                changes.append(f"value '{k}': {a!r} -> {b!r}")
    return changes


# --------------------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Create / refresh the OpenWrt-stable-on-OPHUB builder repository (idempotent).",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__.split("EXAMPLES")[-1])
    ap.add_argument("--out", default="openwrt-stable-ophub", help="target repository directory")
    for key in REPOS:
        ap.add_argument(f"--{key}", metavar="PATH", help=f"{REPOS[key]['slug']}: dir, .zip or 'github'")
    ap.add_argument("--branch", default="main", help="branch to download when fetching from GitHub")
    ap.add_argument("--search-dir", action="append", help="extra folder to look for OPHUB snapshots")
    ap.add_argument("--offline", action="store_true", help="never download anything")
    ap.add_argument("--openwrt-releases", help="comma list of vX.Y.Z tags for the release dropdown")
    ap.add_argument("--refresh-openwrt-versions", action="store_true",
                    help="query github.com/openwrt/openwrt for the newest stable tags")
    ap.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    ap.add_argument("--check", action="store_true", help="like --dry-run but exit 1 when files differ")
    ap.add_argument("--force-user-files", action="store_true",
                    help="also overwrite user-owned files (config/**, README.md, VERSION, CHANGELOG.md)")
    ap.add_argument("--refresh-readme", action="store_true",
                    help="overwrite README.md only (other user-owned files stay untouched)")
    ap.add_argument("--force", action="store_true", help="continue despite compatibility problems")
    ap.add_argument("--zip", metavar="FILE", help="also write a reproducible zip of the repository")
    ap.add_argument("--version", action="version", version=f"sync_ophub {GENERATOR_VERSION} (builder {BUILDER_VERSION})")
    args = ap.parse_args(argv)

    out = os.path.abspath(args.out)
    try:
        srcs = locate_sources(args)
        values, fps, problems = collect_upstream(srcs)
    except SyncError as exc:
        err(str(exc))
        return 2
    for n in values.get("notes", []):
        warn(n)
    if problems:
        for p in problems:
            err(p)
        if not args.force:
            err("OPHUB changed in a way this generator does not know. Update tools/sync_ophub.py "
                "(or re-run with --force to generate anyway).")
            return 2

    lock = load_lock(out)
    for k, old_fp in (lock.get("fingerprints") or {}).items():
        if k.startswith(("upload/", "luci/")):
            fps.setdefault(k, old_fp)
    if args.openwrt_releases:
        releases = [r.strip() for r in args.openwrt_releases.split(",") if r.strip()]
    elif args.refresh_openwrt_versions:
        try:
            releases = fetch_openwrt_versions()
            info("OpenWrt releases: " + ", ".join(releases))
        except Exception as exc:  # noqa: BLE001
            warn(f"could not query OpenWrt tags ({exc}); keeping previous list")
            releases = lock.get("openwrt_releases") or OPENWRT_RELEASE_DEFAULTS
    else:
        releases = lock.get("openwrt_releases") or OPENWRT_RELEASE_DEFAULTS

    self_path = os.path.abspath(__file__)
    with open(self_path, encoding="utf-8") as fh:
        self_text = fh.read()
    files = build_file_set(values, releases, self_text)

    values_for_lock = {k: val for k, val in values.items()
                       if k not in ("scripts", "boards", "notes")}
    values_for_lock["scripts_sha256"] = {k: sha256_text(s) for k, s in values["scripts"].items()}
    new_lock = {"generator_version": GENERATOR_VERSION, "builder_version": BUILDER_VERSION,
                "fingerprints": fps, "values": values_for_lock, "openwrt_releases": releases}
    files[LOCK_NAME] = json.dumps(new_lock, indent=2, sort_keys=True) + "\n"

    changes = summarize_changes(lock, new_lock)
    info("Upstream status: " + ("no change since last sync" if not changes else f"{len(changes)} change(s)"))
    for c in changes[:25]:
        print(f"         - {c}")

    stats = write_files(out, files, args)
    removed, keep_notes = cleanup_obsolete(out, args)
    stats["removed"] = removed
    print(f"created={len(stats['created'])} updated={len(stats['updated'])} "
          f"unchanged={len(stats['unchanged'])} kept(user)={len(stats['kept'])} removed={len(removed)}")
    for rel in removed:
        print(f"  {'would remove' if (args.dry_run or args.check) else 'removed'} (obsolete): {rel}")
    for rel in keep_notes:
        warn(f"{rel} is obsolete but you changed it, so it was kept; delete it when you no longer need it")
    for rel in stats["created"] + stats["updated"]:
        tag = "would write" if (args.dry_run or args.check) else "wrote"
        print(f"  {tag}: {rel}")

    if args.zip and not (args.dry_run or args.check):
        make_zip(out, os.path.abspath(args.zip), os.path.basename(out.rstrip(os.sep)))
    if args.check and (stats["created"] or stats["updated"] or stats["removed"]):
        err("repository is out of date; run without --check to refresh")
        return 1
    return 0


# ---------------------------------------------------------------------------
# Embedded data (written by the build tool): fallback scripts and repository templates.
# Tokens like @@NAME@@ are filled in from the OPHUB snapshot at sync time.
# ---------------------------------------------------------------------------
EMBEDDED_SCRIPTS.update({
    'init_openwrt': r'''docker rmi -f $(docker images -q) 2>/dev/null || true
[[ -n "${AGENT_TOOLSDIRECTORY}" ]] && sudo rm -rf "${AGENT_TOOLSDIRECTORY}"
sudo rm -rf /usr/share/dotnet /usr/local/lib/android 2>/dev/null
sudo swapoff -a
sudo rm -f /swapfile /mnt/swapfile
sudo apt-get -y update
sudo apt-get -y purge azure-cli ghc* zulu* llvm* firefox google* dotnet* powershell openjdk* mongodb* moby* || true
sudo apt-get -y install $(curl -fsSL https://ophub.org/ubuntu2404-make-openwrt-depends)
sudo systemctl daemon-reload
#sudo apt-get -y full-upgrade
sudo apt-get -y autoremove --purge
sudo apt-get clean
sudo sed -i '/NVM_DIR/d;/skel/d' /root/{.bashrc,.profile}
sudo rm -rf ~/{.cargo,.dotnet,.rustup}
sudo timedatectl set-timezone "${TZ:-Etc/UTC}"
sudo ntpdate ntp.ubuntu.com 0.pool.ntp.org || true
sudo timedatectl set-ntp true
date -u
timedatectl status || true
echo "status=success" >> ${GITHUB_OUTPUT}
'''.rstrip('\n'),
    'init_kernel': r'''docker rmi -f $(docker images -q) 2>/dev/null || true
[[ -n "${AGENT_TOOLSDIRECTORY}" ]] && sudo rm -rf "${AGENT_TOOLSDIRECTORY}"
sudo rm -rf /usr/share/dotnet /usr/local/lib/android 2>/dev/null
sudo swapoff -a
sudo rm -f /swapfile /mnt/swapfile
sudo apt-get -y update
sudo apt-get -y purge azure-cli ghc* zulu* llvm* firefox google* dotnet* powershell openjdk* mongodb* moby* || true
sudo apt-get -y install $(curl -fsSL https://ophub.org/ubuntu2604-build-armbian-depends)
sudo systemctl daemon-reload
#sudo apt-get -y full-upgrade
sudo apt-get -y autoremove --purge
sudo apt-get clean
sudo sed -i '/NVM_DIR/d;/skel/d' /root/{.bashrc,.profile}
sudo rm -rf ~/{.cargo,.dotnet,.rustup}
sudo timedatectl set-timezone "${TZ:-Etc/UTC}"
sudo ntpdate ntp.ubuntu.com 0.pool.ntp.org || true
sudo timedatectl set-ntp true
date -u
timedatectl status || true
echo "status=success" >> ${GITHUB_OUTPUT}
'''.rstrip('\n'),
    'disk': r'''# Get available space in exact GB
root_avail=$(df --block-size=1G / | tail -1 | awk '{print $4}')
root_size=$(( root_avail - 4 ))
[[ "${root_size}" -gt 0 ]] || { echo "Error: Insufficient space on /: ${root_avail}G available"; exit 1; }

sudo truncate -s "${root_size}"G /root.img
build_dev=$(sudo losetup --find --show /root.img)
echo "Using /: ${root_size}G"

sudo mkfs.xfs -f -i sparse=0 -b size=4096 "${build_dev}"
sudo mkdir -p /builder
sudo mount "${build_dev}" /builder
sudo chown -R runner:runner /builder
df -Th
echo "status=success" >> ${GITHUB_OUTPUT}
'''.rstrip('\n'),
})

TEMPLATES.update({
    '.github/actions/kernel-build/action.yml': r'''name: Build OPHUB kernel (customised)
description: >-
  Compile an OPHUB kernel with the official OPHUB action, then apply customisations:
  kernel config fragment, custom patches, external (out-of-tree) modules, module removal
  and a custom signature. Expects /builder to be mounted (see prepare-runner, kind=kernel).
  The ccache is restored before and saved after the compile EVEN WHEN THE JOB FAILS (rolling key,
  older entries pruned), so a failed run (e.g. a broken external module after a 3 hour compile)
  is cheap to repeat. Logs of failed external modules are uploaded as an artifact.

inputs:
  kernel_version:
    description: "Kernel series, e.g. 6.12.y"
    required: true
  kernel_source:
    description: "Kernel source owner (unifreq / ophub) or owner/repo@branch"
    default: "@@DEFAULT_KERNEL_SOURCE@@"
  kernel_auto:
    description: "Auto use the latest kernel"
    default: "true"
  delete_source:
    description: "Delete source after compilation"
    default: "true"
  kernel_package:
    description: "Compile package list (all / dtbs)"
    default: "@@DEFAULT_KERNEL_PACKAGE@@"
  kernel_toolchain:
    description: "Compilation toolchain (gcc / clang / gcc-X.Y)"
    default: "@@DEFAULT_KERNEL_TOOLCHAIN@@"
  ccache_clear:
    description: "Clear ccache before compiling"
    default: "false"
  docker_image:
    description: "Armbian docker image flavour (resolute / noble / ...)"
    default: "@@DEFAULT_DOCKER_IMAGE@@"
  kernel_sign:
    description: "Kernel custom signature (suffix of uname -r), e.g. -custom"
    default: "-custom"
  config_flavor:
    description: "OPHUB kernel config flavor (stable / rk3588 / rk35xx / h6 ...)"
    default: "@@DEFAULT_CONFIG_FLAVOR@@"
  compress_format:
    description: "initrd compression format (gzip / lzma / xz / zstd / lz4); empty = OPHUB default"
    default: ""
  kernel_config_extra:
    description: "Extra kernel config fragment (see config/kernel/config.fragment)"
    default: ""
  kernel_modules_extra:
    description: "Extra external modules (see config/kernel/modules.txt), ';' separated"
    default: ""
  kernel_modules_remove:
    description: "Modules to remove (names or globs)"
    default: ""
  module_failure:
    description: "stop = a failing external module fails the job; skip = skip that module, report it, keep the kernel"
    default: "stop"
  use_patches:
    description: "Apply patches from config/kernel/patches (when any *.patch exists)"
    default: "true"
  github_token:
    description: "Token used to read the kernel source commit hash (API rate limit)"
    required: true

outputs:
  output_path:
    description: "Directory with the kernel tarballs"
    value: ${{ steps.result.outputs.output_path }}
  versions:
    description: "Compiled kernel versions joined with _ (e.g. 6.12.58_6.18.2)"
    value: ${{ steps.result.outputs.versions }}

runs:
  using: composite
  steps:
    - name: Get kernel source commit hash
      id: kernelhash
      shell: bash
      env:
        KERNEL_SOURCE: ${{ inputs.kernel_source }}
        KERNEL_VERSION: ${{ inputs.kernel_version }}
        GH_TOKEN: ${{ inputs.github_token }}
      run: |
        owner="${KERNEL_SOURCE%%@*}"
        owner="${owner%%/*}"
        api_url="https://api.github.com/repos/${owner}/linux-${KERNEL_VERSION}/git/ref/heads/main"
        source_hash=$(curl -fsSL -m 20 \
            -H "Accept: application/vnd.github+json" \
            -H "Authorization: Bearer ${GH_TOKEN}" \
            "${api_url}" | jq -r '.object.sha' 2>/dev/null || true)
        [[ -z "${source_hash}" || "${source_hash}" == "null" ]] && source_hash="${GITHUB_SHA}"
        echo "source_hash=${source_hash}" >> "${GITHUB_ENV}"

    # Rolling ccache: every run saves a NEW entry (unique key) and restores the newest one that
    # matches the prefix. A plain actions/cache would skip the save when the job fails -- exactly
    # when the 3 hour compile result is most valuable.
    - name: Compute ccache keys
      shell: bash
      env:
        TOOLCHAIN: ${{ inputs.kernel_toolchain }}
        SERIES: ${{ inputs.kernel_version }}
      run: |
        prefix="kernel-${TOOLCHAIN}-${SERIES}-"
        {
          echo "ccache_prefix=${prefix}"
          echo "ccache_hash_prefix=${prefix}${source_hash}-"
          echo "ccache_key=${prefix}${source_hash}-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
        } >> "${GITHUB_ENV}"

    - name: Restore ccache
      id: ccache
      if: ${{ inputs.ccache_clear != 'true' }}
      uses: @@ACTION_CACHE_RESTORE@@
      with:
        path: /builder/ccache
        key: ${{ env.ccache_key }}
        restore-keys: |
          ${{ env.ccache_hash_prefix }}
          ${{ env.ccache_prefix }}

    - name: Prepare customisations (config, patches, external modules)
      id: prep
      shell: bash
      env:
        WORKSPACE: ${{ github.workspace }}
        BUILD_ROOT: /builder
        CONFIG_FLAVOR: ${{ inputs.config_flavor }}
        KERNEL_CONFIG_EXTRA: ${{ inputs.kernel_config_extra }}
        KERNEL_MODULES_EXTRA: ${{ inputs.kernel_modules_extra }}
        KERNEL_MODULES_REMOVE: ${{ inputs.kernel_modules_remove }}
        MODULE_FAILURE: ${{ inputs.module_failure }}
        KERNEL_SERIES: ${{ inputs.kernel_version }}
        USE_PATCHES: ${{ inputs.use_patches }}
        KERNEL_PACKAGE: ${{ inputs.kernel_package }}
        DELETE_SOURCE: ${{ inputs.delete_source }}
      run: bash "${GITHUB_WORKSPACE}/scripts/kernel_prepare.sh"

    - name: Compile the kernel [ ${{ inputs.kernel_version }} ]
      id: compile
      uses: @@OPHUB_ARMBIAN_ACTION@@
      with:
        build_target: kernel
        kernel_source: ${{ inputs.kernel_source }}
        kernel_version: ${{ inputs.kernel_version }}
        kernel_auto: ${{ inputs.kernel_auto }}
        delete_source: ${{ steps.prep.outputs.delete_source_effective }}
        kernel_package: ${{ inputs.kernel_package }}
        kernel_sign: ${{ inputs.kernel_sign }}
        kernel_toolchain: ${{ inputs.kernel_toolchain }}
        ccache_clear: ${{ inputs.ccache_clear }}
        compress_format: ${{ inputs.compress_format }}
        config_flavor: ${{ steps.prep.outputs.config_flavor_arg }}
        kernel_config: ${{ steps.prep.outputs.kernel_config_dir }}
        kernel_patch: ${{ steps.prep.outputs.kernel_patch_dir }}
        auto_patch: ${{ steps.prep.outputs.auto_patch }}
        docker_hostpath: /builder
        docker_image: @@DOCKER_IMAGE_EXPR@@

    - name: Post-process kernel (external modules, removals, repack)
      id: post
      shell: bash
      env:
        WORKSPACE: ${{ github.workspace }}
        BUILD_ROOT: /builder
        KERNEL_SIGN: ${{ inputs.kernel_sign }}
        KERNEL_TOOLCHAIN: ${{ inputs.kernel_toolchain }}
        KERNEL_CONFIG_EXTRA: ${{ inputs.kernel_config_extra }}
        MODULE_FAILURE: ${{ inputs.module_failure }}
        KERNEL_DELETE_SOURCE: ${{ inputs.delete_source }}
        NEED_EXT_BUILD: ${{ steps.prep.outputs.need_ext_build }}
        NEED_POST: ${{ steps.prep.outputs.need_post }}
      run: bash "${GITHUB_WORKSPACE}/scripts/kernel_post.sh"

    # Runs even when the compile or the post-processing failed (but not when nothing was compiled).
    - name: Save ccache
      id: ccache_save
      if: ${{ always() && steps.compile.conclusion != 'skipped' }}
      uses: @@ACTION_CACHE_SAVE@@
      with:
        path: /builder/ccache
        key: ${{ env.ccache_key }}

    # Keep only the newest ccache entry per series: the Actions cache quota is 10 GB per repository.
    # Needs "actions: write" in the calling job; without it this step only prints a warning.
    - name: Prune older ccache entries
      if: ${{ always() && steps.ccache_save.conclusion == 'success' }}
      continue-on-error: true
      shell: bash
      env:
        GH_TOKEN: ${{ github.token }}
        GH_REPO: ${{ github.repository }}
        PREFIX: ${{ env.ccache_prefix }}
      run: |
        ids="$(gh cache list --key "${PREFIX}" --limit 100 --json id,createdAt \
            --jq 'sort_by(.createdAt) | reverse | .[1:] | .[].id')" || { echo "::warning::cannot list caches (permission actions: write?)"; exit 0; }
        for id in ${ids}; do
            gh cache delete "${id}" >/dev/null 2>&1 && echo "Removed older ccache entry ${id}" || true
        done

    - name: Upload external module logs (post-processing failed)
      if: ${{ always() && steps.post.conclusion == 'failure' }}
      uses: @@ACTION_UPLOAD_ARTIFACT@@
      with:
        name: ext-module-logs-${{ inputs.kernel_version }}
        path: /builder/compile-kernel/ext/logs
        retention-days: 7
        if-no-files-found: ignore
        overwrite: true # "Re-run failed jobs" uploads the same name again

    - name: Collect results
      id: result
      shell: bash
      run: |
        echo "output_path=${PACKAGED_OUTPUTPATH}" >> "${GITHUB_OUTPUT}"
        echo "versions=${PACKAGED_OUTPUTTAGS}" >> "${GITHUB_OUTPUT}"
        echo "Kernel output: ${PACKAGED_OUTPUTPATH} (versions: ${PACKAGED_OUTPUTTAGS})"
        ls -lh "${PACKAGED_OUTPUTPATH}" || true
''',
    '.github/actions/prepare-runner/action.yml': r'''name: Prepare runner
description: >-
  Free disk space, install build dependencies and mount a large /builder volume.
  The scripts are taken verbatim from the OPHUB workflows (kept in sync by tools/sync_ophub.py).

inputs:
  kind:
    description: "openwrt = x86_64 job (OpenWrt compile / image packaging); kernel = arm64 kernel job"
    required: true

runs:
  using: composite
  steps:
    - name: Initialize the build environment (openwrt)
      if: ${{ inputs.kind == 'openwrt' }}
      shell: bash
      env:
        DEBIAN_FRONTEND: noninteractive
        TZ: Etc/UTC
      run: |
        @@SCRIPT_INIT_OPENWRT@@

    - name: Initialize the build environment (kernel)
      if: ${{ inputs.kind == 'kernel' }}
      shell: bash
      env:
        DEBIAN_FRONTEND: noninteractive
        TZ: Etc/UTC
      run: |
        @@SCRIPT_INIT_KERNEL@@

    - name: Create virtual disk for extended storage
      shell: bash
      run: |
        @@SCRIPT_DISK@@
''',
    '.github/workflows/build-openwrt-image.yml': r'''#==============================================================================
# Build OpenWrt stable system image  (kernel OPHUB, opsional kernel kustom)
#
# Kategori input (lihat docs/INPUTS.md):
#   [DASAR]         apa yang dibuat            [ROOTFS]        isi sistem OpenWrt
#   [KERNEL]        dari mana kernelnya        [KUSTOM-KERNEL] kustomisasi kernel (hanya compile)
#   [IMAGE]         pembungkusan image         [LANJUT]        pengaturan lanjutan (biarkan default)
#
# Alur: prepare -> (check-kernel | kernel) + rootfs -> package -> finalize
# Mode check_only berhenti sebelum compile dan hanya memvalidasi.
#
# config_profile (opsional): 1 URL repo Git berisi kustomisasi (struktur sama dengan config/).
# Job prepare mengkloningnya SEKALI dan menyimpannya sebagai artifact "config-profile"
# (retensi 1 hari); semua job lain hanya mengunduh artifact itu. Panduan: docs/CONFIG-PROFILE.md
#
# Dibuat oleh tools/sync_ophub.py dari workflow OPHUB. Kustomisasi permanen: folder config/.
#==============================================================================
name: Build OpenWrt stable system image

# Judul run: versi OpenWrt, board, kernel, signature (+profil bila config_profile diisi).
# run-name hanya bisa memakai github/inputs; sidik jari rootfs & nilai hasil hitung ada di
# anotasi dan ringkasan run.
run-name: "${{ inputs.check_only && '[CEK] ' || '' }}OpenWrt ${{ inputs.openwrt_release == 'custom' && inputs.openwrt_custom_ref || inputs.openwrt_release }} · ${{ inputs.openwrt_board }} · ${{ inputs.kernel_mode }} ${{ inputs.openwrt_kernel }} · ${{ startsWith(inputs.signature, '-') && inputs.signature || format('-{0}', inputs.signature || 'custom') }}${{ inputs.config_profile != '' && ' · +profil' || '' }}"

on:
  workflow_dispatch:
    inputs:
      #---------------------------------------------------------------- [DASAR]
      check_only:
        description: "[DASAR] CEK SAJA (dry-run): validasi input, versi, board, modul/patch & hasil make defconfig, lalu berhenti. Tanpa compile/upload/Release."
        required: false
        default: false
        type: boolean
      openwrt_release:
        description: "[DASAR] Versi OpenWrt 25.12+ berbasis apk (latest-stable / v25.12.6 / openwrt-25.12). custom = isi openwrt_custom_ref."
        required: false
        default: "latest-stable"
        type: choice
        options:
          @@OPTIONS_OPENWRT_RELEASE@@
      openwrt_custom_ref:
        description: "[DASAR] Hanya bila openwrt_release=custom: tag/branch OpenWrt >= 25.12, mis. v25.12.5."
        required: false
        default: ""
        type: string
      openwrt_board:
        description: "[DASAR] Board: all | amlogic | rockchip | allwinner | first50 | range0_30 | atau nama dipisah koma (s905x3,h68k). Daftar: docs/boards.txt"
        required: false
        default: "all"
        type: string
      signature:
        description: "[DASAR] Signature kernel + image, TANPA awalan '-': kernel jadi uname -r 6.12.x-<isi>, banner image memakai <isi>. Huruf/angka/. _ -, maks 40."
        required: false
        default: "custom"
        type: string
      config_profile:
        description: "[DASAR] (Opsional) Profil konfigurasi eksternal: https://github.com/USER/REPO[@branch_or_tag][:subdir]. Isi meniru folder config/. Panduan: docs/CONFIG-PROFILE.md"
        required: false
        default: ""
        type: string
      #---------------------------------------------------------------- [ROOTFS]
      extra_packages:
        description: "[ROOTFS] Tambah/hapus paket (spasi/koma): luci-app-statistics -ppp. Awalan - = hapus, akhiran :m = hanya build. Melengkapi config/openwrt/packages.txt"
        required: false
        default: ""
        type: string
      extra_sources:
        description: "[ROOTFS] Sumber paket pihak ketiga, dipisah ';': 'feed NAMA URL [branch]' atau 'pkg NAMA URL [branch]'. Melengkapi config/openwrt/sources.txt"
        required: false
        default: ""
        type: string
      extra_config:
        description: "[ROOTFS] (Lanjut) Baris .config OpenWrt mentah dipisah ';', mis. CONFIG_LUCI_LANG_zh_Hans=y"
        required: false
        default: ""
        type: string
      uci_defaults_inline:
        description: "[ROOTFS] Perintah shell sekali jalan saat boot pertama (pisah ; atau \\n). Skrip panjang: config/openwrt/files/etc/uci-defaults/"
        required: false
        default: ""
        type: string
      openwrt_ip:
        description: "[ROOTFS] Alamat IP LAN bawaan."
        required: false
        default: "192.168.1.1"
        type: string
      rootfs_reuse:
        description: "[ROOTFS] auto = pakai ulang rootfs dari Release rootfs_cache bila semua inputnya identik (hemat 3-5 jam) | rebuild = paksa bangun ulang"
        required: false
        default: "auto"
        type: choice
        options:
          - auto
          - rebuild
      #---------------------------------------------------------------- [KERNEL]
      kernel_mode:
        description: "[KERNEL] compile = bangun kernel sekarang (WAJIB untuk opsi KUSTOM-KERNEL) | release = pakai Release kernel_<usage> repo ini | ophub = kernel resmi ophub/kernel"
        required: false
        default: "compile"
        type: choice
        options:
          - compile
          - release
          - ophub
      openwrt_kernel:
        description: "[KERNEL] Seri kernel, mis. 6.12.y_6.18.y. Board yang tidak mendukung seri itu dilewati otomatis."
        required: false
        default: "@@DEFAULT_OPENWRT_KERNEL@@"
        type: choice
        options:
          @@OPTIONS_OPENWRT_KERNEL@@
      kernel_usage:
        description: "[KERNEL] Keluarga tag kernel (kernel_<usage>). Biarkan stable kecuali Anda tahu perlunya."
        required: false
        default: "@@DEFAULT_KERNEL_USAGE@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_USAGE@@
      #---------------------------------------------------------------- [KUSTOM-KERNEL] (hanya kernel_mode=compile)
      kernel_modules_extra:
        description: "[KUSTOM-KERNEL] Modul eksternal 'nama|git-url|ref|subdir|make-args|autoload|patches|kernel' dipisah ';'. Panduan: docs/EXTERNAL-MODULES.md"
        required: false
        default: ""
        type: string
      kernel_modules_remove:
        description: "[KUSTOM-KERNEL] Modul bawaan yang dihapus (nama atau glob, dipisah spasi/koma)."
        required: false
        default: ""
        type: string
      kernel_config_extra:
        description: "[KUSTOM-KERNEL] Ubah .config kernel, mis. CONFIG_FOO=m; -CONFIG_BAR"
        required: false
        default: ""
        type: string
      module_failure:
        description: "[KUSTOM-KERNEL] stop = satu modul eksternal gagal -> job gagal | skip = modul itu dilewati & dilaporkan, kernel tetap jadi"
        required: false
        default: "stop"
        type: choice
        options:
          - stop
          - skip
      kernel_publish:
        description: "[KUSTOM-KERNEL] Unggah kernel ke Release kernel_<usage> repo ini (untuk update kernel online & kernel_mode=release)"
        required: false
        default: true
        type: boolean
      #---------------------------------------------------------------- [IMAGE]
      openwrt_size:
        description: "[IMAGE] Ukuran partisi dalam MiB: rootfs (>= 1024, mis. 2048) atau boot/rootfs (mis. 512/2048). Kosong = default OPHUB."
        required: false
        default: ""
        type: string
      #---------------------------------------------------------------- [LANJUT] (hanya kernel_mode=compile)
      kernel_source:
        description: "[LANJUT] Sumber kernel (pemilik repo linux-X.Y.y). Biarkan default."
        required: false
        default: "@@DEFAULT_KERNEL_SOURCE@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_SOURCE@@
      kernel_toolchain:
        description: "[LANJUT] Toolchain kompilasi kernel. Biarkan default."
        required: false
        default: "@@DEFAULT_KERNEL_TOOLCHAIN@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_TOOLCHAIN@@

env:
  TZ: Etc/UTC

jobs:
  #----------------------------------------------------------------------------
  prepare:
    runs-on: @@RUNS_ON_OPENWRT@@
    if: ${{ github.event.repository.owner.id == github.event.sender.id }}
    permissions:
      contents: write
    env:
      GH_TOKEN: ${{ github.token }}
      GH_REPO: ${{ github.repository }}
    outputs:
      ref: ${{ steps.ref.outputs.ref }}
      sha: ${{ steps.ref.outputs.sha }}
      repo_url: ${{ steps.ref.outputs.repo_url }}
      version: ${{ steps.ref.outputs.version }}
      series_branch: ${{ steps.ref.outputs.series_branch }}
      feeds_url: ${{ steps.ref.outputs.feeds_url }}
      kernel_matrix: ${{ steps.names.outputs.kernel_matrix }}
      kernel_sign: ${{ steps.names.outputs.kernel_sign }}
      kernel_repo_slug: ${{ steps.names.outputs.kernel_repo_slug }}
      build_tag: ${{ steps.names.outputs.build_tag }}
      builder: ${{ steps.names.outputs.builder }}
      board_matrix: ${{ steps.boards.outputs.board_matrix }}
      board_count: ${{ steps.boards.outputs.board_count }}
      rootfs_fp: ${{ steps.fp.outputs.fp }}
      rootfs_cached: ${{ steps.lookup.outputs.cached }}
      ophub_commits: ${{ steps.commits.outputs.commits }}
      profile_mode: ${{ steps.profile.outputs.mode }}
      profile_commit: ${{ steps.profile.outputs.commit }}
      profile_items: ${{ steps.profile.outputs.items }}
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@
        with:
          persist-credentials: false

      - name: Checkout OPHUB board database
        uses: @@ACTION_CHECKOUT@@
        with:
          repository: @@OPHUB_OPENWRT_REPO@@
          path: .ophub-openwrt
          sparse-checkout: make-openwrt/openwrt-files/common-files/etc
          fetch-depth: 1

      - name: Resolve OpenWrt release
        id: ref
        env:
          SELECTOR: ${{ inputs.openwrt_release }}
          CUSTOM_REF: ${{ inputs.openwrt_custom_ref }}
        run: python3 scripts/resolve_openwrt_ref.py "${SELECTOR}" --custom="${CUSTOM_REF}"

      - name: Validate inputs (conflicts, formats, kernel Release)
        id: names
        env:
          IN_CHECK_ONLY: ${{ inputs.check_only }}
          IN_OPENWRT_RELEASE: ${{ inputs.openwrt_release }}
          IN_OPENWRT_CUSTOM_REF: ${{ inputs.openwrt_custom_ref }}
          IN_OPENWRT_BOARD: ${{ inputs.openwrt_board }}
          IN_OPENWRT_IP: ${{ inputs.openwrt_ip }}
          IN_ROOTFS_REUSE: ${{ inputs.rootfs_reuse }}
          IN_KERNEL_MODE: ${{ inputs.kernel_mode }}
          IN_OPENWRT_KERNEL: ${{ inputs.openwrt_kernel }}
          IN_KERNEL_USAGE: ${{ inputs.kernel_usage }}
          IN_SIGNATURE: ${{ inputs.signature }}
          IN_CONFIG_PROFILE: ${{ inputs.config_profile }}
          IN_KERNEL_MODULES_EXTRA: ${{ inputs.kernel_modules_extra }}
          IN_KERNEL_MODULES_REMOVE: ${{ inputs.kernel_modules_remove }}
          IN_KERNEL_CONFIG_EXTRA: ${{ inputs.kernel_config_extra }}
          IN_MODULE_FAILURE: ${{ inputs.module_failure }}
          IN_KERNEL_PUBLISH: ${{ inputs.kernel_publish }}
          IN_OPENWRT_SIZE: ${{ inputs.openwrt_size }}
          IN_KERNEL_SOURCE: ${{ inputs.kernel_source }}
          IN_KERNEL_TOOLCHAIN: ${{ inputs.kernel_toolchain }}
          DEFAULT_KERNEL_SOURCE: "@@DEFAULT_KERNEL_SOURCE@@"
          DEFAULT_KERNEL_TOOLCHAIN: "@@DEFAULT_KERNEL_TOOLCHAIN@@"
          SERIES_BRANCH: ${{ steps.ref.outputs.series_branch }}
        run: python3 scripts/check_inputs.py image

      # The profile repository is cloned exactly once, here. Every other job downloads this snapshot.
      - name: Snapshot config profile (clone once)
        id: profile
        if: ${{ inputs.config_profile != '' }}
        env:
          PROFILE_URL: ${{ inputs.config_profile }}
        run: python3 scripts/config_profile.py fetch --url "${PROFILE_URL}" --out "${RUNNER_TEMP}/config-profile.tar.gz"

      - name: Upload config profile snapshot (1 day)
        if: ${{ inputs.config_profile != '' }}
        uses: @@ACTION_UPLOAD_ARTIFACT@@
        with:
          name: config-profile
          path: ${{ runner.temp }}/config-profile.tar.gz
          retention-days: 1
          overwrite: true
          if-no-files-found: error

      # Applied BEFORE the fingerprint below, so the rootfs_cache key covers the profile's content.
      - name: Apply config profile
        if: ${{ inputs.config_profile != '' }}
        env:
          KERNEL_MODE: ${{ inputs.kernel_mode }}
        run: |
          python3 scripts/config_profile.py apply --archive "${RUNNER_TEMP}/config-profile.tar.gz" \
            --workspace "${GITHUB_WORKSPACE}" --kernel-mode "${KERNEL_MODE}"

      - name: Select boards
        id: boards
        env:
          SPEC: ${{ inputs.openwrt_board }}
          KERNELS: ${{ inputs.openwrt_kernel }}
          MODE: ${{ inputs.kernel_mode }}
        run: |
          python3 scripts/select_boards.py \
            --db .ophub-openwrt/make-openwrt/openwrt-files/common-files/etc/model_database.conf \
            --spec="${SPEC}" --kernels="${KERNELS}" --mode="${MODE}" --auto true

      - name: Record OPHUB commits
        id: commits
        run: |
          # shellcheck disable=SC1091
          source scripts/ophub-upstream.env
          python3 scripts/ophub_commits.py @@OPHUB_OPENWRT_REPO@@ @@OPHUB_ARMBIAN_REPO@@ @@OPHUB_UPLOAD_REPO@@ \
            --extra-url "${LUCI_AMLOGIC_URL}@${LUCI_AMLOGIC_BRANCH}"

      - name: Rootfs fingerprint
        id: fp
        env:
          OWRT_REF: ${{ steps.ref.outputs.ref }}
          OWRT_SHA: ${{ steps.ref.outputs.sha }}
          OWRT_IP: ${{ inputs.openwrt_ip }}
          REPO_SLUG: ${{ github.repository }}
          KERNEL_MODE: ${{ inputs.kernel_mode }}
          EXTRA_PACKAGES: ${{ inputs.extra_packages }}
          EXTRA_SOURCES: ${{ inputs.extra_sources }}
          EXTRA_CONFIG: ${{ inputs.extra_config }}
          UCI_INLINE: ${{ inputs.uci_defaults_inline }}
        run: python3 scripts/rootfs_cache.py fingerprint --workspace "${GITHUB_WORKSPACE}"

      - name: Look up a reusable rootfs
        id: lookup
        env:
          FP: ${{ steps.fp.outputs.fp }}
          REUSE: ${{ inputs.rootfs_reuse }}
        run: |
          if [[ "${REUSE}" == "rebuild" ]]; then
            echo "rootfs_reuse=rebuild: skipping the cache lookup"
            echo "cached=false" >> "${GITHUB_OUTPUT}"
          else
            python3 scripts/rootfs_cache.py lookup --fp "${FP}"
          fi

      - name: Run description (job summary + annotation)
        env:
          IN_CHECK_ONLY: ${{ inputs.check_only }}
          IN_OPENWRT_RELEASE: ${{ inputs.openwrt_release }}
          IN_OPENWRT_BOARD: ${{ inputs.openwrt_board }}
          IN_OPENWRT_IP: ${{ inputs.openwrt_ip }}
          IN_OPENWRT_SIZE: ${{ inputs.openwrt_size }}
          IN_KERNEL_MODE: ${{ inputs.kernel_mode }}
          IN_OPENWRT_KERNEL: ${{ inputs.openwrt_kernel }}
          IN_KERNEL_USAGE: ${{ inputs.kernel_usage }}
          IN_KERNEL_PUBLISH: ${{ inputs.kernel_publish }}
          IN_MODULE_FAILURE: ${{ inputs.module_failure }}
          IN_SIGNATURE: ${{ inputs.signature }}
          IN_CONFIG_PROFILE: ${{ inputs.config_profile }}
          IN_EXTRA_PACKAGES: ${{ inputs.extra_packages }}
          IN_EXTRA_SOURCES: ${{ inputs.extra_sources }}
          IN_EXTRA_CONFIG: ${{ inputs.extra_config }}
          IN_UCI_DEFAULTS_INLINE: ${{ inputs.uci_defaults_inline }}
          IN_KERNEL_MODULES_EXTRA: ${{ inputs.kernel_modules_extra }}
          IN_KERNEL_MODULES_REMOVE: ${{ inputs.kernel_modules_remove }}
          IN_KERNEL_CONFIG_EXTRA: ${{ inputs.kernel_config_extra }}
          PLAN_REF: ${{ steps.ref.outputs.ref }}
          PLAN_SHA: ${{ steps.ref.outputs.sha }}
          PLAN_FP: ${{ steps.fp.outputs.fp }}
          PLAN_CACHED: ${{ steps.lookup.outputs.cached }}
          PLAN_BOARDS: ${{ steps.boards.outputs.board_count }}
          PLAN_SIGNATURE: ${{ steps.names.outputs.builder }}
          PROFILE_MODE: ${{ steps.profile.outputs.mode }}
          PROFILE_COMMIT: ${{ steps.profile.outputs.commit }}
          PROFILE_ITEMS: ${{ steps.profile.outputs.items }}
        run: python3 scripts/run_summary.py image

      - name: Create releases once (parallel jobs only add assets)
        if: ${{ !inputs.check_only }}
        env:
          BUILD_TAG: ${{ steps.names.outputs.build_tag }}
          KERNEL_TAG: kernel_${{ inputs.kernel_usage }}
          KERNEL_MODE: ${{ inputs.kernel_mode }}
          KERNEL_PUBLISH: ${{ inputs.kernel_publish }}
        run: |
          gh release view "${BUILD_TAG}" >/dev/null 2>&1 ||
            gh release create "${BUILD_TAG}" --title "${BUILD_TAG}" --target "${GITHUB_SHA}" \
              --notes "Build in progress..." || true
          CACHE_NOTES="Cache rootfs OpenWrt (dipakai ulang otomatis oleh workflow). Jangan dihapus manual; hanya 5 build terbaru yang disimpan."
          if gh release view rootfs_cache >/dev/null 2>&1; then
            # idempotent; repairs a release whose notes / prerelease flag were reset by an older upload
            gh release edit rootfs_cache --prerelease --notes "${CACHE_NOTES}" || true
          else
            gh release create rootfs_cache --title "rootfs_cache" --target "${GITHUB_SHA}" --prerelease \
              --notes "${CACHE_NOTES}" || true
          fi
          if [[ "${KERNEL_MODE}" == "compile" && "${KERNEL_PUBLISH}" == "true" ]]; then
            gh release view "${KERNEL_TAG}" >/dev/null 2>&1 ||
              gh release create "${KERNEL_TAG}" --title "${KERNEL_TAG}" --target "${GITHUB_SHA}" \
                --notes "Custom kernels built with OPHUB scripts." || true
          fi

  #----------------------------------------------------------------------------
  check-kernel:
    needs: prepare
    if: ${{ inputs.check_only && inputs.kernel_mode == 'compile' }}
    runs-on: @@RUNS_ON_OPENWRT@@
    strategy:
      fail-fast: false
      matrix: ${{ fromJSON(needs.prepare.outputs.kernel_matrix) }}
    name: check-kernel-${{ matrix.kernel_version }}
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

      - name: Apply config profile
        if: ${{ inputs.config_profile != '' }}
        uses: ./.github/actions/apply-profile
        with:
          kernel_mode: ${{ inputs.kernel_mode }}

      - name: Check modules, patches and kernel config (no compile)
        env:
          WORKSPACE: ${{ github.workspace }}
          BUILD_ROOT: ${{ runner.temp }}/kcheck
          KERNEL_SERIES: ${{ matrix.kernel_version }}
          KERNEL_MODULES_EXTRA: ${{ inputs.kernel_modules_extra }}
          KERNEL_MODULES_REMOVE: ${{ inputs.kernel_modules_remove }}
          KERNEL_CONFIG_EXTRA: ${{ inputs.kernel_config_extra }}
          MODULE_FAILURE: ${{ inputs.module_failure }}
          KERNEL_PACKAGE: all
          DELETE_SOURCE: "true"
        run: |
          bash scripts/kernel_prepare.sh
          { echo "### Cek kernel ${KERNEL_SERIES}: modul, patch & config OK (lihat log untuk detail)";
            [[ -s "${BUILD_ROOT}/compile-kernel/ext/failed.txt" ]] && sed 's/^/- DILEWATI: /' "${BUILD_ROOT}/compile-kernel/ext/failed.txt"; } >> "${GITHUB_STEP_SUMMARY}" || true

  #----------------------------------------------------------------------------
  kernel:
    needs: prepare
    if: ${{ !inputs.check_only && inputs.kernel_mode == 'compile' }}
    runs-on: @@RUNS_ON_KERNEL@@
    timeout-minutes: 350
    permissions:
      contents: write
      actions: write # prune older ccache entries (gh cache delete)
    strategy:
      fail-fast: false
      matrix: ${{ fromJSON(needs.prepare.outputs.kernel_matrix) }}
    name: kernel-${{ matrix.kernel_version }}
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

      - name: Apply config profile
        if: ${{ inputs.config_profile != '' }}
        uses: ./.github/actions/apply-profile
        with:
          kernel_mode: ${{ inputs.kernel_mode }}

      - name: Prepare runner
        uses: ./.github/actions/prepare-runner
        with:
          kind: kernel

      - name: Compile and customise the kernel [ ${{ matrix.kernel_version }} ]
        id: kernel
        uses: ./.github/actions/kernel-build
        with:
          kernel_version: ${{ matrix.kernel_version }}
          kernel_source: ${{ inputs.kernel_source }}
          kernel_toolchain: ${{ inputs.kernel_toolchain }}
          kernel_sign: ${{ needs.prepare.outputs.kernel_sign }}
          kernel_config_extra: ${{ inputs.kernel_config_extra }}
          kernel_modules_extra: ${{ inputs.kernel_modules_extra }}
          kernel_modules_remove: ${{ inputs.kernel_modules_remove }}
          module_failure: ${{ inputs.module_failure }}
          github_token: ${{ secrets.GITHUB_TOKEN }}

      - name: Upload kernel as workflow artifact
        uses: @@ACTION_UPLOAD_ARTIFACT@@
        with:
          name: kernel-${{ matrix.kernel_version }}
          path: |
            ${{ steps.kernel.outputs.output_path }}/*.tar.gz
            ${{ steps.kernel.outputs.output_path }}/*.ext-modules.txt
          retention-days: 3
          if-no-files-found: error
          overwrite: true # "Re-run failed jobs" uploads the same name again

      - name: Upload kernel to Release
        uses: @@OPHUB_UPLOAD_ACTION@@
        if: ${{ inputs.kernel_publish && success() }}
        with:
          tag: kernel_${{ inputs.kernel_usage }}
          artifacts: ${{ steps.kernel.outputs.output_path }}/*.tar.gz
          allow_updates: false # keep the release notes written in "prepare"
          remove_artifacts: false
          replaces_artifacts: true
          make_latest: false
          gh_token: ${{ secrets.GITHUB_TOKEN }}

      - name: Upload external module manifest to Release
        if: ${{ inputs.kernel_publish && success() }}
        env:
          GH_TOKEN: ${{ github.token }}
          GH_REPO: ${{ github.repository }}
          TAG: kernel_${{ inputs.kernel_usage }}
          OUT: ${{ steps.kernel.outputs.output_path }}
        run: |
          shopt -s nullglob
          files=()
          for tarball in "${OUT}"/*.tar.gz; do
            version="$(basename "${tarball}" .tar.gz)"
            [[ "${version}" == deb-* ]] && continue
            if [[ -s "${OUT}/${version}.ext-modules.txt" ]]; then
              files+=("${OUT}/${version}.ext-modules.txt")
            else
              # this build has no external modules: drop the manifest of an older build of the same version
              gh release delete-asset "${TAG}" "${version}.ext-modules.txt" --yes >/dev/null 2>&1 || true
            fi
          done
          [[ ${#files[@]} -gt 0 ]] && gh release upload "${TAG}" "${files[@]}" --clobber || true

  #----------------------------------------------------------------------------
  rootfs:
    needs: prepare
    # check_only: always run the configuration stages (to show what would be built).
    # normal run: skip everything when an identical rootfs is already in the cache release.
    if: ${{ inputs.check_only || needs.prepare.outputs.rootfs_cached != 'true' }}
    runs-on: @@RUNS_ON_OPENWRT@@
    timeout-minutes: 360
    permissions:
      contents: write
      actions: write # prune older ccache entries (gh cache delete)
    env:
      OWRT_DIR: /builder/openwrt
      OWRT_REPO_URL: ${{ needs.prepare.outputs.repo_url }}
      OWRT_REF: ${{ needs.prepare.outputs.ref }}
      OWRT_SHA: ${{ needs.prepare.outputs.sha }}
      OWRT_VERSION: ${{ needs.prepare.outputs.version }}
      OWRT_SERIES_BRANCH: ${{ needs.prepare.outputs.series_branch }}
      OWRT_FEEDS_URL: ${{ needs.prepare.outputs.feeds_url }}
      OWRT_IP: ${{ inputs.openwrt_ip }}
      USE_CCACHE: "true"
      EXTRA_PACKAGES: ${{ inputs.extra_packages }}
      EXTRA_SOURCES: ${{ inputs.extra_sources }}
      EXTRA_CONFIG: ${{ inputs.extra_config }}
      UCI_INLINE: ${{ inputs.uci_defaults_inline }}
      REPO_SLUG: ${{ github.repository }}
      KERNEL_MODE: ${{ inputs.kernel_mode }}
      KERNEL_REPO_SLUG: ${{ needs.prepare.outputs.kernel_repo_slug }}
      ROOTFS_FP: ${{ needs.prepare.outputs.rootfs_fp }}
      OUT_DIR: /builder/output
      CCACHE_DIR: /builder/openwrt/.ccache
      GH_REPO: ${{ github.repository }}
      # No GH_TOKEN here: this job runs diy-part*.sh (possibly from a config_profile). The token is
      # passed only to the steps below that call `gh`, and the checkout does not persist credentials.
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@
        with:
          persist-credentials: false

      - name: Apply config profile
        if: ${{ inputs.config_profile != '' }}
        uses: ./.github/actions/apply-profile
        with:
          kernel_mode: ${{ inputs.kernel_mode }}

      - name: Prepare runner
        uses: ./.github/actions/prepare-runner
        with:
          kind: openwrt

      - name: Clone OpenWrt [ ${{ needs.prepare.outputs.ref }} ]
        id: clone
        run: bash scripts/openwrt-build.sh clone

      - name: Load custom feeds and sources
        run: bash scripts/openwrt-build.sh feeds-pre

      - name: Update and install feeds
        run: bash scripts/openwrt-build.sh feeds

      - name: Overlay files and uci-defaults
        run: bash scripts/openwrt-build.sh overlay

      - name: Compose configuration
        run: bash scripts/openwrt-build.sh config

      - name: Resolve configuration (make defconfig) and verify packages
        run: bash scripts/openwrt-build.sh defconfig

      - name: Check-only mode stops here
        if: ${{ inputs.check_only }}
        run: |
          echo "check_only: konfigurasi OpenWrt valid. Compile dilewati." | tee -a "${GITHUB_STEP_SUMMARY}"

      - name: Download package sources
        if: ${{ !inputs.check_only }}
        run: bash scripts/openwrt-build.sh download

      # Rolling ccache (unique key per run, newest match restored): a plain actions/cache is not saved when
      # the job fails, so a rootfs that fails at the very end of a 2-3 hour compile would start from zero again.
      - name: Restore ccache
        if: ${{ !inputs.check_only }}
        uses: @@ACTION_CACHE_RESTORE@@
        with:
          path: /builder/openwrt/.ccache
          key: openwrt-${{ needs.prepare.outputs.ref }}-${{ steps.clone.outputs.commit }}-${{ github.run_id }}-${{ github.run_attempt }}
          restore-keys: |
            openwrt-${{ needs.prepare.outputs.ref }}-${{ steps.clone.outputs.commit }}-
            openwrt-${{ needs.prepare.outputs.ref }}-

      - name: Compile the OpenWrt rootfs
        id: compile
        if: ${{ !inputs.check_only }}
        run: bash scripts/openwrt-build.sh compile

      - name: Diagnose the failed compile
        if: ${{ always() && steps.compile.conclusion == 'failure' }}
        run: bash scripts/openwrt-build.sh diagnose

      - name: Save ccache
        id: ccache_save
        if: ${{ always() && !inputs.check_only && steps.compile.conclusion != 'skipped' }}
        uses: @@ACTION_CACHE_SAVE@@
        with:
          path: /builder/openwrt/.ccache
          key: openwrt-${{ needs.prepare.outputs.ref }}-${{ steps.clone.outputs.commit }}-${{ github.run_id }}-${{ github.run_attempt }}

      # Keep only the newest ccache entry for this OpenWrt ref (Actions cache quota: 10 GB per repository).
      - name: Prune older ccache entries
        if: ${{ always() && steps.ccache_save.conclusion == 'success' }}
        continue-on-error: true
        env:
          GH_TOKEN: ${{ github.token }}
          PREFIX: openwrt-${{ needs.prepare.outputs.ref }}-
        run: |
          ids="$(gh cache list --key "${PREFIX}" --limit 100 --json id,createdAt \
              --jq 'sort_by(.createdAt) | reverse | .[1:] | .[].id')" || { echo "::warning::cannot list caches (permission actions: write?)"; exit 0; }
          for id in ${ids}; do
              gh cache delete "${id}" >/dev/null 2>&1 && echo "Removed older ccache entry ${id}" || true
          done

      - name: Collect rootfs, config and package manifest
        if: ${{ !inputs.check_only }}
        run: bash scripts/openwrt-build.sh collect

      - name: Store the rootfs in the cache Release
        uses: @@OPHUB_UPLOAD_ACTION@@
        if: ${{ !inputs.check_only }}
        with:
          tag: rootfs_cache
          artifacts: /builder/output/*
          allow_updates: false # true would reset the release notes and prerelease flag (created in "prepare")
          prerelease: true
          remove_artifacts: false
          replaces_artifacts: true
          make_latest: false
          gh_token: ${{ secrets.GITHUB_TOKEN }}

      - name: Keep only the newest rootfs builds in the cache
        if: ${{ !inputs.check_only }}
        env:
          GH_TOKEN: ${{ github.token }}
        run: python3 scripts/rootfs_cache.py prune --keep 5

  #----------------------------------------------------------------------------
  package:
    needs: [prepare, kernel, rootfs]
    if: ${{ !cancelled() && !inputs.check_only && needs.prepare.result == 'success' && (needs.rootfs.result == 'success' || needs.rootfs.result == 'skipped') && (needs.kernel.result == 'success' || needs.kernel.result == 'skipped') }}
    runs-on: @@RUNS_ON_OPENWRT@@
    permissions:
      contents: write
    strategy:
      fail-fast: false
      matrix: ${{ fromJSON(needs.prepare.outputs.board_matrix) }}
    name: package-${{ matrix.chunk }} (${{ matrix.count }} boards) · rootfs ${{ needs.prepare.outputs.rootfs_fp }}
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

      - name: Apply config profile
        if: ${{ inputs.config_profile != '' }}
        uses: ./.github/actions/apply-profile
        with:
          kernel_mode: ${{ inputs.kernel_mode }}

      - name: Prepare runner
        uses: ./.github/actions/prepare-runner
        with:
          kind: openwrt

      - name: Download rootfs (from the cache Release)
        env:
          GH_TOKEN: ${{ github.token }}
          GH_REPO: ${{ github.repository }}
          FP: ${{ needs.prepare.outputs.rootfs_fp }}
        run: |
          sudo mkdir -p /builder/artifacts/rootfs && sudo chown -R runner:runner /builder
          rm -rf artifacts && ln -sfn /builder/artifacts artifacts
          gh release download rootfs_cache --pattern "${FP}-rootfs.tar.gz" --dir artifacts/rootfs
          mv "artifacts/rootfs/${FP}-rootfs.tar.gz" artifacts/rootfs/openwrt-armsr-armv8-generic-rootfs.tar.gz
          ls -lh artifacts/rootfs

      - name: Download custom kernels
        if: ${{ inputs.kernel_mode == 'compile' }}
        uses: @@ACTION_DOWNLOAD_ARTIFACT@@
        with:
          pattern: kernel-*
          merge-multiple: true
          path: /builder/artifacts/kernel

      - name: Stage kernels and image overlay
        id: stage
        env:
          GH_TOKEN: ${{ github.token }}
          KERNEL_MODE: ${{ inputs.kernel_mode }}
          KERNEL_USAGE: ${{ inputs.kernel_usage }}
          OPENWRT_KERNEL: ${{ inputs.openwrt_kernel }}
        run: |
          set -euo pipefail
          ACTION_DIR="/home/runner/work/_actions/@@OPHUB_OPENWRT_ACTION_PATH@@"
          [[ -d "${ACTION_DIR}" ]] || { echo "::error::OPHUB action directory not found: ${ACTION_DIR}"; exit 1; }

          # Simpan direktori kerja besar di /builder (partisi / hanya tersisa ~4 GB).
          sudo mkdir -p /builder/openwrt /builder/kernel-stage /builder/image-files && sudo chown -R runner:runner /builder
          mkdir -p "${ACTION_DIR}/make-openwrt"
          rm -rf "${ACTION_DIR}/openwrt" "${ACTION_DIR}/make-openwrt/kernel"
          ln -sfn /builder/openwrt "${ACTION_DIR}/openwrt"
          ln -sfn /builder/kernel-stage "${ACTION_DIR}/make-openwrt/kernel"

          kernel_list="${OPENWRT_KERNEL}"
          auto="true"
          overlay="/builder/image-files"
          rm -rf "${overlay}" && mkdir -p "${overlay}"
          [[ -d config/image-files ]] && cp -a config/image-files/. "${overlay}/"
          find "${overlay}" -type f \( -name 'README*' -o -name '.gitkeep' \) -delete

          if [[ "${KERNEL_MODE}" == "compile" ]]; then
            dest="${ACTION_DIR}/make-openwrt/kernel/${KERNEL_USAGE}"
            mkdir -p "${dest}"
            shopt -s nullglob
            versions=()
            for f in artifacts/kernel/*.tar.gz; do
              [[ "$(basename "${f}")" == deb-* ]] && continue
              tar -xzf "${f}" -C "${dest}"
            done
            for d in "${dest}"/*/; do
              v="$(basename "${d}")"
              [[ "${v}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "::error::Unexpected kernel directory name '${v}' (custom kernel_source branches are not supported by the image workflow)."; exit 1; }
              versions+=("${v}")
            done
            [[ ${#versions[@]} -gt 0 ]] || { echo "::error::No custom kernel was staged."; exit 1; }
            kernel_list="$(printf '%s\n' "${versions[@]}" | sort -V | paste -sd_ -)"
            auto="false"

            mkdir -p "${overlay}/etc/modules.d"
            for manifest in artifacts/kernel/*.ext-modules.txt; do # nullglob: no manifest = no loop
              while IFS='|' read -r kname name autoload mods; do
                [[ "${autoload}" == "yes" && -n "${mods}" ]] || continue
                echo "${mods}" | tr ',' '\n' >> "${overlay}/etc/modules.d/80-ext-${name}"
              done < "${manifest}"
            done
          elif [[ "${KERNEL_MODE}" == "release" ]]; then
            mkdir -p artifacts/kernel-meta "${overlay}/etc/modules.d"
            gh release download "kernel_${KERNEL_USAGE}" --repo "${GITHUB_REPOSITORY}" \
              --pattern "*.ext-modules.txt" --dir artifacts/kernel-meta >/dev/null 2>&1 || true
            IFS='_' read -ra req_series <<< "${OPENWRT_KERNEL}"
            for s in "${req_series[@]}"; do
              sp="${s%.y}"
              latest_meta="$(ls -1 artifacts/kernel-meta/"${sp}".*.ext-modules.txt 2>/dev/null | sort -V | tail -n 1 || true)"
              [[ -f "${latest_meta}" ]] || continue
              while IFS='|' read -r kname name autoload mods; do
                [[ "${autoload}" == "yes" && -n "${mods}" ]] || continue
                echo "${mods}" | tr ',' '\n' >> "${overlay}/etc/modules.d/80-ext-${name}"
              done < "${latest_meta}"
            done
          fi

          for f in "${overlay}"/etc/modules.d/80-ext-*; do
            [[ -f "${f}" ]] && sort -u -o "${f}" "${f}"
          done
          ls -l "${overlay}/etc/modules.d" 2>/dev/null || true

          echo "kernel_list=${kernel_list}" >> "${GITHUB_OUTPUT}"
          echo "auto_kernel=${auto}" >> "${GITHUB_OUTPUT}"
          echo "overlay=${overlay}" >> "${GITHUB_OUTPUT}"
          echo "Kernels used for packaging: ${kernel_list} (auto=${auto})"

      - name: Package OpenWrt for target boards
        id: pack
        uses: @@OPHUB_OPENWRT_ACTION@@
        with:
          openwrt_path: ${{ github.workspace }}/artifacts/rootfs/*rootfs.tar.gz
          openwrt_ip: ${{ inputs.openwrt_ip }}
          openwrt_size: ${{ inputs.openwrt_size }}
          openwrt_board: ${{ matrix.boards }}
          openwrt_kernel: ${{ steps.stage.outputs.kernel_list }}
          auto_kernel: ${{ steps.stage.outputs.auto_kernel }}
          kernel_repo: ${{ needs.prepare.outputs.kernel_repo_slug }}
          kernel_usage: ${{ inputs.kernel_usage }}
          builder_name: ${{ needs.prepare.outputs.builder }}
          openwrt_files: ${{ steps.stage.outputs.overlay }}

      - name: Drop the rootfs copy from the image list
        if: ${{ env.PACKAGED_STATUS == 'success' }}
        run: sudo rm -f "${PACKAGED_OUTPUTPATH}"/*rootfs.tar.gz || true

      - name: Upload packaged OpenWrt to Release
        uses: @@OPHUB_UPLOAD_ACTION@@
        if: ${{ env.PACKAGED_STATUS == 'success' && !cancelled() }}
        with:
          tag: ${{ needs.prepare.outputs.build_tag }}
          artifacts: ${{ env.PACKAGED_OUTPUTPATH }}/*
          allow_updates: false # the notes are written once, in "finalize"
          remove_artifacts: false
          replaces_artifacts: true
          make_latest: false
          gh_token: ${{ secrets.GITHUB_TOKEN }}

  #----------------------------------------------------------------------------
  finalize:
    needs: [prepare, package]
    if: ${{ !cancelled() && !inputs.check_only && needs.package.result != 'skipped' }}
    runs-on: @@RUNS_ON_OPENWRT@@
    permissions:
      contents: write
      actions: write # delete the config-profile artifact
    steps:
      - name: Write release notes
        env:
          GH_TOKEN: ${{ github.token }}
          GH_REPO: ${{ github.repository }}
          BUILD_TAG: ${{ needs.prepare.outputs.build_tag }}
          OWRT_REF: ${{ needs.prepare.outputs.ref }}
          OWRT_SHA: ${{ needs.prepare.outputs.sha }}
          KERNEL_MODE: ${{ inputs.kernel_mode }}
          SIGNATURE: ${{ needs.prepare.outputs.builder }}
          PROFILE_URL: ${{ inputs.config_profile }}
          PROFILE_MODE: ${{ needs.prepare.outputs.profile_mode }}
          PROFILE_COMMIT: ${{ needs.prepare.outputs.profile_commit }}
          KERNELS: ${{ inputs.openwrt_kernel }}
          BOARD_COUNT: ${{ needs.prepare.outputs.board_count }}
          IP: ${{ inputs.openwrt_ip }}
          RESULT: ${{ needs.package.result }}
          FP: ${{ needs.prepare.outputs.rootfs_fp }}
          CACHED: ${{ needs.prepare.outputs.rootfs_cached }}
          COMMITS: ${{ needs.prepare.outputs.ophub_commits }}
        run: |
          sig="banner image \`${SIGNATURE}\`"
          [[ "${KERNEL_MODE}" == "compile" ]] && sig="kernel \`-${SIGNATURE}\`, ${sig}"
          profile=""
          [[ -n "${PROFILE_URL}" ]] && profile="- Config profile: \`${PROFILE_URL}\` (MODE=${PROFILE_MODE}, commit \`${PROFILE_COMMIT:0:12}\`)"
          rootfs="dibangun pada run ini"
          [[ "${CACHED}" == "true" ]] && rootfs="dipakai ulang dari cache"
          cat > notes.md <<EOF
          ### Informasi image OpenWrt
          - OpenWrt: \`${OWRT_REF}\` (commit \`${OWRT_SHA:0:12}\`), sumber stable resmi, dipaketkan dengan rantai OPHUB
          - Rootfs: ${rootfs} (sidik jari \`${FP}\`; config & daftar paket ada di Release \`rootfs_cache\`)
          - Mode kernel: \`${KERNEL_MODE}\`; seri: \`${KERNELS}\`
          - Signature: ${sig}
          ${profile}
          - Board pada build ini: ${BOARD_COUNT} (hasil package: ${RESULT})
          - IP bawaan: \`${IP}\`, user: \`root\`, password: \`password\`
          - Commit OPHUB yang dipakai: ${COMMITS}
          ### Pasang ke eMMC
          - Login OpenWrt -> \`System\` -> \`Amlogic Service\` -> \`Install OpenWrt\`
          ### Berkas
          - \`*.img.gz\`: image sistem per board
          EOF
          sed -i '/^$/d' notes.md
          # "latest" is what the online updater (luci-app-amlogic) follows: only a release that holds images
          images="$(gh release view "${BUILD_TAG}" --json assets --jq '[.assets[].name | select(endswith(".img.gz"))] | length' || echo 0)"
          if [[ "${images:-0}" -gt 0 ]]; then
            gh release edit "${BUILD_TAG}" --notes-file notes.md --latest || true
          else
            gh release edit "${BUILD_TAG}" --notes-file notes.md || true
          fi

      # Packaging succeeded: the snapshot is no longer needed, delete it now instead of waiting for the
      # 1-day retention. After a failure it stays, so "Re-run failed jobs" can still use it.
      - name: Delete the config-profile snapshot
        if: ${{ inputs.config_profile != '' && needs.package.result == 'success' }}
        continue-on-error: true
        env:
          GH_TOKEN: ${{ github.token }}
          GH_REPO: ${{ github.repository }}
        run: |
          ids="$(gh api "repos/${GH_REPO}/actions/runs/${GITHUB_RUN_ID}/artifacts?name=config-profile" --jq '.artifacts[].id')" || ids=""
          for id in ${ids}; do
            gh api -X DELETE "repos/${GH_REPO}/actions/artifacts/${id}" && echo "Deleted artifact config-profile (${id})"
          done
''',
    '.github/workflows/compile-kernel.yml': r'''#==============================================================================
# Compile kernel (custom)  - rantai build kernel OPHUB + kustomisasi
#
# Kategori input (lihat docs/INPUTS.md):
#   [DASAR]  apa yang dibuat (termasuk signature & config_profile)
#   [KUSTOM-KERNEL] modul, patch, config      [LANJUT] pengaturan lanjutan (biarkan default)
#
# Alur: setup -> (check | build) -> cleanup
# Mode check_only berhenti sebelum compile dan hanya memvalidasi modul/patch/config.
#
# config_profile (opsional): 1 URL repo Git berisi kustomisasi (struktur sama dengan config/).
# Job setup mengkloningnya SEKALI dan menyimpannya sebagai artifact "config-profile"
# (retensi 1 hari); job check/build hanya mengunduhnya; job cleanup menghapusnya bila build sukses.
# Panduan: docs/CONFIG-PROFILE.md
#
# Dibuat oleh tools/sync_ophub.py dari workflow OPHUB. Kustomisasi permanen: config/kernel/.
#==============================================================================
name: Compile kernel (custom)

# Judul run: seri kernel, signature, tujuan Release (+profil bila config_profile diisi).
run-name: "${{ inputs.check_only && '[CEK] ' || '' }}Kernel ${{ inputs.kernel_version }} · ${{ startsWith(inputs.signature, '-') && inputs.signature || format('-{0}', inputs.signature || 'custom') }} · kernel_${{ inputs.kernel_usage }}${{ !inputs.upload_release && ' · artifact saja' || '' }}${{ inputs.config_profile != '' && ' · +profil' || '' }}"

on:
  workflow_dispatch:
    inputs:
      #---------------------------------------------------------------- [DASAR]
      check_only:
        description: "[DASAR] CEK SAJA (dry-run): validasi input, sumber modul, patch & config kernel, lalu berhenti. Tanpa compile/upload/Release."
        required: false
        default: false
        type: boolean
      kernel_version:
        description: "[DASAR] Seri kernel yang dibangun (all = semua seri, satu job per seri)."
        required: false
        default: "@@DEFAULT_KERNEL_VERSION@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_VERSION@@
      kernel_usage:
        description: "[DASAR] Keluarga tag Release tujuan (kernel_<usage>). Biarkan stable kecuali Anda tahu perlunya."
        required: false
        default: "@@DEFAULT_KERNEL_USAGE@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_USAGE@@
      upload_release:
        description: "[DASAR] Unggah hasil ke Release kernel_<usage> repo ini (selain artifact workflow)."
        required: false
        default: true
        type: boolean
      signature:
        description: "[DASAR] Signature kernel TANPA awalan '-': uname -r jadi 6.12.x-<isi> (sama dengan input signature di workflow Build OpenWrt). Huruf/angka/. _ -, maks 40."
        required: false
        default: "custom"
        type: string
      config_profile:
        description: "[DASAR] (Opsional) Profil konfigurasi eksternal: https://github.com/USER/REPO[@branch_or_tag][:subdir]. Hanya folder kernel/ yang berpengaruh. Panduan: docs/CONFIG-PROFILE.md"
        required: false
        default: ""
        type: string
      #---------------------------------------------------------------- [KUSTOM-KERNEL]
      kernel_modules_extra:
        description: "[KUSTOM-KERNEL] Modul eksternal 'nama|git-url|ref|subdir|make-args|autoload|patches|kernel' dipisah ';'. Panduan: docs/EXTERNAL-MODULES.md"
        required: false
        default: ""
        type: string
      kernel_modules_remove:
        description: "[KUSTOM-KERNEL] Modul bawaan yang dihapus (nama atau glob, dipisah spasi/koma)."
        required: false
        default: ""
        type: string
      kernel_config_extra:
        description: "[KUSTOM-KERNEL] Ubah .config kernel, mis. CONFIG_FOO=m; -CONFIG_BAR"
        required: false
        default: ""
        type: string
      module_failure:
        description: "[KUSTOM-KERNEL] stop = satu modul eksternal gagal -> job gagal | skip = modul itu dilewati & dilaporkan, kernel tetap jadi"
        required: false
        default: "stop"
        type: choice
        options:
          - stop
          - skip
      #---------------------------------------------------------------- [LANJUT]
      kernel_source:
        description: "[LANJUT] Sumber kernel (pemilik repo linux-X.Y.y)."
        required: false
        default: "@@DEFAULT_KERNEL_SOURCE@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_SOURCE@@
      kernel_toolchain:
        description: "[LANJUT] Toolchain kompilasi."
        required: false
        default: "@@DEFAULT_KERNEL_TOOLCHAIN@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_TOOLCHAIN@@
      kernel_package:
        description: "[LANJUT] Paket yang dikompilasi (all = lengkap; dtbs = hanya device tree, tanpa modul)."
        required: false
        default: "@@DEFAULT_KERNEL_PACKAGE@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_PACKAGE@@
      config_flavor:
        description: "[LANJUT] Flavor config kernel OPHUB (stable / rk3588 / rk35xx / h6 ...)."
        required: false
        default: "@@DEFAULT_CONFIG_FLAVOR@@"
        type: string
      docker_image:
        description: "[LANJUT] Image Docker Armbian untuk kompilasi."
        required: false
        default: "@@DEFAULT_DOCKER_IMAGE@@"
        type: choice
        options:
          @@OPTIONS_DOCKER_IMAGE@@
      kernel_auto:
        description: "[LANJUT] Pakai sub-versi terbaru dari seri yang dipilih."
        required: false
        default: true
        type: boolean
      delete_source:
        description: "[LANJUT] Hapus source setelah kompilasi (hemat disk). Dimatikan otomatis bila ada modul eksternal."
        required: false
        default: true
        type: boolean
      ccache_clear:
        description: "[LANJUT] Kosongkan cache ccache sebelum kompilasi."
        required: false
        default: false
        type: boolean

env:
  TZ: Etc/UTC

jobs:
  setup:
    runs-on: @@RUNS_ON_OPENWRT@@
    if: ${{ github.event.repository.owner.id == github.event.sender.id }}
    env:
      GH_TOKEN: ${{ github.token }}
    outputs:
      matrix: ${{ steps.check.outputs.matrix }}
      sign: ${{ steps.check.outputs.sign }}
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@
        with:
          persist-credentials: false

      - name: Validate inputs
        id: check
        env:
          IN_CHECK_ONLY: ${{ inputs.check_only }}
          IN_KERNEL_VERSION: ${{ inputs.kernel_version }}
          IN_KERNEL_USAGE: ${{ inputs.kernel_usage }}
          IN_SIGNATURE: ${{ inputs.signature }}
          IN_CONFIG_PROFILE: ${{ inputs.config_profile }}
          IN_KERNEL_MODULES_EXTRA: ${{ inputs.kernel_modules_extra }}
          IN_KERNEL_MODULES_REMOVE: ${{ inputs.kernel_modules_remove }}
          IN_KERNEL_PACKAGE: ${{ inputs.kernel_package }}
          ALL_KERNEL_VERSIONS: "@@KERNEL_VERSIONS_ALL@@"
        run: python3 scripts/check_inputs.py kernel

      # The profile repository is cloned exactly once, here. check/build download this snapshot.
      - name: Snapshot config profile (clone once)
        id: profile
        if: ${{ inputs.config_profile != '' }}
        env:
          PROFILE_URL: ${{ inputs.config_profile }}
        run: python3 scripts/config_profile.py fetch --url "${PROFILE_URL}" --out "${RUNNER_TEMP}/config-profile.tar.gz"

      - name: Upload config profile snapshot (1 day)
        if: ${{ inputs.config_profile != '' }}
        uses: @@ACTION_UPLOAD_ARTIFACT@@
        with:
          name: config-profile
          path: ${{ runner.temp }}/config-profile.tar.gz
          retention-days: 1
          overwrite: true
          if-no-files-found: error

      # Applied here too only to fail fast on a broken profile (conflicts, bad scripts).
      - name: Validate config profile
        if: ${{ inputs.config_profile != '' }}
        run: |
          python3 scripts/config_profile.py apply --archive "${RUNNER_TEMP}/config-profile.tar.gz" \
            --workspace "${GITHUB_WORKSPACE}" --kernel-mode compile

      - name: Run description (job summary + annotation)
        env:
          IN_CHECK_ONLY: ${{ inputs.check_only }}
          IN_KERNEL_VERSION: ${{ inputs.kernel_version }}
          IN_KERNEL_USAGE: ${{ inputs.kernel_usage }}
          IN_UPLOAD_RELEASE: ${{ inputs.upload_release }}
          IN_SIGNATURE: ${{ inputs.signature }}
          IN_CONFIG_PROFILE: ${{ inputs.config_profile }}
          IN_KERNEL_MODULES_EXTRA: ${{ inputs.kernel_modules_extra }}
          IN_KERNEL_MODULES_REMOVE: ${{ inputs.kernel_modules_remove }}
          IN_KERNEL_CONFIG_EXTRA: ${{ inputs.kernel_config_extra }}
          IN_MODULE_FAILURE: ${{ inputs.module_failure }}
          IN_KERNEL_SOURCE: ${{ inputs.kernel_source }}
          IN_KERNEL_TOOLCHAIN: ${{ inputs.kernel_toolchain }}
          IN_KERNEL_PACKAGE: ${{ inputs.kernel_package }}
          IN_CONFIG_FLAVOR: ${{ inputs.config_flavor }}
          IN_DOCKER_IMAGE: ${{ inputs.docker_image }}
          PLAN_SIGNATURE: ${{ steps.check.outputs.sign }}
          PROFILE_MODE: ${{ steps.profile.outputs.mode }}
          PROFILE_COMMIT: ${{ steps.profile.outputs.commit }}
          PROFILE_ITEMS: ${{ steps.profile.outputs.items }}
        run: python3 scripts/run_summary.py kernel

      - name: Record OPHUB commits
        run: |
          # shellcheck disable=SC1091
          source scripts/ophub-upstream.env
          python3 scripts/ophub_commits.py @@OPHUB_ARMBIAN_REPO@@ @@OPHUB_UPLOAD_REPO@@ \
            --extra-url "${KCFG_REPO}@${KCFG_BRANCH}"

  check:
    needs: setup
    if: ${{ inputs.check_only }}
    runs-on: @@RUNS_ON_OPENWRT@@
    strategy:
      fail-fast: false
      matrix: ${{ fromJSON(needs.setup.outputs.matrix) }}
    name: check-${{ matrix.kernel_version }}
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

      - name: Apply config profile
        if: ${{ inputs.config_profile != '' }}
        uses: ./.github/actions/apply-profile

      - name: Check modules, patches and kernel config (no compile)
        env:
          WORKSPACE: ${{ github.workspace }}
          BUILD_ROOT: ${{ runner.temp }}/kcheck
          KERNEL_SERIES: ${{ matrix.kernel_version }}
          KERNEL_MODULES_EXTRA: ${{ inputs.kernel_modules_extra }}
          KERNEL_MODULES_REMOVE: ${{ inputs.kernel_modules_remove }}
          KERNEL_CONFIG_EXTRA: ${{ inputs.kernel_config_extra }}
          CONFIG_FLAVOR: ${{ inputs.config_flavor }}
          MODULE_FAILURE: ${{ inputs.module_failure }}
          KERNEL_PACKAGE: ${{ inputs.kernel_package }}
          DELETE_SOURCE: "true"
        run: |
          bash scripts/kernel_prepare.sh
          { echo "### Cek kernel ${KERNEL_SERIES}: modul, patch & config OK (lihat log untuk detail)";
            [[ -s "${BUILD_ROOT}/compile-kernel/ext/failed.txt" ]] && sed 's/^/- DILEWATI: /' "${BUILD_ROOT}/compile-kernel/ext/failed.txt"; } >> "${GITHUB_STEP_SUMMARY}" || true

  build:
    needs: setup
    if: ${{ !inputs.check_only }}
    runs-on: @@RUNS_ON_KERNEL@@
    timeout-minutes: 350
    permissions:
      contents: write
      actions: write # prune older ccache entries (gh cache delete)

    strategy:
      fail-fast: false
      matrix: ${{ fromJSON(needs.setup.outputs.matrix) }}

    name: compile-kernel-${{ matrix.kernel_version }}

    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

      - name: Apply config profile
        if: ${{ inputs.config_profile != '' }}
        uses: ./.github/actions/apply-profile

      - name: Prepare runner
        uses: ./.github/actions/prepare-runner
        with:
          kind: kernel

      - name: Compile and customise the kernel [ ${{ matrix.kernel_version }} ]
        id: kernel
        uses: ./.github/actions/kernel-build
        with:
          kernel_version: ${{ matrix.kernel_version }}
          kernel_source: ${{ inputs.kernel_source }}
          kernel_auto: ${{ inputs.kernel_auto }}
          delete_source: ${{ inputs.delete_source }}
          kernel_package: ${{ inputs.kernel_package }}
          kernel_toolchain: ${{ inputs.kernel_toolchain }}
          ccache_clear: ${{ inputs.ccache_clear }}
          docker_image: ${{ inputs.docker_image }}
          kernel_sign: ${{ needs.setup.outputs.sign }}
          config_flavor: ${{ inputs.config_flavor }}
          kernel_config_extra: ${{ inputs.kernel_config_extra }}
          kernel_modules_extra: ${{ inputs.kernel_modules_extra }}
          kernel_modules_remove: ${{ inputs.kernel_modules_remove }}
          module_failure: ${{ inputs.module_failure }}
          github_token: ${{ secrets.GITHUB_TOKEN }}

      - name: Upload kernel as workflow artifact
        uses: @@ACTION_UPLOAD_ARTIFACT@@
        with:
          name: kernel-${{ matrix.kernel_version }}
          path: |
            ${{ steps.kernel.outputs.output_path }}/*.tar.gz
            ${{ steps.kernel.outputs.output_path }}/*.ext-modules.txt
          retention-days: 7
          if-no-files-found: error
          overwrite: true # "Re-run failed jobs" uploads the same name again

      - name: Prepare release
        if: ${{ inputs.upload_release }}
        env:
          GH_TOKEN: ${{ github.token }}
          GH_REPO: ${{ github.repository }}
          TAG: kernel_${{ inputs.kernel_usage }}
        run: |
          # Create the release once (matrix jobs run in parallel); ignore "already exists".
          gh release view "${TAG}" >/dev/null 2>&1 ||
            gh release create "${TAG}" --title "${TAG}" --target "${GITHUB_SHA}" \
              --notes "Custom kernels built with OPHUB scripts." || true

      - name: Upload kernel to Release
        uses: @@OPHUB_UPLOAD_ACTION@@
        if: ${{ inputs.upload_release && success() }}
        with:
          tag: kernel_${{ inputs.kernel_usage }}
          artifacts: ${{ steps.kernel.outputs.output_path }}/*.tar.gz
          allow_updates: false # keep the release notes written in "Prepare release"
          remove_artifacts: false
          replaces_artifacts: true
          make_latest: false
          gh_token: ${{ secrets.GITHUB_TOKEN }}

      - name: Upload external module manifest to Release
        if: ${{ inputs.upload_release && success() }}
        env:
          GH_TOKEN: ${{ github.token }}
          GH_REPO: ${{ github.repository }}
          TAG: kernel_${{ inputs.kernel_usage }}
          OUT: ${{ steps.kernel.outputs.output_path }}
        run: |
          shopt -s nullglob
          files=()
          for tarball in "${OUT}"/*.tar.gz; do
            version="$(basename "${tarball}" .tar.gz)"
            [[ "${version}" == deb-* ]] && continue
            if [[ -s "${OUT}/${version}.ext-modules.txt" ]]; then
              files+=("${OUT}/${version}.ext-modules.txt")
            else
              # this build has no external modules: drop the manifest of an older build of the same version
              gh release delete-asset "${TAG}" "${version}.ext-modules.txt" --yes >/dev/null 2>&1 || true
            fi
          done
          [[ ${#files[@]} -gt 0 ]] && gh release upload "${TAG}" "${files[@]}" --clobber || true

  # Build succeeded: delete the config-profile snapshot now instead of waiting for the 1-day retention.
  # After a failure it stays, so "Re-run failed jobs" can still use it.
  cleanup:
    needs: build
    if: ${{ inputs.config_profile != '' && needs.build.result == 'success' }}
    runs-on: @@RUNS_ON_OPENWRT@@
    permissions:
      actions: write # delete the config-profile artifact
    steps:
      - name: Delete the config-profile snapshot
        continue-on-error: true
        env:
          GH_TOKEN: ${{ github.token }}
          GH_REPO: ${{ github.repository }}
        run: |
          ids="$(gh api "repos/${GH_REPO}/actions/runs/${GITHUB_RUN_ID}/artifacts?name=config-profile" --jq '.artifacts[].id')" || ids=""
          for id in ${ids}; do
            gh api -X DELETE "repos/${GH_REPO}/actions/artifacts/${id}" && echo "Deleted artifact config-profile (${id})"
          done
''',
    '.gitignore': r'''__pycache__/
*.pyc
.kernel-config/
.ophub-openwrt/
output/
artifacts/
*.zip
''',
    'VERSION': r'''2.0.0
''',
    'CHANGELOG.md': r'''# Changelog

Format versi mengikuti [Semantic Versioning (SemVer)](https://semver.org/): `MAJOR.MINOR.PATCH`
- **MAJOR** (`X.0.0`): perubahan arsitektur besar atau breaking change pada struktur config/workflow.
- **MINOR** (`1.X.0`): penambahan fitur baru, dukungan workflow baru, atau peningkatan kompatibilitas tanpa mematahkan config lama.
- **PATCH** (`1.0.X`): perbaikan bug, penyesuaian minor skrip/dokumentasi, atau perbaikan kegagalan build.

## [2.0.0]
### Perubahan yang mematahkan (breaking)
- **Input `kernel_sign` dan `builder_name` dihapus** dari workflow *Build OpenWrt stable system image*; diganti satu input `signature` (kategori `[DASAR]`, **tanpa awalan `-`**, bawaan `custom`). Nilainya menjadi signature kernel (`-<signature>`, `uname -r` `6.12.x-<signature>`) **dan** nama pembuat pada banner image. Di workflow *Compile kernel (custom)* `kernel_sign` juga diganti `signature`. Pemanggilan `workflow_dispatch` lewat API/CLI yang masih mengirim input lama ditolak GitHub; ganti `kernel_sign=-nama` dengan `signature=nama`. Jumlah input workflow image tetap 23 (batas 25).

### Ditambahkan
- **`config_profile`: profil konfigurasi dari repo Git eksternal** (`https://github.com/USER/REPO[@branch_or_tag][:subdir]`) di *Build OpenWrt* dan *Compile kernel*, tanpa menyentuh `config/` di repo ini. Struktur meniru `config/` (`profile.env`, `openwrt/`, `image-files/`, `kernel/`). `MODE=append` (bawaan): file teks digabung, folder di-merge, `diy-part*.sh` disimpan terpisah sebagai `diy-part*.extra.sh` dan dijalankan setelah skrip bawaan (aman dari `set -e` / `exit 0`); `MODE=replace`: file/folder profil menggantikan pasangannya. Skrip di `etc/uci-defaults/*` otomatis `+x`. Panduan: `docs/CONFIG-PROFILE.md`. Skrip baru `scripts/config_profile.py` (`fetch` / `apply`), format URL divalidasi di `scripts/check_inputs.py`.
- **Snapshot profil berupa artifact `config-profile` (retensi 1 hari)**: repo profil di-clone **sekali** di `prepare` / `setup`; semua job lain hanya mengunduh dan menerapkan artifact lewat composite action baru `apply-profile` (tidak ada `git clone` ulang), sehingga commit/force-push ke repo profil di tengah build tidak membuat job tidak konsisten. Di `prepare` profil diterapkan **sebelum** sidik jari rootfs dihitung; `diy-part*.extra.sh` ikut sidik jari. Artifact dihapus langsung saat build sukses (step di job `finalize` yang sudah ada; job `cleanup` baru di *Compile kernel*); bila gagal tersisa maksimal 1 hari untuk **Re-run failed jobs**.
- **Judul run (`run-name`) informatif** untuk kedua workflow: versi OpenWrt / seri kernel, board, kernel, signature, `[CEK]` untuk `check_only`, `+profil` bila ada profil. Catatan: `run-name` hanya bisa memakai konteks `github`/`inputs` dan dihitung saat run dibuat, jadi sidik jari rootfs tidak bisa masuk judul; ia tampil di nama job `package-*`, anotasi, *Job summary*, dan catatan Release.
- **Deskripsi run** (`scripts/run_summary.py`): *Job summary* + anotasi berisi OpenWrt, board, kernel, signature, sidik jari rootfs (dipakai ulang / dibangun), isi `extra_*`, `uci_defaults_inline`, `kernel_modules_extra`, `kernel_modules_remove`, `kernel_config_extra`, serta commit/mode/isi config profile; input kosong hanya disebut dalam satu baris.
- **Workflow `delete-older-releases-workflows.yml`** (`ophub/delete-releases-workflows@main`): membersihkan Release/Tag lama dan riwayat workflow runs lama (*Build OpenWrt*, *Compile kernel*, *CI*). `releases_keep_keyword` bawaan `rootfs_cache/kernel_` melindungi cache rootfs dan kernel kustom. Berjalan tiap Minggu 03:00 UTC (nilai bawaan) dan manual.
- **Tes baru** (`tests/test_config_profile.py`, tambahan di `tests/test_openwrt_tools.py`): parser URL, `fetch`/`apply` dengan repo Git lokal (append, replace, ref, subdir, force-push setelah snapshot, symlink, CRLF), sidik jari, validasi input, urutan `diy-part*`, struktur workflow, dan regresi untuk setiap perbaikan di bawah.

### Diperbaiki
- **`make -j1` yang berhasil tetap dianggap gagal (`scripts/openwrt-build.sh`, stage `compile`)**: kode keluar build paralel yang gagal tidak di-reset sebelum ulangan `make -j1 V=s`, sehingga ulangan yang **sukses** tetap mengembalikan gagal dan rootfs berjam-jam terbuang. 
- **Nilai berawalan `-` memecahkan argparse**: `extra_packages=-ppp`, `extra_config=-CONFIG_X`, `kernel_config_extra=-CONFIG_X` (cara hapus yang didokumentasikan) berhenti dengan `expected one argument`. Semua pemanggilan memakai bentuk `--opsi="${NILAI}"` (`openwrt-build.sh`, `kernel_prepare.sh`, `kernel_post.sh`, workflow).
- **Upload ke Release menimpa metadata (`allow_updates: true`)**: `ophub/upload-to-releases` mengirim ulang `body` kosong dan `prerelease=false`, sehingga catatan Release terhapus dan `rootfs_cache` berubah dari prerelease menjadi rilis biasa. Sekarang `allow_updates: false` (Release dibuat di `prepare`); `prepare` juga memulihkan catatan + flag prerelease `rootfs_cache` yang sudah terlanjur berubah.
- **`openwrt_size` lolos validasi tetapi gagal berjam-jam kemudian**: `remake` mensyaratkan rootfs >= 1024 MiB dan menerima `boot/rootfs`. `check_inputs.py` kini memvalidasi sama persis (`512` ditolak di detik pertama, `512/2048` diterima).
- **Branch OpenWrt bergeser antara `prepare` dan `rootfs`**: sidik jari memuat commit lama sementara rootfs membangun commit baru. `rootfs` kini checkout commit yang sama dengan sidik jari (`OWRT_SHA`).
- **Sidik jari rootfs gagal pada symlink (`scripts/rootfs_cache.py`)**: `files/` berisi symlink yang targetnya tidak ada di runner (mis. `etc/localtime`) membuat `os.stat` error; target symlink kini ikut di-hash (symlink folder juga).
- **Artifact bentrok saat re-run**: unggahan artifact `kernel-<seri>`, `ext-module-logs-<seri>` memakai `overwrite: true` agar **Re-run failed jobs** tidak gagal karena nama artifact sudah ada.
- **Manifest modul usang di Release `kernel_<usage>`**: build baru tanpa modul eksternal untuk versi yang sama tidak menghapus `<versi>.ext-modules.txt` lama; kini dihapus.
- **`cat artifacts/kernel/*.ext-modules.txt` tanpa berkas** (dengan `nullglob`) membaca stdin; diganti perulangan.
- **Release ditandai "latest" walau tanpa image**: `--latest` hanya bila Release berisi `*.img.gz` (update online luci-app-amlogic mengikuti Release terbaru).
- **`feed` ganda di `sources.txt` / `extra_sources`**: definisi pertama menang sedangkan entri lain (paket, modul, config) definisi terakhir menang. Kini konsisten (terakhir menang) sehingga profil `append` dapat menimpa feed bawaan.

### Diubah
- **Pengerasan**: job `rootfs` (yang menjalankan `diy-part*.sh`, bisa dari profil) tidak lagi menerima `GH_TOKEN` pada level job (hanya pada step yang memanggil `gh`) dan checkout memakai `persist-credentials: false`.
- Nama job `package-*` memuat sidik jari rootfs; step "Build plan" diganti `scripts/run_summary.py`.
- Generator: token `ACTION_*` baru dipakai `apply-profile`; `BUILDER_VERSION` 2.0.0; file generated baru `.github/actions/apply-profile/action.yml`, `.github/workflows/delete-older-releases-workflows.yml`, `scripts/config_profile.py`, `scripts/run_summary.py`, `docs/CONFIG-PROFILE.md`, `tests/test_config_profile.py`.
- Docs: `INPUTS.md` (input baru, aturan bentrok, judul & deskripsi run), `HOW-IT-WORKS.md`, `EXTERNAL-MODULES.md`, `CONFIG-PROFILE.md` (baru), README.

## [1.1.0]
### Diperbaiki
- **Modul Realtek `rtl8189fs`: `build failed (rc=0, 0 .ko produced)` (`scripts/kernel_modules_build.sh`, `config/kernel/modules.txt`)**: Makefile driver hanya mengisi `CONFIG_RTL8189FS` di cabang yang tidak dijalankan kbuild (`make -C <kernel> M=...`), sehingga kbuild "sukses" tanpa membangun apa pun (hanya `MODPOST`). Builder kini mendeteksi `obj-$(CONFIG_X)` dan menambahkan `CONFIG_X=m` otomatis; bila kbuild tetap tanpa `.ko`, Makefile proyek dijalankan (fallback native). Baris `rtl8189fs` di `modules.txt` kini memuat `CONFIG_RTL8189FS=m` eksplisit.
- **Job rootfs gagal setelah ±2,5 jam karena `kmod-amneziawg` (`config/openwrt/packages.txt`)**: paket `kmod-*` di rootfs dikompilasi untuk kernel OpenWrt stok yang dibuang `remake`, dan versi di feed gagal (`send.c: no previous prototype ... [-Werror=missing-prototypes]`). `kmod-amneziawg` dihapus dari `packages.txt` (tidak dibutuhkan paket lain; modul asli dibangun lewat `modules.txt`).
- **Hasil compile hilang saat job gagal (`kernel-build`, `build-openwrt-image.yml`)**: `actions/cache` tidak menyimpan cache bila job gagal, sehingga kegagalan di akhir (modul eksternal / paket rootfs) mengulang 2-3 jam dari nol. ccache kini dipulihkan dan disimpan terpisah dengan `if: always()` (kunci bergulir per run, entri lama dipangkas).
- **Template `config/**` di `tools/sync_ophub.py` rusak**: semua tanda `#` komentar hilang (mis. `CONFIG_TARGET_armsr=y CONFIG_TARGET_armsr_armv8=y` jadi satu baris), sehingga repo baru hasil generator tidak dapat dibangun. Template dipulihkan dari file `config/` yang benar.
- **Dokumentasi rusak**: blok kode tak tertutup di `README.md` (seluruh sisa halaman tampil sebagai kode) dan blok kode/diagram hilang di `docs/*.md`; semuanya ditulis ulang dengan format benar.
- **`scripts/kernel_post.sh`**: kode keluar build modul kini ditangkap (ringkasan kegagalan selalu ditulis sebelum job gagal); pembacaan versi dari `.config` dibuat benar-benar *best effort* (`|| true`) sesuai komentarnya.

### Ditambahkan
- **Analisis statis Makefile modul** (`scripts/kernel_ext.py`: `scan_kbuild`, `kbuild_hints`, subperintah `hints`): preflight menolak dalam detik folder yang tidak membangun modul (mis. `subdir` salah, dengan saran subdir) dan melaporkan `CONFIG_X=m` otomatis, sebelum compile kernel berjam-jam.
- **Diagnosis kegagalan modul**: saran spesifik (subdir, `CONFIG_X=m`, `@native`, `-Werror`, API kernel, modpost), `results.txt`, log + hint per modul, tabel *Modul kernel eksternal* di Job summary, dan artifact `ext-module-logs-<seri>`.
- **Diagnosis kegagalan rootfs** (`scripts/openwrt_diag.py`, stage `compile`/`diagnose` di `scripts/openwrt-build.sh`): paket yang gagal, error compiler pertama, dan saran di Job summary.
- **Audit `kmod-*` pihak ketiga** (`openwrt_config.py audit-kmod`, dijalankan saat `defconfig`, juga pada `check_only`): peringatan dini untuk `kmod-*` yang diminta eksplisit tetapi tidak dibutuhkan paket lain.
- **Tes dan CI**: `tests/` (kbuild mini yang mereproduksi jebakan `rc=0, 0 .ko`, diagnosis log OpenWrt, audit kmod; `python3 -m unittest discover -s tests`) dan workflow `ci.yml`.

### Diubah
- Izin `actions: write` pada job kernel/rootfs (untuk memangkas cache lama); tanpa izin ini langkah pemangkasan hanya memberi peringatan.
- Generator: token baru `ACTION_CACHE_RESTORE` / `ACTION_CACHE_SAVE` (diturunkan dari `actions/cache@vX`), `BUILDER_VERSION` 1.1.0, file generated baru `tests/**`, `scripts/openwrt_diag.py`, `.github/workflows/ci.yml`.
- Docs: `EXTERNAL-MODULES.md` (cara modul dibangun, pemecahan masalah, contoh yang diperbarui), `HOW-IT-WORKS.md` (ketahanan terhadap kegagalan, pengujian), `INPUTS.md`, README.

## [1.0.0]
### Diperbaiki
- **External kernel module (`scripts/kernel_repack.py`)**: memindahkan `.ko` eksternal dari `extra/` ke `kernel/extra/` di dalam arsip `modules-<kname>.tar.gz` agar lolos validasi `remake` OPHUB (`grep "^d" | wc -l == 1`) dan otomatis di-symlink oleh OPHUB ke `/lib/modules/<kname>/`.
- **Build `@native` (`scripts/kernel_modules_build.sh`)**: menjalankan `make` di dalam subshell `cd` agar variabel `$(PWD)` pada Makefile eksternal (mis. `amneziawg`) menunjuk ke direktori modul, bukan direktori kerja container.
- **Pembersihan pra-kompilasi (`scripts/kernel_modules_build.sh`)**: menghapus sisa artefak build bawaan repo driver (`.o`, `.ko`, `.mod`, `.*.cmd`, dll.) sebelum `make` agar seluruh source dikompilasi ulang terhadap kernel saat ini.
- **Toolchain & log modul eksternal**: menambah `/usr/sbin:/sbin` ke `PATH` untuk `modinfo`, deteksi otomatis `ccache` & `clang`/`gcc`, serta menampilkan 35 baris terakhir `build.log` saat modul gagal dikompilasi.
- **Upload Release & autoload `kernel_mode=release`**: mengubah kondisi upload menjadi `success()`, ikut mengunggah `*.ext-modules.txt` ke Release `kernel_<usage>`, dan membangkitkan `/etc/modules.d/80-ext-*` saat packaging mode `release`.
- **Modul `oaf`**: menambah `KCFLAGS=-Wno-error` pada `config/kernel/modules.txt` untuk mencegah error `-Werror=missing-prototypes` pada GCC 14/15.

### Diubah
- **Khusus OpenWrt 25.12+ (`apk`)**: menghapus `old-stable`, `v24.10.x`, `v23.05.x`, dan `opkg`; memvalidasi `CONFIG_USE_APK=y` serta mengganti `luci-app-apk`/`luci-app-opkg` menjadi `luci-app-package-manager`.
- **Menghapus sisa `recipes`**: seluruh modul eksternal dikelola lewat `config/kernel/modules.txt` / `kernel_modules_extra`.
- **Optimasi GitHub Actions Gratis**: mengarahkan folder `artifacts`, `kernel-stage`, dan `image-files` di job `package` ke `/builder` agar partisi `/` tidak kehabisan ruang; meringkas log `make` OpenWrt (`make -jN || make -j1 V=s`) dan menambah `timeout-minutes: 350` pada job kernel.
- **Versioning**: menambah file `VERSION` dan `CHANGELOG.md` mulai dari `1.0.0`.
''',
    'README.md': r'''# OpenWrt Stable × OPHUB Builder

Bangun **image OpenWrt versi stable resmi 25.12+ berbasis `apk`** (`latest-stable`, `v25.12.6`, `openwrt-25.12`) — **Builder v2.0.0** untuk STB/board Amlogic · Rockchip · Allwinner dengan rantai build **OPHUB**, **tanpa memodifikasi fork OPHUB**. Repo ini hanya berisi workflow, skrip, dan file konfigurasi; semua kode OPHUB dipanggil langsung:

| Komponen OPHUB | Dipakai sebagai |
|---|---|
| `ophub/amlogic-s9xxx-openwrt@main` | packaging rootfs menjadi image per board (`remake`) |
| `ophub/amlogic-s9xxx-armbian@main` | compile kernel (container Docker Armbian) |
| `ophub/upload-to-releases@main` | upload ke GitHub Releases |
| `ophub/luci-app-amlogic` | menu install / update OpenWrt & kernel di STB |

Repo ini **dihasilkan dan disinkronkan** oleh `tools/sync_ophub.py`. Kustomisasi Anda taruh di `config/`.

## Mulai cepat

1. Buat repo GitHub dan upload isi folder ini (publik disarankan: runner lebih kuat dan gratis).
2. *Settings → Actions → General → Workflow permissions* → **Read and write permissions**.
3. Tab **Actions** → pilih workflow → **Run workflow**. Untuk percobaan pertama centang **`check_only`**
   (validasi tanpa compile), lalu jalankan sungguhan dengan satu board (mis. `openwrt_board=s905x3`).

Hasil: image `*.img.gz` di **Releases** (`OpenWrt_openwrt_<seri>_<YYYY.MM>`); kernel kustom di `kernel_<usage>`;
cache rootfs di `rootfs_cache`.

## Workflow

- **Build OpenWrt stable system image**: rootfs OpenWrt stable (25.12+ / `apk`) + kernel → image per board.
  Tiga sumber kernel (`kernel_mode`): **`compile`** (dibangun pada run ini, bisa dengan modul eksternal),
  **`release`** (kernel dari Release repo ini), **`ophub`** (kernel resmi OPHUB). Rootfs identik dipakai ulang otomatis.
- **Compile kernel (custom)**: hanya compile kernel OPHUB dengan signature, modul eksternal, penghapusan modul,
  dan perubahan config kernel.
- **Delete older Releases and workflow runs**: pembersihan berkala Release/Tag dan riwayat run lama
  (`ophub/delete-releases-workflows`); Release `rootfs_cache` dan `kernel_` dilindungi. Tiap Minggu atau manual.
- **CI (tes dan pemeriksaan statis)**: ±1 menit, berjalan otomatis saat skrip/tes berubah (lihat *Pengujian lokal*).

Setiap input diberi tag kategori `[DASAR] [ROOTFS] [KERNEL] [KUSTOM-KERNEL] [IMAGE] [LANJUT]`; arti, kapan
berlaku, dan aturan bentrok ada di **`docs/INPUTS.md`**.

**Satu signature** (`signature`, tanpa awalan `-`) menamai kernel (`uname -r` = `6.12.x-<signature>`) sekaligus banner
image. **Config profile** (`config_profile`): satu URL repo Git (`https://github.com/USER/REPO[@branch_or_tag][:subdir]`)
berisi kustomisasi yang meniru folder `config/`, tanpa menyentuh file default di repo ini (`docs/CONFIG-PROFILE.md`).
Judul tiap run memuat versi, board, kernel, dan signature; deskripsi lengkap (isi `extra_*`, profil, sidik jari rootfs)
ada di *Job summary* dan anotasi halaman run.

## Dokumentasi

| Berkas | Isi |
|---|---|
| `docs/INPUTS.md` | referensi semua input, aturan bentrok, resep run umum, judul & deskripsi run |
| `docs/CONFIG-PROFILE.md` | `config_profile`: format URL, struktur repo profil, `MODE=append`/`replace`, snapshot artifact, keamanan |
| `docs/EXTERNAL-MODULES.md` | modul kernel eksternal, cara modul dibangun, patch + syarat versi, `module_failure`, pemecahan masalah, katalog contoh (OAF, AmneziaWG, RTL8189FS, r8125, Wi-Fi USB Realtek) |
| `docs/HOW-IT-WORKS.md` | alur job, config profile, Release yang dibuat, pakai ulang rootfs, pembersihan berkala, ketahanan terhadap kegagalan, mode cek saja, pencatatan commit OPHUB |
| `docs/boards.txt` | daftar board dan tag kernelnya (dibuat otomatis) |

## Kustomisasi permanen (`config/`)

```text
config/
├─ openwrt/       seed.config · packages.txt · sources.txt · diy-part1.sh · diy-part2.sh
│                 files/ (uci-defaults, dll.)
├─ image-files/   overlay ke image saat packaging (etc/modules.d, modprobe.d, firmware ...)
└─ kernel/        modules.txt · modules-remove.txt · config.fragment
                  patches/ (patch SOURCE KERNEL) · external/ (source modul lokal)
```

Kustomisasi yang sama bisa datang dari repo lain lewat input `config_profile` (lihat `docs/CONFIG-PROFILE.md`).

Tentang file config OpenWrt: config snapshot OPHUB tidak dipakai. `scripts/openwrt_config.py` menyusun `.config`
minimal (target armsr/armv8, rootfs tar.gz, paket pilihan) lalu `make defconfig` melengkapi dependensinya untuk
versi yang dipilih (dan memverifikasi `CONFIG_USE_APK=y`). Paket yang tidak ada di versi itu dilaporkan sebagai
warning (di ringkasan run).

## Pemecahan masalah singkat

| Yang terlihat | Artinya | Tindakan |
|---|---|---|
| `build failed (rc=0, 0 .ko produced)` pada modul eksternal | Makefile driver tidak mendeklarasikan modul untuk kbuild (khas driver Realtek) | Builder kini menambah `CONFIG_<CHIP>=m` otomatis dan mencoba Makefile proyek; tulis juga eksplisit di `make_args` (contoh: `config/kernel/modules.txt`) |
| `ERROR: package/feeds/.../kmod-xxx failed to build` pada job rootfs | `kmod-*` pihak ketiga dikompilasi untuk kernel OpenWrt stok yang dibuang `remake` | Hapus `kmod-xxx` dari `config/openwrt/packages.txt` bila tidak dibutuhkan paket lain (peringatan `audit-kmod` muncul lebih awal) |
| Job gagal setelah berjam-jam | Kegagalan di tahap akhir | Perbaiki, jalankan ulang: ccache disimpan walau job gagal, jadi compile ulang jauh lebih cepat. Baca *Job summary* |

Rincian dan tabel gejala lengkap: `docs/EXTERNAL-MODULES.md` bagian 8.

## Pengujian lokal

Skrip build punya tes unit yang berjalan dalam hitungan detik di Linux dengan `bash`, `make`, `gcc`, `ld`
(tanpa kernel dan tanpa GitHub Actions):

```bash
python3 -m unittest discover -s tests -v
```

Tes memakai "kbuild mini" yang meniru `make -C <kernel> M=<dir> modules` sehingga kasus seperti `rc=0, 0 .ko produced`
dapat direproduksi dan diverifikasi sebelum menjalankan build berjam-jam.

## Sinkronisasi dengan commit OPHUB terbaru

```bash
python3 tools/sync_ophub.py --out .                      # ambil OPHUB terbaru dari GitHub, perbarui file generated
python3 tools/sync_ophub.py --out . --check              # exit 1 bila repo ketinggalan
python3 tools/sync_ophub.py --out . --dry-run            # lihat apa yang akan berubah
python3 tools/sync_ophub.py --out . --refresh-readme     # timpa README.md saja (file config tidak disentuh)
python3 tools/sync_ophub.py --out . --refresh-openwrt-versions   # perbarui dropdown versi OpenWrt
```

Hanya memakai Python 3 standard library dan bersifat idempoten. File generated (`.github/**`, `scripts/**`,
`docs/**`, `tools/**`, `tests/**`) selalu diperbarui; file milik Anda (`config/**`, `README.md`, `.gitignore`,
`VERSION`, `CHANGELOG.md`) hanya dibuat bila belum ada. Berkas usang dari versi lama dihapus (yang milik Anda
hanya jika belum Anda ubah). Skrip memvalidasi bahwa input action OPHUB yang dipakai masih ada dan berhenti
dengan pesan jelas bila OPHUB berubah tak terduga.

> Perbaikan pada skrip/workflow harus dibuat di `tools/sync_ophub.py` (template `TEMPLATES`), bukan hanya di
> file hasilnya: sinkronisasi berikutnya menimpa file generated.

## Batasan penting

- Kernel kustom hanya untuk board bertag stable (± 156 dari 254 board). Board vendor (rk3588, rk35xx, s905x4, ...)
  dilewati pada compile/release; gunakan `kernel_mode=ophub` untuk itu.
- Khusus OpenWrt 25.12+ (apk): rilis lama berbasis opkg (24.10 ke bawah) ditolak oleh skrip validasi.
- Compile kernel butuh runner `ubuntu-26.04-arm`. Repo privat: 2 vCPU dan memakai menit paket; repo publik: 4 vCPU.
- Build OpenWrt dari source ± 1,5–3 jam (repo publik), 4–5 jam atau lebih (repo privat); batas 6 jam per job.
- Kuota cache Actions 10 GB per repo (ccache kernel per seri + OpenWrt); entri lama dipangkas otomatis.
- Modul eksternal dan contoh di dokumentasi perlu diuji sesuai seri kernel yang dipilih; kode pihak ketiga perlu
  Anda periksa.
- Jangan taruh password/token di `config/`: ikut tersimpan di repo dan image.

## Versioning (SemVer)

Versi builder dicatat pada file `VERSION` (2.0.0) dan riwayat perubahannya pada `CHANGELOG.md`:

- Naik PATCH (`2.0.x`) untuk perbaikan bug / penyesuaian skrip kecil.
- Naik MINOR (`2.x.0`) untuk penambahan fitur baru atau perubahan workflow yang kompatibel.
- Naik MAJOR (`x.0.0`) untuk perubahan arsitektur / breaking change (termasuk input workflow yang dihapus/diganti).

## Struktur repo

```text
.github/workflows/   build-openwrt-image.yml · compile-kernel.yml · delete-older-releases-workflows.yml · ci.yml
.github/actions/     prepare-runner · kernel-build · apply-profile
scripts/             skrip bantu (validasi input, config profile, board, rootfs cache, build, kernel, modul, diagnosis, repack, ringkasan run ...)
tests/               tes unit (kbuild mini, diagnosis log, audit kmod, config profile, struktur workflow)
config/              kustomisasi Anda
docs/                dokumentasi (+ boards.txt otomatis)
tools/sync_ophub.py  generator / sinkronisasi (sumber kebenaran file generated)
VERSION              versi builder saat ini (SemVer)
CHANGELOG.md         catatan perubahan tiap versi
```
''',
    'config/image-files/README.md': r'''# image-files

Isi folder ini disalin ke **root filesystem image** pada tahap *packaging* OPHUB
(input `openwrt_files` milik action OPHUB), setelah rootfs OpenWrt diekstrak dan
sebelum kernel diganti. Cocok untuk:

- `etc/modules.d/NN-nama` (autoload modul kernel eksternal secara manual)
- `etc/modprobe.d/*.conf` (blacklist, mis. `blacklist r8169`)
- `lib/firmware/...` firmware tambahan
- `etc/config/*`, `etc/banner`, skrip, dsb.

Beda dengan `config/openwrt/files/` yang masuk saat OpenWrt dikompilasi (rootfs.tar.gz).
Untuk uci-defaults, pakai `config/openwrt/files/etc/uci-defaults/` (lebih lazim).

## Contoh: blacklist driver bawaan (untuk r8125, lihat docs/EXTERNAL-MODULES.md)

Buat berkas `etc/modprobe.d/blacklist-r8169.conf` di folder ini dengan isi satu baris:

```
blacklist r8169
```
''',
    'config/kernel/config.fragment': r'''# =============================================================================
# config.fragment - ubah opsi .config kernel OPHUB (template config-<seri>)
# =============================================================================
# Diterapkan ke template resmi OPHUB (ophub/kernel -> kernel-config/release/<flavor>)
# sebelum kompilasi. Cocok untuk mengaktifkan/mematikan fitur kernel.
#
#   CONFIG_FOO=y | CONFIG_FOO=m | CONFIG_FOO=n | CONFIG_FOO="teks" | CONFIG_FOO=123
#   FOO=m                    (awalan CONFIG_ boleh dihilangkan)
#   -CONFIG_FOO              (nonaktifkan, sama dengan "# CONFIG_FOO is not set")
#   6.12:CONFIG_FOO=y        (hanya untuk seri 6.12; seri lain tidak terpengaruh)
#
# Opsi yang dependensinya tidak terpenuhi akan dikembalikan oleh Kconfig; hal itu
# dilaporkan sebagai warning di log setelah kompilasi.
# Juga bisa lewat input workflow `kernel_config_extra` (pisah dengan ';').
#
# Contoh:
#   CONFIG_TCP_CONG_BBR=y
#   -CONFIG_DEBUG_INFO
# =============================================================================
#
# Contoh yang berkaitan dengan modul eksternal (BELUM DIUJI):
#   CONFIG_R8169=m          -> r8125: jadikan r8169 modul agar bisa dihapus/blacklist
#   (AmneziaWG/OAF)         -> butuh fitur netfilter/conntrack/UDP tunnel/crypto aktif; periksa dulu dengan
#                              zcat /proc/config.gz di STB, tambahkan hanya yang benar-benar kurang.
''',
    'config/kernel/external/README.md': r'''# external

Taruh source modul kernel eksternal milik sendiri di sini, satu folder per modul, lalu
daftarkan di `../modules.txt`:

```
mylocal | local:config/kernel/external/mylocal
```

Folder harus berisi `Makefile` (atau `Kbuild`) bergaya out-of-tree, mis.
`obj-m += mylocal.o`. Untuk sumber dari git cukup tulis URL-nya di `modules.txt`.
''',
    'config/kernel/modules-remove.txt': r'''# =============================================================================
# modules-remove.txt - modul BAWAAN kernel yang ingin dihapus dari paket modules
# =============================================================================
# Satu pola per baris (atau pisah spasi/koma; di input `kernel_modules_remove`).
#   nama-modul                           -> hapus modul dengan nama itu (- dan _ dianggap sama)
#   kernel/drivers/net/wireless/ath/*    -> glob terhadap path relatif di folder modul
# Penghapusan dilakukan SEBELUM modul eksternal ditambahkan, sehingga Anda bisa
# mengganti modul bawaan dengan versi eksternal yang namanya sama.
# modules.dep / modules.alias dibuat ulang dengan depmod.
#
# Contoh:
#   r8169
#   kernel/drivers/net/wireless/realtek/*
# =============================================================================

# Contoh untuk r8125 (lihat modules.txt [4]): hapus driver bawaan yang bentrok.
# PERINGATAN: jika STB punya NIC lain yang memakai r8169, ia ikut tidak berfungsi.
# Bila r8169 ternyata built-in (=y) di kernel, modul tidak ada untuk dihapus:
# ubah dulu menjadi modul lewat config.fragment (CONFIG_R8169=m).
# r8169
''',
    'config/kernel/modules.txt': r'''# =============================================================================
# modules.txt - modul kernel EKSTERNAL (out-of-tree) yang ikut di-compile
# =============================================================================
# Dibangun setelah kernel OPHUB selesai dikompilasi, memakai toolchain & source tree
# yang sama, lalu dimasukkan ke modules-<versi>.tar.gz (folder kernel/extra/<nama>/).
# Hasilnya otomatis ikut ke image OpenWrt dan release kernel.
#
# Format (satu modul per baris; di input `kernel_modules_extra` dipisah dengan ';'):
#   nama | sumber | ref | subdir | make_args | autoload | patches | kernel
#
#   nama       nama proyek (huruf/angka . _ -)
#   sumber     URL git (https/git/ssh)  ATAU  local:config/kernel/external/<folder>
#   ref        opsional: branch / tag / commit SHA
#   subdir     opsional: sub-folder tempat Makefile berada (mis. src)
#   make_args  opsional: argumen make, pisah spasi (mis. KCFLAGS=-Wno-error). Token khusus:
#              `@native` = jalankan Makefile proyek sendiri (bukan kbuild M=)
#              `@ksrc=NAMA` = symlink NAMA di folder modul ke source tree kernel
#              Driver vendor (Realtek rtl8189fs / 8821cu / r8125 ...) sering hanya membuat objek bila
#              CONFIG_<CHIP>=m diberikan; builder mendeteksinya otomatis (obj-$(CONFIG_<CHIP>)) dan,
#              bila kbuild tetap tidak menghasilkan .ko, mencoba Makefile proyek (native) sebagai cadangan.
#   autoload   yes (default) / no -> tulis nama .ko ke /etc/modules.d/80-ext-<nama>
#   patches    opsional: patch untuk SOURCE MODUL, dipisah spasi, bentuk [SYARAT:]https://... atau
#              [SYARAT:]local:path.patch ; SYARAT versi kernel mis. >=6.12.101  <6.13  >=6.1&<6.12
#   kernel     opsional: syarat versi kernel agar modul dibangun (mis. =6.12 atau <6.18)
#
# Singkatan:  nama=URL[@ref]
# Panduan lengkap (patch, syarat versi, contoh, checklist): docs/EXTERNAL-MODULES.md
# =============================================================================

# [1] OpenAppFilter (OAF) - KCFLAGS=-Wno-error mencegah kegagalan -Werror=missing-prototypes di GCC 14/15.
oaf | https://github.com/destan19/OpenAppFilter.git | master | oaf/src | KCFLAGS=-Wno-error | yes

# [2] AmneziaWG - @native @ksrc=kernel. Catatan: jika compile 6.18.y gagal (API timer berubah),
#     batasi kolom kernel menjadi `=6.12` atau jalankan workflow dengan module_failure=skip.
amneziawg | https://github.com/amnezia-vpn/amneziawg-linux-kernel-module.git | | src | @native @ksrc=kernel | yes

# [3] RTL8189FS (Wi-Fi SDIO, HG680P / B860H) - patch cfg80211 untuk kernel >= 6.12.101.
#     CONFIG_RTL8189FS=m PENTING: Makefile driver hanya mengisi CONFIG_RTL8189FS di cabang yang TIDAK
#     dijalankan kbuild (make -C <kernel> M=...). Tanpanya make selesai "sukses" tetapi 0 file .ko
#     ("build failed (rc=0, 0 .ko produced)"). Builder juga menambahkannya otomatis; ditulis eksplisit agar jelas.
rtl8189fs | https://github.com/gustiarto/rtl8189fs-armbian.git | 786a5816 | | CONFIG_RTL8189FS=m KCFLAGS=-Wno-error | yes | >=6.12.101:https://raw.githubusercontent.com/Ag2sap/HG680P-WiFi-Fix-Armbian-ARM64-RTL8189FS-Driver-Kernel-6.12-/refs/heads/main/patches/kernel-6.12/0001-cfg80211-set-monitor-channel-signature.patch
# Alternatif sumber:
# rtl8189fs | https://github.com/elsangithub/Driver_rtl8189fs_for_HG680P_Wifion.git | main | | CONFIG_RTL8189FS=m KCFLAGS=-Wno-error | yes

# [4] Contoh Realtek r8125 (NIC 2,5 GbE) - hapus/blacklist r8169 di modules-remove.txt & config/image-files/
# r8125 | https://github.com/awesometic/realtek-r8125-dkms.git | master | src | ENABLE_RSS_SUPPORT=y ENABLE_MULTIPLE_TX_QUEUE=y | yes

# [5] Contoh Wi-Fi USB Realtek (RTL8811CU/8821CU) - cek dulu driver bawaan rtw88
#     (CONFIG_RTL8821CU=m ditambahkan otomatis bila Makefile-nya memakai obj-$(CONFIG_RTL8821CU))
# rtl8821cu | https://github.com/morrownr/8821cu-20210916.git | main | | CONFIG_PLATFORM_I386_PC=n CONFIG_PLATFORM_ARM64_RPI=y | yes
''',
    'config/kernel/patches/README.md': r'''# patches

Patch kernel kustom (`*.patch`, format `patch -p1`) yang diterapkan ke source kernel
sebelum kompilasi (mekanisme `kernel_patch` + `auto_patch` milik OPHUB).

```
patches/
  common-kernel-patches/*.patch   -> diterapkan ke SEMUA versi kernel
  linux-6.12.y/*.patch            -> hanya kernel 6.12.y
  linux-6.18.y/*.patch            -> hanya kernel 6.18.y
```

Jika tidak ada file `*.patch`, langkah ini dilewati otomatis. Hapus file `.gitkeep`/README
ini tidak perlu; hanya file berakhiran `.patch` yang dihitung.
''',
    'config/kernel/patches/common-kernel-patches/.gitkeep': r'''''',
    'config/openwrt/diy-part1.sh': r'''#!/bin/bash
# =============================================================================
# diy-part1.sh - dijalankan di dalam direktori source OpenWrt SEBELUM
# `scripts/feeds update`. Cocok untuk mengubah feeds.conf.default.
# Variabel: OWRT_DIR (path source), OWRT_VERSION, OWRT_REF
# =============================================================================
set -e
cd "${OWRT_DIR:-.}"

# Contoh: tambah feed lewat shell (alternatif dari sources.txt)
# echo 'src-git mypackages https://github.com/USER/openwrt-packages;main' >> feeds.conf.default
''',
    'config/openwrt/diy-part2.sh': r'''#!/bin/bash
# =============================================================================
# diy-part2.sh - dijalankan SETELAH feeds di-install dan .config disusun,
# SEBELUM `make defconfig`. Cocok untuk patch source, ganti default, dsb.
# Variabel: OWRT_DIR (path source), OWRT_VERSION, OWRT_REF
# =============================================================================
set -e
cd "${OWRT_DIR:-.}"

# Contoh: ganti hostname bawaan
# sed -i "s/hostname='OpenWrt'/hostname='MyBox'/" package/base-files/files/bin/config_generate

# Contoh: ubah zona waktu bawaan
# sed -i "s/timezone='UTC'/timezone='WIB-7'/" package/base-files/files/bin/config_generate
''',
    'config/openwrt/files/etc/uci-defaults/99-example.sample': r'''#!/bin/sh
# =============================================================================
# CONTOH uci-defaults. Ganti nama file menjadi mis. 99-custom (tanpa .sample)
# agar ikut masuk ke image. Skrip dijalankan SEKALI saat boot pertama oleh OpenWrt
# lalu dihapus otomatis jika exit code 0.
# Semua file di config/openwrt/files/ dicopy ke root filesystem image.
# =============================================================================

# Zona waktu & hostname
uci set system.@system[0].timezone='WIB-7'
uci set system.@system[0].zonename='Asia/Jakarta'
uci set system.@system[0].hostname='OpenWrt-STB'
uci commit system

# LAN
# uci set network.lan.ipaddr='192.168.100.1'
# uci commit network
uci set network.wan.device='eth0'
uci set network.wan6.device='eth0'
uci set network.@device[0].ports='eth1'
uci commit network

# Firewall
uci set firewall.@zone[1].input='ACCEPT'
uci commit firewall

exit 0
''',
    'config/openwrt/packages.txt': r'''# =============================================================================
# packages.txt - daftar paket default image (dipakai semua build OpenWrt 25.12+)
# -----------------------------------------------------------------------------
# Sintaks (pisah dengan spasi / koma / baris baru):
#   nama-paket     -> masukkan ke rootfs
#   nama-paket:m   -> hanya dikompilasi, tidak dimasukkan ke rootfs
#   -nama-paket    -> HAPUS (termasuk paket bawaan/default OpenWrt)
# Nama yang tidak ada di versi OpenWrt terpilih otomatis dibuang oleh
# `make defconfig` dan dilaporkan sebagai warning di log (tidak membuat build gagal).
# Untuk menambah/hapus sesekali tanpa edit file ini, pakai input `extra_packages`
# di workflow, contoh:  luci-app-statistics collectd -ppp -ppp-mod-pppoe
# =============================================================================

# --- [A] Ekosistem OPHUB (jangan dihapus kecuali paham risikonya) -------------
# luci-app-amlogic = menu install/update OpenWrt & kernel di STB.
luci luci-app-amlogic
# Dependensi skrip openwrt-install-amlogic / openwrt-update / openwrt-kernel / backup
bash blkid block-mount curl dosfstools e2fsprogs fdisk jq losetup lsblk parted perl pv uuidgen
btrfs-progs f2fs-tools mkf2fs xfs-fsck xfs-mkfs partx-utils cfdisk
pigz bsdtar gzip bzip2 unzip xz xz-utils zstd
# Modul perl yang dipakai fixcpufreq.pl / balethirq.pl
perlbase-base perlbase-bytes perlbase-charnames perlbase-class perlbase-config perlbase-cwd
perlbase-dynaloader perlbase-errno perlbase-essential perlbase-fcntl perlbase-file
perlbase-filehandle perlbase-getopt perlbase-i18n perlbase-integer perlbase-io perlbase-list
perlbase-locale perlbase-params perlbase-posix perlbase-re perlbase-scalar perlbase-selectsaver
perlbase-socket perlbase-symbol perlbase-tie perlbase-time perlbase-unicode perlbase-unicore
perlbase-utf8 perlbase-xsloader

# --- [B] Tools & LuCI dasar (OpenWrt 25.12+ memakai apk via luci-app-package-manager) ---
ca-bundle ca-certificates wget-ssl ip-full ethtool iperf3 iftop nano
luci-app-firewall luci-app-package-manager luci-theme-bootstrap
luci-app-ttyd ttyd
luci-app-upnp miniupnpd-nftables
luci-app-ddns ddns-scripts
luci-app-samba4 samba4-server
wireguard-tools luci-proto-wireguard

# --- [C] Kernel module (hanya untuk metadata dependensi & /etc/modules.d) -----
# Modul .ko sebenarnya berasal dari kernel OPHUB, bukan dari OpenWrt. Paket kmod di
# sini membuat apk menganggap dependensi sudah terpenuhi dan menyediakan
# file autoload di /etc/modules.d.
kmod-fs-btrfs kmod-fs-ext4 kmod-fs-f2fs kmod-fs-vfat kmod-fs-xfs kmod-fs-exfat kmod-fs-ntfs3
kmod-usb-core kmod-usb2 kmod-usb3 kmod-usb-storage kmod-usb-storage-uas
kmod-usb-net-asix-ax88179 kmod-usb-net-rtl8152 kmod-usb-net-cdc-ether kmod-usb-net-cdc-ncm
kmod-usb-net-rndis kmod-usb-net-qmi-wwan kmod-usb-net-cdc-mbim
kmod-usb-serial kmod-usb-serial-option kmod-usb-serial-wwan kmod-usb-serial-ch341
kmod-usb-serial-cp210x kmod-usb-serial-pl2303 kmod-usb-wdm
kmod-tun kmod-veth kmod-macvlan kmod-ipip kmod-bonding kmod-tcp-bbr kmod-fuse kmod-inet-diag
kmod-nft-offload kmod-nft-tproxy kmod-nft-socket kmod-nft-fib kmod-nft-nat
kmod-wireguard kmod-ppp kmod-pppoe kmod-pppox

# --- [D] Wi-Fi bawaan STB (opsional, hapus tanda # untuk mengaktifkan) -------
# kmod-cfg80211 kmod-mac80211 kmod-brcmfmac kmod-brcmutil wpad-basic-mbedtls iw wireless-regdb

# --- [E] Contoh hapus / ganti paket bawaan (aktifkan jika perlu) -------------
# dnsmasq-full -dnsmasq
# -ppp -ppp-mod-pppoe -kmod-ppp -kmod-pppoe -kmod-pppox
# -luci-app-ddns -ddns-scripts

# --- [F] Paket pendamping modul kernel eksternal (sesuaikan dengan sources.txt & modules.txt) ---
# OpenAppFilter (butuh `pkg OpenAppFilter ...` di sources.txt):
luci-app-oaf
# AmneziaWG (butuh `feed amnezia ...` di sources.txt):
# kmod-amneziawg SENGAJA tidak dipilih. Semua kmod di rootfs dikompilasi untuk kernel OpenWrt STOK, yang
# DIBUANG oleh remake (isi /lib/modules diganti modul kernel OPHUB), dan amneziawg-tools hanya bergantung
# pada libc. Compile kmod-amneziawg versi feed gagal (-Werror=missing-prototypes di send.c) dan pernah
# menggagalkan seluruh rootfs setelah +-2,5 jam. Modul amneziawg yang dipakai di image dibangun dari
# config/kernel/modules.txt [2] terhadap kernel OPHUB.
amneziawg-tools luci-proto-amneziawg
# Wi-Fi (RTL8189FS dan driver Wi-Fi lain yang memakai cfg80211):
wpad-basic-mbedtls iw kmod-cfg80211 wireless-regdb
# Wi-Fi USB yang muncul sebagai flashdisk dulu (mode switch):
# usb-modeswitch

# --- [G] Paket tambahan pribadi -----------------------------------------------
# Tulis paket Anda di sini (nama / -nama / nama:m). Contoh (hapus tanda # untuk mengaktifkan):
# openssh-sftp-server
# luci-app-nlbwmon luci-app-sqm luci-app-banip
# -luci-i18n-base-zh-cn -luci-i18n-firewall-zh-cn
''',
    'config/openwrt/seed.config': r'''# =============================================================================
# seed.config - konfigurasi MINIMAL untuk OpenWrt stable 25.12+ (armsr/armv8 + apk)
# -----------------------------------------------------------------------------
# Hanya berisi hal yang wajib agar cocok dengan ekosistem OPHUB:
#   * target  : armsr / armv8 / generic  (rootfs aarch64 generik untuk STB)
#   * output  : *-generic-rootfs.tar.gz  (dibungkus jadi image oleh OPHUB `remake`)
#   * kernel & modul TIDAK dipakai dari OpenWrt: `remake` mengganti /lib/modules
#     dengan kernel OPHUB, jadi image ext4/squashfs/initramfs dimatikan (hemat waktu).
# Sisanya (dependensi paket, opsi turunan) diselesaikan `make defconfig`, sehingga
# file ini aman dipakai lintas rilis seri 25.12+ (berbasis apk).
# Jangan isi paket di sini -> pakai config/openwrt/packages.txt.
# =============================================================================
CONFIG_TARGET_armsr=y
CONFIG_TARGET_armsr_armv8=y
CONFIG_TARGET_armsr_armv8_DEVICE_generic=y

CONFIG_TARGET_ROOTFS_TARGZ=y
# CONFIG_TARGET_ROOTFS_EXT4FS is not set
# CONFIG_TARGET_ROOTFS_SQUASHFS is not set
# CONFIG_TARGET_ROOTFS_INITRAMFS is not set
# CONFIG_TARGET_IMAGES_GZIP is not set

# Tidak perlu SDK / ImageBuilder / toolchain tarball
# CONFIG_IB is not set
# CONFIG_SDK is not set
# CONFIG_MAKE_TOOLCHAIN is not set
''',
    'config/openwrt/sources.txt': r'''# =============================================================================
# sources.txt - feed / repo paket tambahan (pihak ketiga)
# -----------------------------------------------------------------------------
# Format (satu per baris, atau dipisah ';' di input `extra_sources`):
#   feed <nama> <url-git> [branch]   -> ditambahkan ke feeds.conf.default (src-git)
#   pkg  <nama> <url-git> [branch]   -> di-clone langsung ke package/<nama>
# Contoh (hapus tanda # lalu sesuaikan):
#   feed mypackages https://github.com/USER/openwrt-packages main
#   pkg  luci-app-foo https://github.com/USER/luci-app-foo main
# Setelah menambah sumber, tambahkan nama paketnya di packages.txt atau input
# `extra_packages` (mis. luci-app-foo).
# =============================================================================
#
# --- CONTOH (belum diuji) -----------------------------------------------------
# OpenAppFilter: clone ke package/OpenAppFilter (berisi paket oaf, open-app-filter, luci-app-oaf).
# Pasangan modul kernelnya ada di config/kernel/modules.txt [1].
pkg OpenAppFilter https://github.com/destan19/OpenAppFilter.git master
#
# AmneziaWG: feed resmi berisi amneziawg-tools, luci-proto-amneziawg, kmod-amneziawg.
# Periksa URL-nya; pasangan modul kernelnya ada di config/kernel/modules.txt [2].
feed amnezia https://github.com/amnezia-vpn/amneziawg-openwrt
''',
    'docs/EXTERNAL-MODULES.md': r'''# Modul kernel eksternal, patch, dan paket pendamping (pengguna lanjut)

Menambah modul kernel eksternal **bukan** sekadar "tambah modul". Selalu ada tiga lapisan yang harus Anda
putuskan sendiri; workflow tidak menebak dan tidak menambah paket secara diam-diam.

| Lapisan | Pertanyaan | Dikendalikan lewat |
|---|---|---|
| 1. Modul kernel (`.ko`) | Sumbernya apa? Perlu patch? Untuk versi kernel mana? | `kernel_modules_extra` / `config/kernel/modules.txt` |
| 2. Kernel itu sendiri | Opsi kernel apa yang harus aktif / mati? Modul bawaan mana yang dihapus? | `kernel_config_extra`, `kernel_modules_remove` / `config.fragment`, `modules-remove.txt` |
| 3. Isi image OpenWrt | Paket userspace apa (daemon, LuCI, wpad, firmware)? Blacklist apa? | `extra_packages`, `extra_sources` / `packages.txt`, `sources.txt`, `config/image-files/` |

Karena `remake` OPHUB **menghapus seluruh `/lib/modules` OpenWrt** (`rm -rf /lib/modules/*`) lalu mengekstrak
`modules-<versi>.tar.gz` dari kernel OPHUB, modul eksternal HARUS dibangun terhadap kernel OPHUB (lapisan 1).
Paket `kmod-*` OpenWrt hanya memenuhi dependensi `apk`; `.ko`-nya dibuang. Itu berarti modul eksternal hanya
bekerja pada `kernel_mode=compile` (atau kernel hasil Release `kernel_<usage>` pada `kernel_mode=release`).

## 1. Cara memasukkan modul

- **Permanen**: tulis di `config/kernel/modules.txt` (satu modul per baris).
- **Sementara / uji coba**: input `kernel_modules_extra` (satu baris, modul dipisah `;`).
- Tidak perlu menyalin source ke repo bila sumbernya ada di Git (cukup URL). Source milik sendiri boleh
  ditaruh di `config/kernel/external/<nama>/` dan ditulis `local:config/kernel/external/<nama>`.

## 2. Format satu modul

Delapan kolom dipisah `|`; kolom di belakang boleh dikosongkan.

```text
nama | sumber | ref | subdir | make_args | autoload | patches | kernel
```

| Kolom | Arti |
|---|---|
| `nama` | nama proyek (huruf, angka, `. _ -`) |
| `sumber` | URL git (`https://`, `git://`, `ssh://`) atau `local:path/di/repo` |
| `ref` | branch / tag / **commit SHA** (boleh disingkat). Kosong = branch bawaan |
| `subdir` | folder yang berisi `Makefile`/`Kbuild` (mis. `src`) |
| `make_args` | argumen make, mis. `KCFLAGS=-Wno-error CONFIG_CHIP=m`. Token khusus: `@native` = jalankan Makefile proyek sendiri (bukan kbuild `M=`); `@ksrc=NAMA` = buat symlink `NAMA` di folder modul menuju pohon source kernel yang sudah dikompilasi |
| `autoload` | `yes` (default): nama `.ko` ditulis ke `/etc/modules.d/80-ext-<nama>`; `no` = tidak |
| `patches` | patch untuk **source modul** (bukan kernel), dipisah spasi; lihat bagian 4 |
| `kernel` | syarat versi kernel: modul hanya dibangun bila cocok, selain itu dilewati |

Singkatan: `nama=URL@ref`.

## 3. Bagaimana sebuah modul dibangun

Builder menjalankan langkah berikut untuk setiap modul, terhadap setiap pohon kernel yang dikompilasi:

```text
1. kbuild   make -C <pohon kernel> M=<folder modul> modules  [+ CONFIG_X=m otomatis]
2. native   hanya jika langkah 1 selesai rc=0 tetapi TIDAK ada .ko:
            Makefile milik proyek dijalankan (KSRC/KDIR/KERNELDIR/KVER mengarah ke pohon kernel)
```

`@native` di `make_args` melewati langkah 1.

### 3.1 Jebakan "rc=0 tetapi 0 .ko" (driver Realtek)

Banyak driver vendor (Realtek rtl8189fs, 8821cu, r8125, ...) menulis Makefile seperti ini:

```make
ifneq ($(KERNELRELEASE),)
obj-$(CONFIG_RTL8189FS) := $(MODULE_NAME).o   # dipakai kbuild
else
export CONFIG_RTL8189FS = m                   # hanya dijalankan bila Anda memanggil `make` dari folder driver
modules:
	$(MAKE) -C $(KSRC) M=$(shell pwd) modules
endif
```

Builder memanggil `make -C <kernel> M=<modul> modules` (kbuild). Cabang `else` tidak pernah dijalankan, jadi
`CONFIG_RTL8189FS` kosong, `obj-` kosong, dan kbuild **berhasil tanpa membangun apa pun** (hanya mencetak
`MODPOST`). Gejalanya di log:

```text
  MODPOST /opt/kernel/compile-kernel/ext/work/build-6.12.121-xxx/rtl8189fs/Module.symvers
[ ERROR ] rtl8189fs (6.12.121-xxx): build failed (rc=0, 0 .ko produced)
```

Perlindungan berlapis yang sekarang ada (urut dari yang paling awal):

1. **Preflight** (sebelum compile kernel berjam-jam): `kernel_ext.py` membaca Makefile/Kbuild dan melaporkan
   `obj-$(CONFIG_X) ... -> builder menambahkan CONFIG_X=m otomatis`. Folder yang tidak membangun modul sama sekali
   (mis. `subdir` salah) **ditolak dalam detik**, lengkap dengan saran subdir yang benar.
2. **Argumen otomatis**: untuk simbol `CONFIG_X` yang dipakai `obj-$(CONFIG_X)` tetapi tidak dikenal `.config`
   kernel, builder menambahkan `CONFIG_X=m` ke perintah kbuild (baris `+ make ... CONFIG_X=m` terlihat di log).
3. **Fallback native**: bila kbuild tetap tanpa `.ko`, Makefile proyek dijalankan otomatis (peringatan
   `kbuild selesai (rc=0) tanpa menghasilkan .ko -> mencoba Makefile proyek`).
4. **Diagnosis**: bila tetap gagal, log menampilkan saran spesifik (subdir, `CONFIG_X=m`, `@native`, `-Werror`, API kernel,
   simbol modpost), ringkasan job berisi tabel hasil + 25 baris terakhir log, dan log lengkap diunggah sebagai
   artifact `ext-module-logs-<seri>`.

Tetap disarankan menuliskan `CONFIG_X=m` secara eksplisit di `make_args` (lihat 7.3): lebih mudah dibaca dan
tidak bergantung pada deteksi.

## 4. Patch untuk source modul

Bentuk: `[SYARAT:]SUMBER`, SUMBER = `https://...` (URL *raw*) atau `local:path/di/repo.patch`.

- Syarat versi: `>=6.12.101`, `<6.13`, `>=6.1&<6.12` (AND dengan `&`); operator `< <= > >= = == !=`.
  `=6.12` cocok untuk semua `6.12.x`. Tanpa syarat = selalu dipakai.
- Satu daftar modul dipakai untuk banyak kernel: patch API baru diberi `>=...`, patch API lama `<...`.
- Diterapkan dengan `patch -p1` (lalu `-p0`) di akar source modul, berurutan.
- **Kode patch tidak bisa ditempel langsung di input workflow**: kolom input GitHub satu baris dan patch
  sensitif terhadap spasi/tab/baris baru. Pakai URL raw (GitHub *Raw*, Gist) atau commit berkas `.patch`
  ke repo lalu tulis `local:`.
- Jangan taruh patch modul di `config/kernel/patches/`: folder itu untuk **source kernel**, dan OPHUB
  mengabaikan kegagalan patch secara diam-diam.
- Sebelum compile kernel (berjam-jam), patch diunduh dan **dicoba ke source modul** untuk seri kernel yang
  dipilih (mengasumsikan sub-versi terbaru). Patch tak cocok / subdir salah / URL 404 = berhenti dalam menit.
  GNU `patch` menoleransi sedikit pergeseran konteks (*fuzz*), jadi "berhasil" berarti diterapkan, bukan
  berarti dijamin benar secara fungsi.

## 5. Gagal satu modul: `module_failure`

- `stop` (default): satu modul gagal (patch tak cocok, build error, vermagic salah) = job gagal. Kernel OPHUB
  yang sudah selesai dikompilasi tidak sia-sia: ccache tetap disimpan, jadi menjalankan ulang setelah
  perbaikan hanya butuh sebagian kecil dari waktu semula.
- `skip`: modul bermasalah dilewati dan dilaporkan di log + ringkasan; kernel dan modul lain tetap jadi.
  Cocok untuk mencoba banyak modul sekali jalan, lalu memperbaiki hanya yang gagal.

## 6. Cara aman mencoba modul baru

1. **Uji lokal (detik)**, tanpa GitHub Actions. Tes memakai kbuild mini sehingga cukup `bash`, `make`, `gcc`, `ld`:

   ```bash
   python3 -m unittest discover -s tests -v
   ```

   Untuk menguji Makefile modul Anda sendiri, tambahkan kasusnya di `tests/fakekernel.py` (lihat `REALTEK_STYLE`).
2. Jalankan workflow dengan **`check_only=true`**: sumber modul, patch, subdir, analisis Makefile (`obj-m` /
   `obj-$(CONFIG_*)`), dan config kernel divalidasi dalam hitungan menit (tidak ada compile). Ini *tidak*
   membuktikan modul akan berhasil dikompilasi terhadap kernel Anda.
3. Jalankan workflow **Compile kernel (custom)** saja, satu seri (mis. `6.12.y`), dengan `module_failure=skip`.
   Baca ringkasan job (tabel *Modul kernel eksternal*) atau log: `plan:`, `hint:`, `[ OK ] <modul>`, `failed.txt`.
4. Bila hasilnya baik, jalankan **Build OpenWrt stable system image** dengan `kernel_mode=release`
   (memakai kernel hasil langkah 3 tanpa compile ulang; file `/etc/modules.d/80-ext-*` otomatis ikut dari
   `<versi>.ext-modules.txt` yang diunggah ke Release).

## 7. Katalog contoh

Setiap contoh juga ada di `config/kernel/modules.txt`. Bagian "Periksa" adalah asumsi yang harus Anda cek
sebelum percaya hasilnya.

### 7.1 OpenAppFilter (OAF): modul + daemon + LuCI

OAF terdiri dari tiga bagian: modul kernel (`oaf`), daemon (`open-app-filter`), antarmuka (`luci-app-oaf`).

`config/openwrt/sources.txt`:

```text
pkg OpenAppFilter https://github.com/destan19/OpenAppFilter.git master
```

`config/openwrt/packages.txt`:

```text
luci-app-oaf
```

`config/kernel/modules.txt`:

```text
oaf | https://github.com/destan19/OpenAppFilter.git | master | oaf/src | KCFLAGS=-Wno-error | yes
```

- Modul dibangun **dua kali**: `kmod-oaf` di rootfs dikompilasi untuk kernel OpenWrt (dibutuhkan karena
  `open-app-filter` bergantung padanya) lalu `/lib/modules`-nya dibuang `remake`; `oaf.ko` yang dipakai berasal
  dari kernel OPHUB (baris modul di atas).
- `KCFLAGS=-Wno-error` diperlukan pada GCC 14/15 agar warning prototype tidak menghentikan build.

### 7.2 AmneziaWG

`config/openwrt/sources.txt`:

```text
feed amnezia https://github.com/amnezia-vpn/amneziawg-openwrt
```

`config/openwrt/packages.txt`:

```text
amneziawg-tools luci-proto-amneziawg
```

`config/kernel/modules.txt`:

```text
amneziawg | https://github.com/amnezia-vpn/amneziawg-linux-kernel-module.git | | src | @native @ksrc=kernel | yes
```

- **Jangan** menambahkan `kmod-amneziawg` ke `packages.txt`. Ia dikompilasi untuk kernel OpenWrt stok yang
  dibuang `remake`, tidak dibutuhkan paket lain (`amneziawg-tools` hanya bergantung pada `libc`), dan versi di
  feed pernah gagal di rootfs (`send.c: no previous prototype ... [-Werror=missing-prototypes]`) setelah
  ±2,5 jam compile. Modul yang dipakai di image dibangun dari baris `amneziawg` di atas.
- Modul ini berbasis WireGuard dan untuk kernel >= 5.6 membutuhkan symlink `kernel` ke pohon source kernel di
  dalam `src/` - itu fungsi `@ksrc=kernel`; `@native` menjalankan Makefile proyek sendiri.
- Periksa kompatibilitas terhadap kernel `6.18.y` (jika API timer berubah dan gagal build, batasi kolom `kernel`
  menjadi `=6.12`). Setelah boot: `lsmod | grep amneziawg`, `awg --version`.

### 7.3 RTL8189FS (Wi-Fi SDIO, HG680P / B860H)

`config/kernel/modules.txt` (satu baris; dipecah di sini agar terbaca):

```text
rtl8189fs | https://github.com/gustiarto/rtl8189fs-armbian.git | 786a5816 | |
  CONFIG_RTL8189FS=m KCFLAGS=-Wno-error | yes |
  >=6.12.101:https://raw.githubusercontent.com/Ag2sap/HG680P-WiFi-Fix-Armbian-ARM64-RTL8189FS-Driver-Kernel-6.12-/refs/heads/main/patches/kernel-6.12/0001-cfg80211-set-monitor-channel-signature.patch
```

`config/openwrt/packages.txt`:

```text
wpad-basic-mbedtls iw kmod-cfg80211 wireless-regdb
```

- **`CONFIG_RTL8189FS=m` penting** (lihat 3.1): tanpanya kbuild tidak membangun apa pun (`rc=0, 0 .ko produced`).
  Builder menambahkannya otomatis, tetapi tuliskan eksplisit.
- Patch = penyesuaian **source driver** ke API cfg80211 baru (`set_monitor_channel` menerima `struct net_device *dev`);
  syarat `>=6.12.101` dari catatan Armbian. Alternatif sumber: `elsangithub/Driver_rtl8189fs_for_HG680P_Wifion`.
- Periksa: commit `786a5816` (dipakai skrip repo Ag2sap), isi patch, dan DTB. Chip aktif bila
  `cat /sys/bus/sdio/devices/*/device` = `0xf179`; bila kosong, modul terpasang tanpa efek.

### 7.4 Realtek r8125 (NIC 2,5 GbE): contoh *mengganti* driver bawaan

`config/kernel/modules.txt`:

```text
r8125 | https://github.com/awesometic/realtek-r8125-dkms.git | master | src | ENABLE_RSS_SUPPORT=y ENABLE_MULTIPLE_TX_QUEUE=y | yes
```

`config/kernel/config.fragment` (hanya bila `r8169` built-in):

```text
CONFIG_R8169=m
```

`config/kernel/modules-remove.txt`:

```text
r8169
```

`config/image-files/etc/modprobe.d/blacklist-r8169.conf`:

```text
blacklist r8169
```

- Periksa: `r8169` built-in atau modul (`zcat /proc/config.gz | grep R8169`); NIC lain yang memakai `r8169`
  ikut mati; opsi build yang tersedia di versi driver; patch API untuk kernel baru.

### 7.5 Wi-Fi USB Realtek (mis. RTL8811CU/8821CU)

`config/kernel/modules.txt`:

```text
rtl8821cu | https://github.com/morrownr/8821cu-20210916.git | main | | CONFIG_PLATFORM_I386_PC=n CONFIG_PLATFORM_ARM64_RPI=y | yes
```

`config/openwrt/packages.txt` (bila perangkat muncul sebagai flashdisk dulu):

```text
usb-modeswitch
```

- Periksa: **driver bawaan kernel (rtw88) sering sudah mendukung chip ini**; flag platform ARM64 mengikuti
  Makefile proyek; kompatibilitas dengan 6.12/6.18 (driver "2021" sering butuh patch).
- Driver gaya Realtek biasanya butuh `CONFIG_<CHIP>=m`; builder mendeteksinya, tetapi cek log `hint:`.

## 8. Pemecahan masalah

| Gejala di log | Penyebab | Perbaikan |
|---|---|---|
| `build failed (rc=0, 0 .ko produced)` | Makefile tidak mendeklarasikan modul untuk kbuild (lihat 3.1), atau `subdir` salah | Isi `CONFIG_<CHIP>=m` di `make_args`, atau `subdir=<folder yang memuat obj-m>`, atau `@native`. Ikuti baris `hint[...]` di log |
| `Module X: Makefile tidak memuat obj-m maupun obj-$(CONFIG_*)` (preflight) | Folder bukan folder modul | Isi kolom `subdir` sesuai saran |
| `patch NN does not apply` | Patch tidak cocok dengan `ref` / versi sumber | Pin `ref`, perbaiki patch, atau beri syarat versi (`>=6.12.101:`) |
| `error: implicit declaration`, `has no member named`, `too many arguments` | API kernel berubah; kode modul lebih lama dari kernel | Patch bersyarat, ref yang lebih baru, atau batasi kolom `kernel` (mis. `=6.12`) |
| `[-Werror=...]`, `all warnings being treated as errors` | Peringatan compiler dijadikan error | `KCFLAGS=-Wno-error` di `make_args`. Bila Kbuild modul sendiri memuat `-Werror` (`ccflags-y`), flag itu datang setelah `KCFLAGS` dan menang: hapus lewat patch |
| `modpost: ... undefined!` | Simbol kernel tidak tersedia (opsi kernel mati) | Aktifkan opsi lewat `kernel_config_extra` / `config.fragment` |
| `vermagic '...' != kernel '...'` | Modul tidak dibangun terhadap kernel yang sama | Periksa `signature` dan jangan memakai `.ko` prebuilt |
| `ERROR: package/feeds/<feed>/kmod-xxx failed to build` (job rootfs) | `kmod-*` pihak ketiga dikompilasi untuk kernel OpenWrt stok (hasilnya dibuang) | Hapus `kmod-xxx` dari `packages.txt` bila tidak dibutuhkan paket lain (audit di log: `audit-kmod`); modul asli lewat `modules.txt` |
| Job gagal setelah berjam-jam | Kegagalan di akhir (modul eksternal / paket rootfs) | Perbaiki lalu jalankan ulang: ccache disimpan walau gagal, jadi re-run jauh lebih cepat |

## 9. Checklist lanjutan (tanggung jawab Anda)

- **API kernel berubah antar versi.** Cari tahu sejak versi berapa (mainline vs backport ke LTS) dan tulis
  syaratnya. Contoh nyata: `set_monitor_channel` cfg80211 (mainline 6.13, di-backport ke 6.12.y - catatan
  Armbian menyebut 6.12.101). Satu modul gagal build = job gagal, kecuali `module_failure=skip`.
- **Dependensi kernel.** Opsi Kconfig yang dibutuhkan -> `kernel_config_extra`. Opsi yang dependensinya tak
  terpenuhi dikembalikan Kconfig dan dilaporkan sebagai warning setelah compile.
- **Paket di image.** Wi-Fi butuh `wpad-*`/`iw`; VPN/filter butuh daemon + LuCI. Tambahkan lewat `extra_packages` /
  `extra_sources`. Perubahan ini memicu build ulang rootfs satu kali (lalu dipakai ulang).
- **Konflik dengan driver bawaan.** Jadikan modul (`CONFIG_X=m`), hapus (`modules-remove.txt`) dan/atau
  blacklist di `config/image-files/etc/modprobe.d/*.conf`.
- **Perangkat keras.** Modul untuk chip yang tidak ada di STB tertentu umumnya terpasang tanpa efek dan tidak
  membuat compile/boot gagal. Wi-Fi SDIO butuh DTB yang menyalakan chipnya.
- **Lisensi dan kepercayaan.** Kode pihak ketiga dijalankan di runner Anda dan masuk ke image; periksa isinya.

## 10. Membaca log

- `plan: kernel X.Y.Z (...)`: modul/patch yang dipakai untuk tiap kernel (`applied` / `skipped`).
- `preflight: <modul>: OK | ...`: source + patch + subdir valid; setelah `|` ada catatan analisis Makefile. Error di
  sini muncul sebelum compile dimulai.
- `hint: ...` / `hint[warn|error]: ...`: hasil analisis Makefile saat modul dibangun (mis. `CONFIG_X=m` otomatis).
- `+ make -C linux-... M=... modules CONFIG_X=m`: perintah kbuild yang sebenarnya dijalankan.
- `[ OK ] <modul>: N module(s) -> nama [kbuild]` = `.ko` terbentuk; mode `native` / `kbuild -> native fallback`
  menunjukkan jalur yang dipakai.
- `== Ringkasan modul eksternal ==`: satu baris per modul (OK / GAGAL); tabel yang sama ada di *Job summary*.
- `vermagic ... != kernel`: modul tidak dibangun terhadap kernel yang sama (periksa `signature`).
- Hasil akhir: `modules-<versi>.tar.gz` -> folder `kernel/extra/<modul>/` (syarat `remake` OPHUB agar
  `/lib/modules/<kname>/` tetap hanya memiliki 1 direktori tingkat atas `kernel/`, lalu seluruh `.ko` otomatis
  di-symlink oleh `remake`).
''',
    'docs/HOW-IT-WORKS.md': r'''# Cara kerja

## Alur workflow image

```text
prepare ──► check-kernel   (hanya check_only + compile)
        ├─► kernel         (matrix per seri, runner ARM; hanya compile)
        ├─► rootfs         (dilewati bila rootfs identik ada di cache)
        └─► package        (matrix per kelompok board) ──► finalize
```

- **prepare**: resolusi versi OpenWrt (+ commit-nya), validasi input, snapshot `config_profile` (bila diisi),
  pemilihan board, pencatatan commit OPHUB, sidik jari rootfs + pencarian cache, deskripsi run, pembuatan Release
  (kecuali `check_only`).
- **kernel**: kernel OPHUB dikompilasi, lalu kustomisasi (modul eksternal, penghapusan modul, repack).
- **rootfs**: OpenWrt stable dikompilasi dari source memakai `.config` minimal (`seed.config` + `packages.txt`).
- **package**: rantai OPHUB (`remake`) membungkus rootfs + kernel menjadi image `*.img.gz` per board.

Workflow **Compile kernel (custom)** memakai tahap *kernel* yang sama (composite action `kernel-build`) tanpa rootfs
dan image: `setup` -> `check` | `build` -> `cleanup`.

## Config profile

`config_profile` (repo Git eksternal, lihat `CONFIG-PROFILE.md`) di-clone **satu kali** di job awal dan dibagikan ke
job lain sebagai artifact `config-profile` (retensi 1 hari), sehingga commit/force-push ke repo profil di tengah build
tidak berpengaruh. Artifact dihapus langsung saat build sukses (step di `finalize`; job `cleanup` di *Compile kernel*);
bila gagal tersisa maksimal 1 hari untuk **Re-run failed jobs**. Pada `prepare` profil diterapkan sebelum sidik jari
rootfs dihitung. `diy-part*.extra.sh` dari profil dijalankan oleh `scripts/openwrt-build.sh` setelah skrip bawaannya.

## Pembersihan berkala

Workflow `delete-older-releases-workflows.yml` (`ophub/delete-releases-workflows`) menghapus Release/Tag lama dan
riwayat workflow runs lama (*Build OpenWrt*, *Compile kernel*, *CI*). Release yang tag-nya memuat `rootfs_cache`
atau `kernel_` **tidak pernah dihapus**. Berjalan tiap Minggu 03:00 UTC dan bisa dijalankan manual; hapus blok
`schedule:` bila hanya ingin manual. Release lain (image bulanan dan Release manual) dihitung "terbaru" dan yang lebih
lama dari batas `releases_keep_latest` (bawaan 5) dihapus; lindungi Release manual dengan memberi tag yang memuat keyword.

## Tiga cara mendapatkan kernel (`kernel_mode`)

| Mode | Kernel berasal dari | Modul eksternal | Kapan dipakai |
|---|---|---|---|
| `compile` | dikompilasi pada run ini (OPHUB + kustomisasi Anda) | ikut dibangun | kernel/modul kustom |
| `release` | Release `kernel_<usage>` di repo ini (hasil `compile` sebelumnya) | ikut (dari Release) | image tanpa compile ulang kernel |
| `ophub` | Release resmi `ophub/kernel` | tidak ada | cepat; board vendor |

## Perjalanan modul kernel eksternal

```text
kernel OPHUB dikompilasi (container Armbian, 2-3 jam tanpa cache)
   └─ preflight sudah memeriksa sumber, patch, subdir, Makefile (sebelum compile)
   └─ kernel_post.sh
        ├─ kernel_modules_build.sh   kbuild (+ CONFIG_X=m otomatis) -> fallback native -> diagnosis
        ├─ kernel_repack.py          .ko -> kernel/extra/<modul>/ di modules-<versi>.tar.gz, depmod
        └─ <versi>.ext-modules.txt   daftar autoload untuk image builder
rootfs OpenWrt + kernel ──► remake OPHUB: hapus /lib/modules/*, ekstrak modul kernel, symlink semua .ko
```

## Release yang dibuat

| Tag | Isi |
|---|---|
| `OpenWrt_openwrt_<seri>_<YYYY.MM>` | image `*.img.gz` + catatan (versi, kernel, commit OPHUB). Mengandung `_openwrt_<seri>_` agar update online luci-app-amlogic cocok |
| `kernel_<usage>` | kernel kustom `<versi>.tar.gz` (+ `deb-...`) untuk update kernel online & `kernel_mode=release` |
| `rootfs_cache` | cache rootfs (`<sidik-jari>-rootfs.tar.gz`, `-config`, `-packages.manifest`); hanya 5 build terbaru disimpan |

## Pakai ulang rootfs

Rootfs punya **sidik jari** dari semua yang memengaruhinya: commit OpenWrt, `seed.config`, `packages.txt`,
`sources.txt`, `diy-part*.sh` (termasuk `*.extra.sh` dari profil), `config/openwrt/files/**` (isi, izin eksekusi, dan
target symlink), input `extra_*`/`uci_defaults_inline`/`openwrt_ip`, commit `luci-app-amlogic` dan tiap sumber pihak
ketiga, serta logika build repo ini. Semuanya dihitung **setelah** `config_profile` diterapkan. Commit OpenWrt yang
dihitung juga yang dibangun: bila branch bergeser antara `prepare` dan `rootfs`, job `rootfs` kembali ke commit itu. Sidik jari sama = rootfs
lama dipakai (hemat 3-5 jam); beda = dibangun ulang otomatis.

- **Tidak** memengaruhi sidik jari (jadi tidak memicu rebuild): `openwrt_board`, `openwrt_kernel`, `signature`,
  modul kernel, `config/kernel/**`, `config/image-files/**`, `openwrt_size` (termasuk bagian `kernel/` dan
  `image-files/` dari profil).
- Tidak terdeteksi: feed resmi OpenWrt yang berubah sementara ref/commit tetap sama -> pakai `rootfs_reuse=rebuild`.
- Mengganti `kernel_mode` ke/dari `ophub` memicu rebuild (alamat repo kernel ikut tertanam di image).

## Ketahanan terhadap kegagalan (hemat menit Actions)

Compile kernel dan rootfs masing-masing bisa memakan 2-3 jam. Karena kegagalan sering baru muncul di akhir
(modul eksternal, paket `kmod-*` pihak ketiga), builder dirancang agar kegagalan **murah**:

| Mekanisme | Efek |
|---|---|
| **ccache bergulir** (kernel per seri, OpenWrt per ref) | cache dipulihkan di awal dan **disimpan walau job gagal** (`if: always()`); re-run mengompilasi ulang dari cache |
| **Pemangkasan cache lama** | hanya entri terbaru per seri/ref yang disimpan (kuota cache Actions 10 GB per repo); butuh izin `actions: write` (sudah diset di workflow) |
| **Preflight modul** | sumber, patch, subdir, dan analisis Makefile diperiksa sebelum compile kernel (dalam detik/menit) |
| **Audit `kmod-*` rootfs** | saat `defconfig` (juga pada `check_only`): peringatan untuk `kmod-*` pihak ketiga yang diminta eksplisit tetapi tidak dibutuhkan paket lain |
| **Ringkasan kegagalan** | *Job summary* berisi tabel modul, saran, dan 25 baris log (kernel); paket gagal + error compiler pertama (rootfs) |
| **Artifact log** | log build modul yang gagal diunggah sebagai `ext-module-logs-<seri>` (retensi 7 hari) |
| **Retry `make -j1`** | bila build paralel gagal karena race, ulangan `make -j1 V=s` yang **berhasil** kini dianggap sukses (rootfs tidak dibuang) |

Catatan:

- ccache tidak mempercepat *seluruh* waktu: persiapan runner, unduh source, dan tahap non-compile tetap berjalan.
- Kernel: `kernel_publish`/artifact hanya dibuat bila job sukses. Pada `module_failure=stop` kernel yang gagal
  tidak dipublikasikan; gunakan `module_failure=skip` bila ingin kernel tanpa modul yang bermasalah.
- Cache Actions dihapus GitHub bila tidak diakses 7 hari atau melewati kuota; run berikutnya hanya lebih lambat.

### Mengulang hanya yang gagal

- **Re-run failed jobs** (halaman run): job yang sudah sukses, mis. kernel, tidak dikompilasi ulang; artifact-nya
  (retensi 3 hari pada workflow image, 7 hari pada *Compile kernel*) dipakai job yang diulang; artifact
  `config-profile` (1 hari) juga. Cocok bila kegagalannya sementara (jaringan, runner).
- Re-run memakai **commit yang sama**. Setelah Anda memperbaiki file di repo (mis. `modules.txt`), jalankan workflow
  baru lewat **Run workflow**: ccache run sebelumnya tetap dipulihkan lewat `restore-keys`, jadi compile ulang tetap cepat.

## Mode cek saja (`check_only`)

Berhenti sebelum compile. Yang diperiksa: format & bentrok input, versi OpenWrt, daftar board, keberadaan Release
kernel (mode `release`), sumber modul + patch + subdir + analisis Makefile + config kernel, serta hasil
`make defconfig` (paket yang masuk/gugur) dan audit `kmod-*`. Yang **tidak** dibuktikan: modul benar-benar
terkompilasi, image bisa boot, paket berjalan. Perkiraan waktu: belasan menit (terutama persiapan feed OpenWrt).

## Pengujian dan CI

Skrip yang menjalankan build sungguhan punya tes unit (`tests/`) dan workflow **CI** kecil (±1 menit) yang
berjalan saat `scripts/`, `tests/`, `tools/`, `.github/` atau `config/kernel/modules.txt` berubah:

```bash
python3 -m unittest discover -s tests -v
```

Tes memakai "kbuild mini" (`tests/fakekernel.py`) yang meniru semantik `make -C <kernel> M=<dir> modules`
sehingga masalah seperti `rc=0, 0 .ko produced` dapat direproduksi dan diverifikasi tanpa compile kernel.

## Commit OPHUB

Workflow memakai aksi OPHUB `@main`, sehingga selalu memakai OPHUB terbaru. Commit tiap repo OPHUB dicatat
di ringkasan run dan catatan Release. Bila build tiba-tiba berubah/rusak tanpa perubahan di repo ini, bandingkan
commit OPHUB dengan run sebelumnya. (SHA diambil saat tahap prepare; bisa berbeda tipis bila OPHUB commit di tengah run.)

## Runner

Compile kernel memakai `ubuntu-26.04-arm`. Repo publik: 4 vCPU gratis. Repo privat: 2 vCPU dan memakai menit paket
Anda, jadi build lebih lambat dan compile kernel bisa mendekati batas 6 jam per job.
''',
    'docs/INPUTS.md': r'''# Referensi input workflow

Setiap input diberi tag kategori di awal deskripsinya (urutan di layar GitHub mengikuti urutan penulisan):

| Tag | Arti |
|---|---|
| `[DASAR]` | apa yang dibuat |
| `[ROOTFS]` | isi sistem OpenWrt (paket, sumber, IP, uci-defaults) |
| `[KERNEL]` | dari mana kernelnya |
| `[KUSTOM-KERNEL]` | kustomisasi kernel - **hanya berlaku bila `kernel_mode=compile`** |
| `[IMAGE]` | pembungkusan image per board |
| `[LANJUT]` | pengaturan lanjutan - biarkan default bila ragu |

Prinsip: hal yang **tetap** (daftar paket, modul kernel, config) sebaiknya ditulis di berkas `config/` (tercatat
bersama commit, bisa diulang persis). Input workflow untuk hal yang **berubah tiap run** atau percobaan sementara.

## A. Workflow "Build OpenWrt stable system image"

| Input | Berlaku bila | Keterangan |
|---|---|---|
| `check_only` | selalu | Dry-run: validasi input, versi, board, modul/patch + analisis Makefile modul, hasil `make defconfig` + audit `kmod-*` pihak ketiga; lalu berhenti. Tanpa compile/upload/Release |
| `openwrt_release` | selalu | `latest-stable` (seri >= 25.12), `v25.12.6`, `openwrt-25.12`, atau `custom` |
| `openwrt_custom_ref` | `openwrt_release=custom` | Tag/branch OpenWrt >= 25.12 (`apk`), mis. `v25.12.5`. Terisi tetapi release bukan `custom` = diabaikan (warning) |
| `openwrt_board` | selalu | `all`, `amlogic`/`rockchip`/`allwinner`, `first50`, `range0_30`, atau nama dipisah koma. Daftar: `docs/boards.txt` |
| `signature` | selalu | Satu nama untuk kernel **dan** image, **tanpa** awalan `-`: `nama` -> `uname -r` `6.12.x-nama` + banner image `nama`. Huruf/angka/`.`/`_`/`-`, maks 40, bawaan `custom`. Pada `kernel_mode` selain `compile` hanya banner image yang memakainya |
| `config_profile` | selalu | (Opsional) repo profil eksternal `https://github.com/USER/REPO[@branch_or_tag][:subdir]`. Lihat `CONFIG-PROFILE.md` |
| `extra_packages` | selalu | Tambah/hapus paket: `nama`, `-nama`, `nama:m`. Melengkapi `packages.txt` |
| `extra_sources` | selalu | `feed NAMA URL [branch]` / `pkg NAMA URL [branch]`, dipisah `;`. Melengkapi `sources.txt` |
| `extra_config` | selalu | Baris `.config` OpenWrt mentah, dipisah `;` (lanjut) |
| `uci_defaults_inline` | selalu | Perintah shell sekali jalan saat boot pertama. Skrip panjang: `config/openwrt/files/etc/uci-defaults/` |
| `openwrt_ip` | selalu | IP LAN bawaan (divalidasi) |
| `rootfs_reuse` | selalu | `auto` pakai ulang rootfs identik dari Release `rootfs_cache`; `rebuild` paksa bangun ulang |
| `kernel_mode` | selalu | `compile` bangun kernel sekarang; `release` pakai Release `kernel_<usage>` repo ini; `ophub` kernel resmi |
| `openwrt_kernel` | selalu | Seri kernel (mis. `6.12.y_6.18.y`). Board yang tak mendukung seri itu dilewati |
| `kernel_usage` | selalu | Keluarga tag (`stable`/`flippy`/`beta`) untuk Release kernel |
| `kernel_modules_extra` | `compile` | Modul eksternal (lihat `EXTERNAL-MODULES.md`) |
| `kernel_modules_remove` | `compile` | Modul bawaan yang dihapus |
| `kernel_config_extra` | `compile` | Ubah `.config` kernel |
| `module_failure` | `compile` | `stop` (job gagal; ccache tetap disimpan) / `skip` (modul bermasalah dilewati, kernel tetap jadi) |
| `kernel_publish` | `compile` | Unggah kernel ke Release `kernel_<usage>` |
| `openwrt_size` | selalu | Ukuran partisi MiB: rootfs (>= 1024, mis. `2048`) atau `boot/rootfs` (mis. `512/2048`, boot >= 256). Kosong = default OPHUB |
| `kernel_source`, `kernel_toolchain` | `compile` | Lanjutan; biarkan default |

### Aturan bentrok (dicek otomatis di awal, gagal dalam detik)

- `kernel_mode` bukan `compile` **dan** salah satu dari `kernel_modules_extra`, `kernel_modules_remove`,
  `kernel_config_extra`, `module_failure=skip`, `kernel_source`/`kernel_toolchain` (bukan default) terisi -> **error**
  (opsi itu tidak akan berlaku). `signature` tidak termasuk: ia tetap dipakai untuk banner image.
- `kernel_mode=release` tetapi Release `kernel_<usage>` belum ada / tidak berisi seri yang diminta -> **error**.
- `openwrt_release=custom` tanpa `openwrt_custom_ref` -> **error**; sebaliknya -> warning. Tag/branch di bawah `25.12` -> **error**.
- `openwrt_ip`, `openwrt_size`, `signature`, `config_profile`, `openwrt_kernel` salah format -> **error**.
- `openwrt_board` berisi board vendor (rk3588, rk35xx, ...) saat `compile`/`release` -> board itu dilewati
  (info di ringkasan); bila tidak ada board tersisa -> **error** (gunakan `kernel_mode=ophub`).
- Ringkasan "input yang dipakai / diabaikan" muncul di halaman run (*Job summary*).

## B. Workflow "Compile kernel (custom)"

| Input | Keterangan |
|---|---|
| `check_only` | Dry-run: validasi input, sumber modul, patch, analisis Makefile modul, config kernel; lalu berhenti |
| `kernel_version` | Seri kernel (`all` = satu job per seri) |
| `kernel_usage` | Tag Release tujuan `kernel_<usage>` |
| `upload_release` | Unggah ke Release repo ini (selain artifact) |
| `signature` | Signature kernel **tanpa** awalan `-` (sama seperti di workflow image) |
| `config_profile` | Profil eksternal; hanya folder `kernel/` yang berpengaruh. Lihat `CONFIG-PROFILE.md` |
| `kernel_modules_extra`, `kernel_modules_remove`, `kernel_config_extra`, `module_failure` | Kustomisasi, sama seperti di atas |
| `kernel_source`, `kernel_toolchain`, `kernel_package`, `config_flavor`, `docker_image`, `kernel_auto`, `delete_source`, `ccache_clear` | `[LANJUT]`, diwarisi dari workflow OPHUB |

`kernel_package=dtbs` tidak membangun modul: modul eksternal/penghapusan diabaikan (warning).

## C. Resep run umum

| Tujuan | Atur |
|---|---|
| Uji tanpa membuang menit | `check_only=true` (semua input lain seperti rencana build sebenarnya) |
| Satu board, kernel resmi | `openwrt_board=s905x3`, `kernel_mode=ophub` |
| Satu board, kernel kustom | `openwrt_board=s905x3`, `kernel_mode=compile`, `openwrt_kernel=6.12.y`, `signature=nama` |
| Varian dari repo profil | `config_profile=https://github.com/me/profil@main:s905x3` (coba dulu dengan `check_only=true`) |
| Ganti board saja (rootfs sama) | ubah `openwrt_board`; rootfs dipakai ulang otomatis |
| Semua board untuk komunitas | `openwrt_board=all` (banyak job; di repo privat cepat menghabiskan menit gratis) |
| Hanya kernel + modul | workflow *Compile kernel (custom)*, lalu image dengan `kernel_mode=release` |
| Mencoba modul baru tanpa risiko | *Compile kernel (custom)*, satu seri, `module_failure=skip`; baca tabel *Modul kernel eksternal* di Job summary |
| Mengulang run yang gagal di akhir | jalankan ulang workflow yang sama; ccache yang tersimpan mempercepat compile |

## D. Judul dan deskripsi run

- **Judul run** (`run-name`) memuat versi OpenWrt, board, kernel, dan signature; `[CEK]` di depan untuk `check_only`,
  `+profil` di belakang bila `config_profile` diisi. Contoh: `OpenWrt latest-stable · s905x3 · compile 6.12.y · -nama · +profil`.
  *Compile kernel*: `Kernel 6.18.y · -nama · kernel_stable`.
  Judul dihitung GitHub **saat tombol Run ditekan** dan hanya bisa membaca input, jadi nilai hasil hitung seperti
  sidik jari rootfs tidak bisa ada di judul.
- **Deskripsi run** ada di halaman run: *Job summary* job `prepare` / `setup` (tabel ringkas + isi `extra_*`,
  `kernel_modules_extra`, `kernel_modules_remove`, `kernel_config_extra`, `uci_defaults_inline`, commit dan isi
  config profile; input yang kosong hanya disebut dalam satu baris) dan anotasi **Rencana run** di bagian atas halaman,
  berisi OpenWrt, jumlah board, signature, dan sidik jari rootfs (dipakai ulang / dibangun). Sidik jari rootfs juga ada di
  nama job `package-*` dan di catatan Release.
''',
    'scripts/check_inputs.py': r'''#!/usr/bin/env python3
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
''',
    'scripts/kernel_config.py': r'''#!/usr/bin/env python3
"""Apply / verify kernel .config fragments on OPHUB kernel config templates (stdlib only).

OPHUB's compile script copies `config-<series>` (e.g. config-6.12) to `.config` before
building. We take the official templates, edit them with a fragment, and hand the
result to the OPHUB action through its `kernel_config` input.

Fragment tokens (file lines or input; separators: newline, semicolon or whitespace)
  CONFIG_FOO=y | CONFIG_FOO=m | CONFIG_FOO=n | CONFIG_FOO="text" | CONFIG_FOO=123
  FOO=m                 (CONFIG_ prefix optional)
  -CONFIG_FOO / -FOO    disable (# CONFIG_FOO is not set)
  6.12:CONFIG_FOO=y     apply only to the 6.12 series (also: 6.18:-FOO)
A line like "# CONFIG_FOO is not set" in the *file* is accepted too.

Sub-commands
  apply   --src DIR --dst DIR [--file F] [--spec S]
  verify  --config FILE --series 6.12 [--file F] [--spec S]
"""
import argparse
import glob
import os
import re
import sys

NOT_SET_RE = re.compile(r"^#\s*(CONFIG_[A-Za-z0-9_]+) is not set\s*$")
SET_RE = re.compile(r"^(CONFIG_[A-Za-z0-9_]+)=(.*)$")
SERIES_RE = re.compile(r"^(\d+\.\d+):(.*)$")
TOKEN_RE = re.compile(r'(?:[^\s"\']|"[^"]*"|\'[^\']*\')+')


def warn(msg):
    print(f"::warning::{msg}")


def die(msg):
    print(f"::error::{msg}", file=sys.stderr)
    sys.exit(1)


def read_file(path):
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    return ""


def parse_fragment(*chunks):
    """Return list of (series_or_None, symbol, value_or_None). None value = disable."""
    items = []
    tokens = []
    for chunk in chunks:
        for line in (chunk or "").splitlines():
            line = line.strip()
            if not line:
                continue
            m = NOT_SET_RE.match(line)
            if m:
                tokens.append("-" + m.group(1))
                continue
            if line.startswith("#"):
                continue
            for part in line.split(";"):
                part = part.strip()
                if not part:
                    continue
                if part.count('"') % 2 or part.count("'") % 2:
                    die(f"Unbalanced quotes in kernel config token: {part!r}")
                tokens += TOKEN_RE.findall(part)
    for tok in tokens:
        series = None
        m = SERIES_RE.match(tok)
        if m:
            series, tok = m.group(1), m.group(2)
        if tok.startswith("-"):
            sym, val = tok[1:], None
        elif "=" in tok:
            sym, val = tok.split("=", 1)
            if val == "n":
                val = None
        else:
            warn(f"Ignoring kernel config token without '=': {tok!r}")
            continue
        if not sym.startswith("CONFIG_"):
            sym = "CONFIG_" + sym
        if not re.match(r"^CONFIG_[A-Za-z0-9_]+$", sym):
            warn(f"Ignoring invalid kernel config symbol: {sym!r}")
            continue
        items.append((series, sym, val))
    return items


def apply_to_text(text, items):
    lines = text.splitlines()
    for _series, sym, val in items:
        pat = re.compile(rf"^(?:# {re.escape(sym)} is not set|{re.escape(sym)}=.*)$")
        lines = [ln for ln in lines if not pat.match(ln)]
        lines.append(f"# {sym} is not set" if val is None else f"{sym}={val}")
    return "\n".join(lines) + "\n"


def cmd_apply(args):
    items = parse_fragment(*[read_file(f) for f in args.file], args.spec)
    os.makedirs(args.dst, exist_ok=True)
    files = sorted(glob.glob(os.path.join(args.src, "config-*")))
    if not files:
        die(f"No config-* templates found in {args.src}")
    for path in files:
        name = os.path.basename(path)
        series = name.replace("config-", "", 1)
        mine = [i for i in items if i[0] in (None, series)]
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        out = apply_to_text(text, mine) if mine else text
        with open(os.path.join(args.dst, name), "w", encoding="utf-8") as fh:
            fh.write(out)
        print(f"apply: {name}: {len(mine)} change(s)")


def cmd_verify(args):
    items = [i for i in parse_fragment(*[read_file(f) for f in args.file], args.spec)
             if i[0] in (None, args.series)]
    cfg = {}
    for line in read_file(args.config).splitlines():
        m = SET_RE.match(line)
        if m:
            cfg[m.group(1)] = m.group(2)
    if not cfg:
        warn(f"{args.config} not readable; skipping kernel config verification.")
        return
    bad = []
    for _s, sym, val in items:
        have = cfg.get(sym)
        if val is None:
            if have not in (None,):
                bad.append(f"{sym} (wanted off, got {have})")
        elif have != val:
            bad.append(f"{sym} (wanted {val}, got {have if have else 'unset'})")
    if bad:
        warn(f"Kernel {args.series}: some options were changed by Kconfig dependencies: " +
             ", ".join(bad))
    else:
        print(f"verify: all {len(items)} kernel option(s) honoured for {args.series}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("apply")
    a.add_argument("--src", required=True)
    a.add_argument("--dst", required=True)
    a.add_argument("--file", action="append", default=[])
    a.add_argument("--spec", default="")
    a.set_defaults(fn=cmd_apply)
    v = sub.add_parser("verify")
    v.add_argument("--config", required=True)
    v.add_argument("--series", required=True)
    v.add_argument("--file", action="append", default=[])
    v.add_argument("--spec", default="")
    v.set_defaults(fn=cmd_verify)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
''',
    'scripts/kernel_ext.py': r'''#!/usr/bin/env python3
"""External kernel module helper (stdlib only).

External module spec (one per line in config/kernel/modules.txt; or ';'
separated in the `kernel_modules_extra` workflow input):

    name | source | ref | subdir | make_args | autoload | patches | kernel

  name       module/project name (letters, digits, . _ -)
  source     git URL (https/git/ssh)  OR  local:<path inside this repo>
  ref        optional branch / tag / commit SHA (git sources only)
  subdir     optional sub directory that contains the Makefile (e.g. src)
  make_args  optional extra make arguments, space separated (KEY=value ...)
             special tokens: @native      = run the project's own Makefile instead of kbuild
                             @ksrc=NAME   = symlink NAME (inside the build dir) -> compiled kernel tree
             Automatic help (kbuild mode, no @native): many vendor drivers (Realtek rtl8189fs, 8821cu,
             r8125 ...) only define `obj-$(CONFIG_CHIP)` and set CONFIG_CHIP=m in the branch of their
             own top-level Makefile that kbuild never runs; `make M=...` then "succeeds" without building
             anything.  The builder therefore adds CONFIG_CHIP=m by itself (see `hints`) and, when kbuild
             still produces no .ko, retries once with the project's own Makefile (as if @native).
  autoload   yes (default) | no  -> add the built .ko names to /etc/modules.d in the image
  patches    optional, space separated list of patches for the MODULE source:
               [CONDITION:]https://host/file.patch      or      [CONDITION:]local:path/in/repo.patch
             CONDITION = kernel version test, e.g.  >=6.12.101   <6.13   >=6.1&<6.12  (AND with &)
             a patch with a CONDITION is applied only when the condition holds for the kernel
             being built (tried with -p1, then -p0)
  kernel     optional CONDITION: build this module only for matching kernels (others skipped)

Shorthand:  name=URL[@ref]

Removal spec (config/kernel/modules-remove.txt or `kernel_modules_remove`):
  module name (e.g. xt_FULLCONENAT) or a glob matched against the path relative to the
  modules dir (e.g. kernel/drivers/net/wireless/ath/*).

Sub-commands: modules | remove | cond | fetch | plan | preflight | hints
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
REF_RE = re.compile(r"^[A-Za-z0-9._/\-]*$")
SUBDIR_RE = re.compile(r"^[A-Za-z0-9._/\-]*$")
ARGS_RE = re.compile(r"^[A-Za-z0-9_=./:@,+\- ]*$")
PATTERN_RE = re.compile(r"^[A-Za-z0-9_.*?/\[\]\-]+$")
GIT_RE = re.compile(r"^(https://|git://|ssh://|git@)")
CMP = r"(?:<=|>=|==|!=|<|>|=)\d+(?:\.\d+){0,2}"
COND_RE = re.compile(rf"^{CMP}(?:&{CMP})*$")
URL_SAFE_RE = re.compile(r"^https://[A-Za-z0-9._~:/?=%+@,\-]+$")
LOCAL_SAFE_RE = re.compile(r"^[A-Za-z0-9._/\-]+$")
MAX_PATCH_BYTES = 2 * 1024 * 1024


def die(msg):
    print(f"::error::{msg}", file=sys.stderr)
    sys.exit(1)


def warn(msg):
    print(f"::warning::{msg}")


class ModuleError(Exception):
    """A problem tied to ONE module (so that module_failure=skip can drop just that module)."""


def drop_modules(ext, failed, why_by_name):
    """Rewrite modules.list without the failed modules and record them in failed.txt."""
    path = os.path.join(ext, "modules.list")
    keep = [m for m in load_modules(path) if m[0] not in failed]
    with open(path, "w", encoding="utf-8") as fh:
        for m in keep:
            fh.write("|".join(m) + "\n")
    with open(os.path.join(ext, "failed.txt"), "a", encoding="utf-8") as fh:
        for n in sorted(failed):
            fh.write(f"{n}: {why_by_name.get(n, 'gagal')}\n")


def read_file(path):
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    return ""


def read_files(paths):
    return "\n".join(read_file(p) for p in (paths or []))


# --------------------------------------------------------------------------- version conditions
def parse_ver(text):
    parts = [int(x) for x in text.split(".")]
    return tuple((parts + [0, 0, 0])[:3]), len(parts)


def cond_match(cond, kver):
    """cond: '>=6.12.101&<6.13' ; kver: tuple (major, minor, sub) or 'X.Y.Z[-suffix]'."""
    if not cond:
        return True
    if isinstance(kver, str):
        m = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", kver)
        if not m:
            raise ValueError(f"bad kernel version {kver!r}")
        kver = (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))
    kver = tuple(kver)
    for part in cond.split("&"):
        m = re.match(r"^(<=|>=|==|!=|<|>|=)(\d+(?:\.\d+){0,2})$", part)
        if not m:
            raise ValueError(f"bad condition {part!r}")
        op, (ver, ncomp) = m.group(1), parse_ver(m.group(2))
        prefix_equal = kver[:ncomp] == ver[:ncomp]
        ok = {"<": kver < ver, "<=": kver <= ver, ">": kver > ver, ">=": kver >= ver,
              "==": prefix_equal, "=": prefix_equal, "!=": not prefix_equal}[op]
        if not ok:
            return False
    return True


def check_cond(cond, what):
    if cond and not COND_RE.match(cond):
        die(f"Invalid kernel condition {cond!r} in {what} (examples: >=6.12.101, <6.13, >=6.1&<6.12)")
    return cond


def split_patch_token(tok):
    """'[COND:]SRC' -> (cond, src)."""
    if tok.startswith("https://") or tok.startswith("local:"):
        return "", tok
    if ":" not in tok:
        die(f"Invalid patch '{tok}': use [CONDITION:]https://... or [CONDITION:]local:path")
    cond, src = tok.split(":", 1)
    return check_cond(cond, f"patch '{tok}'"), src


# --------------------------------------------------------------------------- parsing
def split_entries(*chunks):
    out = []
    for chunk in chunks:
        for line in (chunk or "").splitlines():
            line = re.sub(r"(^|\s)#.*$", "", line)
            for part in line.split(";"):
                part = part.strip()
                if part:
                    out.append(part)
    return out


def parse_module(entry):
    if "|" not in entry:
        if "=" not in entry:
            die(f"Bad module spec {entry!r}: use name|source|ref|subdir|make_args|autoload|patches|kernel "
                f"or name=URL[@ref]")
        name, src = entry.split("=", 1)
        ref = ""
        m = re.match(r"^(.*?)@([A-Za-z0-9._/\-]+)$", src)
        if m and "://" in m.group(1):
            src, ref = m.group(1), m.group(2)
        fields = [name.strip(), src.strip(), ref, "", "", "yes", "", ""]
    else:
        fields = [f.strip() for f in entry.split("|")]
        fields += [""] * (8 - len(fields))
        fields = fields[:8]
        if not fields[5]:
            fields[5] = "yes"
    name, src, ref, subdir, margs, auto, patches, kcond = fields
    if not NAME_RE.match(name):
        die(f"Invalid module name {name!r}")
    if src.startswith("local:"):
        kind, path = "local", src[len("local:"):].strip().strip("/")
        if not path or ".." in path.split("/") or not LOCAL_SAFE_RE.match(path):
            die(f"Invalid local path for module {name!r}: {src!r}")
        src = path
    elif GIT_RE.match(src) or src.endswith(".git"):
        kind = "git"
        if not re.match(r"^[A-Za-z0-9._~:/@%+\-]+$", src):
            die(f"Invalid characters in git URL for module {name!r}")
    else:
        die(f"Module {name!r}: source must be a git URL or local:<path> (got {src!r})")
    if not REF_RE.match(ref):
        die(f"Invalid ref {ref!r} for module {name!r}")
    if not SUBDIR_RE.match(subdir) or ".." in subdir.split("/"):
        die(f"Invalid subdir {subdir!r} for module {name!r}")
    if not ARGS_RE.match(margs):
        die(f"Invalid make args {margs!r} for module {name!r} (shell metacharacters are not allowed)")
    if auto.lower() not in ("yes", "no", "true", "false"):
        die(f"autoload for module {name!r} must be yes or no")
    auto = "yes" if auto.lower() in ("yes", "true") else "no"

    toks = []
    for tok in patches.split():
        cond, psrc = split_patch_token(tok)
        if psrc.startswith("local:"):
            lpath = psrc[len("local:"):].strip("/")
            if not lpath or ".." in lpath.split("/") or not LOCAL_SAFE_RE.match(lpath):
                die(f"Invalid local patch path in module {name!r}: {psrc!r}")
            psrc = "local:" + lpath
        elif not URL_SAFE_RE.match(psrc):
            die(f"Invalid patch URL for module {name!r}: only https:// URLs with safe characters are allowed")
        toks.append((cond + ":" if cond else "") + psrc)
    check_cond(kcond, f"module {name!r} kernel field")
    return [name, kind, src, ref, subdir.strip("/"), " ".join(margs.split()), auto, " ".join(toks), kcond]


def load_modules(path):
    mods = []
    for line in read_file(path).splitlines():
        if line.strip():
            f = line.rstrip("\n").split("|")
            f += [""] * (9 - len(f))
            mods.append(f[:9])
    return mods


def cmd_modules(args):
    entries = split_entries(read_files(args.file), args.spec)
    mods, seen = [], set()
    for e in entries:
        m = parse_module(e)
        if m[0] in seen:
            mods = [x for x in mods if x[0] != m[0]]  # later definition overrides
        seen.add(m[0])
        mods.append(m)
    with open(args.out, "w", encoding="utf-8") as fh:
        for m in mods:
            fh.write("|".join(m) + "\n")
    print(("modules: %d external module(s): " % len(mods)) + ", ".join(m[0] for m in mods) if mods
          else "modules: none")


def cmd_remove(args):
    pats = []
    text = read_files(args.file) + "\n" + (args.spec or "")
    for line in text.splitlines():
        for tok in re.split(r"[\s,;]+", re.sub(r"(^|\s)#.*$", "", line)):
            if not tok:
                continue
            if not PATTERN_RE.match(tok):
                die(f"Invalid removal pattern {tok!r}")
            if tok not in pats:
                pats.append(tok)
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write("\n".join(pats) + ("\n" if pats else ""))
    print(f"remove: {len(pats)} pattern(s)" + (": " + ", ".join(pats) if pats else ""))


def cmd_cond(args):
    try:
        sys.exit(0 if cond_match(args.cond, args.kver) else 1)
    except ValueError as exc:
        die(str(exc))


# --------------------------------------------------------------------------- fetch patches
def looks_like_patch(text):
    return bool(re.search(r"^(diff --git |--- |@{2} )", text, re.M)) and "+++ " in text


def fetch_one(name, idx, tok, pdir, ws):
    cond, src = split_patch_token(tok)
    dest_dir = os.path.join(pdir, name)
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, f"{idx:02d}.patch")
    if src.startswith("local:"):
        path = os.path.realpath(os.path.join(ws, src[len("local:"):]))
        if not path.startswith(ws + os.sep) or not os.path.isfile(path):
            raise ModuleError(f"Module {name}: local patch not found in the repository: {src}")
        with open(path, "rb") as fh:
            data = fh.read()
    else:
        req = urllib.request.Request(src, headers={"User-Agent": "openwrt-stable-ophub"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:  # nosec - https only, validated
                data = resp.read(MAX_PATCH_BYTES + 1)
        except Exception as exc:  # noqa: BLE001
            raise ModuleError(f"Module {name}: cannot download patch {src}: {exc}")
    if len(data) > MAX_PATCH_BYTES:
        raise ModuleError(f"Module {name}: patch {src} is larger than {MAX_PATCH_BYTES // 1024} KiB")
    text = data.decode("utf-8", errors="replace")
    if not looks_like_patch(text):
        raise ModuleError(f"Module {name}: {src} does not look like a unified diff "
                          f"(for GitHub use the 'Raw' URL, not the HTML page)")
    with open(dest, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text if text.endswith("\n") else text + "\n")
    print(f"fetch: {name}/{idx:02d}.patch  cond={cond or 'always'}  <- {src}")


def cmd_fetch(args):
    mods = load_modules(os.path.join(args.ext, "modules.list"))
    pdir = os.path.join(args.ext, "patches")
    shutil.rmtree(pdir, ignore_errors=True)
    ws = os.path.realpath(args.workspace)
    total, failed, why = 0, set(), {}
    for name, _k, _s, _r, _sd, _ma, _au, patches, _kc in mods:
        try:
            for idx, tok in enumerate(patches.split(), 1):
                fetch_one(name, idx, tok, pdir, ws)
                total += 1
        except ModuleError as exc:
            if args.on_fail == "skip":
                print(f"::warning::{exc} -> modul DILEWATI (module_failure=skip)")
                failed.add(name)
                why[name] = str(exc).split(": ", 1)[-1][:160]
            else:
                die(str(exc))
    if failed:
        drop_modules(args.ext, failed, why)
    print(f"fetch: {total} patch file(s)" + (f", {len(failed)} module(s) skipped" if failed else ""))


# --------------------------------------------------------------------------- plan (per kernel tree)
def tree_version(tree):
    mk = read_file(os.path.join(tree, "Makefile"))
    vals = {}
    for key in ("VERSION", "PATCHLEVEL", "SUBLEVEL"):
        m = re.search(rf"^{key}\s*=\s*(\d+)", mk, re.M)
        if not m:
            return None
        vals[key] = int(m.group(1))
    return (vals["VERSION"], vals["PATCHLEVEL"], vals["SUBLEVEL"])


def plan_for(mods, kver):
    """Return (plan lines, report lines) for one kernel version."""
    lines, report = [], []
    for name, kind, src, ref, subdir, margs, auto, patches, kcond in mods:
        if not cond_match(kcond, kver):
            report.append(f"  - {name}: SKIPPED (kernel condition '{kcond}' not met)")
            continue
        use, rep = [], []
        for idx, tok in enumerate(patches.split(), 1):
            cond, _src = split_patch_token(tok)
            if cond_match(cond, kver):
                use.append(f"{idx:02d}.patch")
                rep.append(f"{idx:02d} applied" + (f" ({cond})" if cond else ""))
            else:
                rep.append(f"{idx:02d} skipped ({cond})")
        lines.append("|".join([name, kind, src, ref, subdir, margs, auto, " ".join(use)]))
        report.append(f"  - {name}: build" + (f" | patches: {', '.join(rep)}" if rep else ""))
    return lines, report


def cmd_plan(args):
    mods = load_modules(os.path.join(args.ext, "modules.list"))
    pdir = os.path.join(args.ext, "plan")
    shutil.rmtree(pdir, ignore_errors=True)
    os.makedirs(pdir, exist_ok=True)
    found = 0
    for entry in sorted(os.listdir(args.trees)):
        tree = os.path.join(args.trees, entry)
        kver = tree_version(tree) if os.path.isdir(tree) else None
        if not kver:
            continue
        found += 1
        lines, report = plan_for(mods, kver)
        with open(os.path.join(pdir, entry + ".list"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + ("\n" if lines else ""))
        print("plan: kernel %d.%d.%d (%s)" % (kver[0], kver[1], kver[2], entry))
        print("\n".join(report))
    if not found:
        die(f"No kernel source tree with a readable Makefile found in {args.trees} "
            f"(was delete_source=true?)")


# --------------------------------------------------------------------------- kbuild analysis
# Static (no compiler needed) look at a module directory.  It answers one question that used to be
# discovered only AFTER the 3 hour kernel compile: "will `make -C <kernel> M=<dir> modules` really
# build something?"  Typical trap: obj-$(CONFIG_RTL8189FS) := 8189fs.o while CONFIG_RTL8189FS is only
# set (`export CONFIG_RTL8189FS = m`) in the part of the Makefile that kbuild never executes.
OBJ_M_RE = re.compile(r"^[ \t]*obj-m[ \t]*[:+?]?=[ \t]*\S", re.M)
OBJ_CFG_RE = re.compile(r"^[ \t]*obj-\$\([ \t]*(CONFIG_[A-Za-z0-9_]+)[ \t]*\)[ \t]*[:+?]?=", re.M)
CFG_ASSIGN_RE = re.compile(
    r"^[ \t]*(?:export[ \t]+)?(CONFIG_[A-Za-z0-9_]+)[ \t]*[:?]?=[ \t]*([ymn])[ \t]*(?:#.*)?$", re.M)
NATIVE_HINT_RE = re.compile(r"\b(?:KSRC|KDIR|KERNELDIR|KERNEL_SRC|KERNEL_DIR)\b|^[ \t]*modules[ \t]*:", re.M)


def scan_kbuild(mdir):
    """What kbuild would read in `mdir` (a Kbuild file wins over Makefile).

    Returns {files, primary, obj_m, cfg_syms, assigned, native_hint}.
    """
    names = [n for n in ("Kbuild", "Makefile", "GNUmakefile") if os.path.isfile(os.path.join(mdir, n))]
    info = {"files": names, "primary": None, "obj_m": False, "cfg_syms": [], "assigned": {},
            "native_hint": False}
    if not names:
        return info
    primary = "Kbuild" if "Kbuild" in names else ("Makefile" if "Makefile" in names else names[0])
    info["primary"] = primary
    text = read_file(os.path.join(mdir, primary))
    info["obj_m"] = bool(OBJ_M_RE.search(text))
    for sym in OBJ_CFG_RE.findall(text):
        if sym not in info["cfg_syms"]:
            info["cfg_syms"].append(sym)
    for n in names:
        body = read_file(os.path.join(mdir, n))
        for sym, val in CFG_ASSIGN_RE.findall(body):
            info["assigned"].setdefault(sym, val)
        if NATIVE_HINT_RE.search(body):
            info["native_hint"] = True
    return info


def read_kconfig(path):
    """Kernel .config -> {CONFIG_X: value}; '# CONFIG_X is not set' becomes 'n'."""
    vals = {}
    for line in read_file(path).splitlines():
        m = re.match(r"^(CONFIG_[A-Za-z0-9_]+)=(.*)$", line)
        if m:
            vals[m.group(1)] = m.group(2)
            continue
        m = re.match(r"^# (CONFIG_[A-Za-z0-9_]+) is not set$", line)
        if m:
            vals[m.group(1)] = "n"
    return vals


def find_kbuild_dirs(root, depth=3, limit=6):
    """Directories below `root` whose Kbuild/Makefile declares modules (to suggest `subdir`)."""
    root = os.path.abspath(root)
    found = []
    for base, dirs, _files in os.walk(root):
        rel = os.path.relpath(base, root)
        level = 0 if rel == "." else rel.count(os.sep) + 1
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        if level >= depth:
            dirs[:] = []
        info = scan_kbuild(base)
        if info["obj_m"] or info["cfg_syms"]:
            found.append("." if rel == "." else rel.replace(os.sep, "/"))
    return found[:limit]


def kbuild_hints(mdir, make_args, kconfig=None, root=None):
    """Decide which extra `CONFIG_X=m` arguments a kbuild build needs, and explain problems.

    mdir      module directory (where the Makefile/Kbuild lives)
    make_args the module's make_args field (string)
    kconfig   dict from read_kconfig() of the kernel being built, or None when unknown (preflight)
    root      module repository root (used only to suggest a better `subdir`)

    Returns {"extra": [...], "notes": [...], "problems": [(level, message)], "info": scan_kbuild()}
    where level is 'error' (nothing can possibly build) or 'warn'.
    """
    info = scan_kbuild(mdir)
    toks = (make_args or "").split()
    given = {t.split("=", 1)[0] for t in toks if "=" in t and not t.startswith("@")}
    extra, notes, problems = [], [], []
    res = {"extra": extra, "notes": notes, "problems": problems, "info": info}
    if not info["files"]:
        problems.append(("error", "tidak ada Makefile/Kbuild di folder modul (periksa kolom subdir)"))
        return res
    if "@native" in toks:
        notes.append("mode native (@native): Makefile proyek dijalankan apa adanya")
        return res
    if info["obj_m"]:
        notes.append(f"{info['primary']} mendefinisikan obj-m: tidak perlu CONFIG_*=m tambahan")
        return res
    if info["cfg_syms"]:
        for sym in info["cfg_syms"]:
            if sym in given:
                notes.append(f"obj-$({sym}) sudah dipenuhi oleh make_args")
            elif kconfig is not None and sym in kconfig:
                if kconfig[sym] == "m":
                    notes.append(f"{sym}=m sudah ada di .config kernel")
                else:
                    problems.append(("warn", f"{sym}={kconfig[sym]} berasal dari .config kernel, sehingga objek "
                                             f"tidak dibuat sebagai modul. Isi {sym}=m di make_args bila ingin .ko."))
            else:
                extra.append(f"{sym}=m")
                where = (f"hanya di-set oleh Makefile proyek sendiri ({info['assigned'].get(sym, '?')})"
                         if sym in info["assigned"] else "tidak dikenal kernel")
                notes.append(f"obj-$({sym}) {where} -> builder menambahkan {sym}=m otomatis")
        return res
    # Nothing that declares a module in this directory.
    cands = [c for c in find_kbuild_dirs(root or mdir) if os.path.abspath(os.path.join(root or mdir, c))
             != os.path.abspath(mdir)]
    where = (" Folder yang memuat obj-m: " + ", ".join(cands) + " -> isi kolom subdir dengan salah satunya."
             if cands else "")
    if info["native_hint"]:
        problems.append(("warn",
                         f"{info['primary']} tidak memuat obj-m/obj-$(CONFIG_*) tetapi tampak seperti Makefile "
                         f"native (KSRC/KDIR/modules:). kbuild akan dicoba dulu; bila tidak menghasilkan .ko "
                         f"builder otomatis mencoba Makefile proyek. Tambahkan @native di make_args untuk "
                         f"langsung memakainya.{where}"))
    else:
        problems.append(("error",
                         f"{info['primary']} tidak memuat obj-m maupun obj-$(CONFIG_*) dan bukan Makefile native: "
                         f"folder ini tidak membangun modul kernel.{where}"))
    return res


def cmd_hints(args):
    kc = read_kconfig(args.kconfig) if args.kconfig and os.path.isfile(args.kconfig) else None
    res = kbuild_hints(args.dir, args.args or "", kc, root=args.root or args.dir)
    for note in res["notes"]:
        print(f"hint: {note}", file=sys.stderr)
    for level, msg in res["problems"]:
        print(f"hint[{level}]: {msg}", file=sys.stderr)
    for extra in res["extra"]:
        print(extra)
    # Always exit 0: this command only advises; the caller decides what to do with it.


# --------------------------------------------------------------------------- preflight
def run(cmd, cwd=None, check=True):
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True)


def clone_module(kind, src, ref, dest, workspace):
    if kind == "local":
        shutil.copytree(os.path.join(workspace, src), dest)
        return
    if ref:
        res = run(["git", "clone", "--quiet", "--depth=1", "-b", ref, src, dest], check=False)
        if res.returncode != 0:  # probably a commit SHA
            shutil.rmtree(dest, ignore_errors=True)
            res2 = run(["git", "clone", "--quiet", "--filter=blob:none", src, dest], check=False)
            if res2.returncode != 0:
                shutil.rmtree(dest, ignore_errors=True)
                run(["git", "clone", "--quiet", src, dest])
            run(["git", "checkout", "--quiet", ref], cwd=dest)
    else:
        run(["git", "clone", "--quiet", "--depth=1", src, dest])


def apply_patch(patch_file, workdir):
    last = ""
    for level in ("-p1", "-p0"):
        res = run(["patch", level, "--no-backup-if-mismatch", "-s", "-i", patch_file], cwd=workdir, check=False)
        if res.returncode == 0:
            return level, ""
        last = (res.stdout + res.stderr).strip()
    return None, last[-600:]


def preflight_one(args, ws, tmp, kver, mod):
    name, kind, src, ref, subdir, margs, auto, patches, kcond = mod
    if not cond_match(kcond, kver):
        print(f"preflight: {name}: skipped for series {args.series} (kernel condition '{kcond}')")
        return
    dest = os.path.join(tmp, name)
    try:
        clone_module(kind, src, ref, dest, ws)
    except subprocess.CalledProcessError as exc:
        raise ModuleError(f"Module {name}: cannot fetch source ({src} {ref}): "
                          f"{(exc.stderr or '').strip()[-300:]}")
    notes = []
    for idx, tok in enumerate(patches.split(), 1):
        cond, _s = split_patch_token(tok)
        if not cond_match(cond, kver):
            notes.append(f"patch {idx:02d} not needed for {args.series}")
            continue
        pfile = os.path.abspath(os.path.join(args.ext, "patches", name, f"{idx:02d}.patch"))
        level, msg = apply_patch(pfile, dest)
        if level is None:
            raise ModuleError(
                f"Module {name}: patch {idx:02d} (condition '{cond or 'always'}') does not apply to "
                f"{src} {ref or '(default branch)'} for kernel series {args.series}:\n{msg}\n"
                f"Fix the patch/ref, or restrict it with a kernel condition such as '>=6.12.101:'.")
        notes.append(f"patch {idx:02d} applies ({level})")
    mdir = os.path.join(dest, subdir) if subdir else dest
    has_mk = any(os.path.isfile(os.path.join(mdir, f)) for f in ("Makefile", "Kbuild", "GNUmakefile"))
    if not os.path.isdir(mdir) or not has_mk:
        raise ModuleError(f"Module {name}: no Makefile/Kbuild in '{subdir or '.'}' of the source tree; "
                          f"check the subdir field.")
    toks = margs.split()
    if "@native" in toks and not any(os.path.isfile(os.path.join(mdir, f)) for f in ("Makefile", "GNUmakefile")):
        raise ModuleError(f"Module {name}: @native needs a Makefile in '{subdir or '.'}' "
                          f"(only a Kbuild file was found); remove @native or fix the subdir field.")
    # Will kbuild really build something?  (catches the "rc=0 but 0 .ko" trap before the long compile)
    hint = kbuild_hints(mdir, margs, None, root=dest)
    for level, msg in hint["problems"]:
        if level == "error":
            raise ModuleError(f"Module {name}: {msg}")
        print(f"::warning::Module {name}: {msg}")
    notes.extend(hint["notes"])
    print(f"preflight: {name}: OK" + (" | " + "; ".join(notes) if notes else ""))


def cmd_preflight(args):
    mods = load_modules(os.path.join(args.ext, "modules.list"))
    m = re.match(r"^(\d+)\.(\d+)", args.series or "")
    if not m or not mods:
        print("preflight: nothing to check")
        return
    kver = (int(m.group(1)), int(m.group(2)), 999)  # newest of the series (kernel_auto=true)
    ws = os.path.realpath(args.workspace)
    tmp = tempfile.mkdtemp(prefix="preflight-")
    failed, why, errors = set(), {}, []
    try:
        for mod in mods:
            try:
                preflight_one(args, ws, tmp, kver, mod)
            except ModuleError as exc:
                if args.on_fail == "skip":
                    print(f"::warning::{exc} -> modul DILEWATI (module_failure=skip)")
                    failed.add(mod[0])
                    why[mod[0]] = str(exc).split(": ", 1)[-1].splitlines()[0][:160]
                else:
                    print(f"::error::{exc}")
                    errors.append(mod[0])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if failed:
        drop_modules(args.ext, failed, why)
    if errors:
        sys.exit(1)


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("modules")
    m.add_argument("--file", action="append", default=[])
    m.add_argument("--spec", default="")
    m.add_argument("--out", required=True)
    m.set_defaults(fn=cmd_modules)
    r = sub.add_parser("remove")
    r.add_argument("--file", action="append", default=[])
    r.add_argument("--spec", default="")
    r.add_argument("--out", required=True)
    r.set_defaults(fn=cmd_remove)
    c = sub.add_parser("cond")
    c.add_argument("--cond", required=True)
    c.add_argument("--kver", required=True)
    c.set_defaults(fn=cmd_cond)
    f = sub.add_parser("fetch")
    f.add_argument("--ext", required=True)
    f.add_argument("--workspace", required=True)
    f.add_argument("--on-fail", choices=["stop", "skip"], default="stop")
    f.set_defaults(fn=cmd_fetch)
    p = sub.add_parser("plan")
    p.add_argument("--ext", required=True)
    p.add_argument("--trees", required=True)
    p.set_defaults(fn=cmd_plan)
    pf = sub.add_parser("preflight")
    pf.add_argument("--ext", required=True)
    pf.add_argument("--series", default="")
    pf.add_argument("--workspace", required=True)
    pf.add_argument("--on-fail", choices=["stop", "skip"], default="stop")
    pf.set_defaults(fn=cmd_preflight)
    h = sub.add_parser("hints", help="extra CONFIG_X=m arguments a kbuild build of one module needs")
    h.add_argument("--dir", required=True, help="module directory (Makefile/Kbuild)")
    h.add_argument("--root", default="", help="module repository root (only used for subdir suggestions)")
    h.add_argument("--kconfig", default="", help="kernel .config of the tree being built")
    h.add_argument("--args", default="", help="the module's make_args field")
    h.set_defaults(fn=cmd_hints)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
''',
    'scripts/kernel_modules_build.sh': r'''#!/bin/bash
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
''',
    'scripts/kernel_post.sh': r'''#!/bin/bash
#==============================================================================
# kernel_post.sh - host side post-processing after the OPHUB kernel compile.
#   1. build external modules inside the (still running) OPHUB container
#   2. verify requested kernel options survived Kconfig
#   3. repack kernel tarballs (remove modules, add external ones, depmod, sha256sums)
#   4. optional cleanup of the kernel source trees we kept alive for step 1
#
# A failing external module no longer aborts silently: the result table, the advice and the tail of
# the build log are written to the job summary BEFORE the step fails (module_failure=stop), so the
# problem is readable without scrolling a multi-megabyte log.  The compile itself is not lost: the
# composite action saves ccache with `if: always()`, so a re-run recompiles the kernel from cache.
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

# Markdown report of the external module build for the job summary (no-op outside GitHub Actions).
write_ext_summary() {
    [[ -n "${GITHUB_STEP_SUMMARY:-}" && -s "${EXT}/results.txt" ]] || return 0
    {
        echo "### Modul kernel eksternal"
        echo
        echo "| Status | Modul | Kernel | Mode build | Hasil |"
        echo "|---|---|---|---|---|"
        while IFS='|' read -r st kv nm md detail; do
            [[ -n "${st}" ]] || continue
            if [[ "${st}" == "ok" ]]; then
                echo "| OK | ${nm} | ${kv} | ${md} | ${detail} |"
            else
                echo "| GAGAL | ${nm} | ${kv} | ${md} | ${detail} |"
            fi
        done <"${EXT}/results.txt"
        echo
        local f
        for f in "${EXT}"/logs/*.hint; do
            [[ -f "${f}" ]] || continue
            echo "**$(head -n1 "${f}")**"
            echo
            tail -n +2 "${f}"
            echo
            local lg="${f%.hint}.log"
            if [[ -s "${lg}" ]]; then
                echo "<details><summary>25 baris terakhir log build</summary>"
                echo
                echo '```'
                tail -n 25 "${lg}"
                echo '```'
                echo
                echo "</details>"
                echo
            fi
        done
    } >>"${GITHUB_STEP_SUMMARY}" 2>/dev/null || true
}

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
        cp -f "${SCRIPT_DIR}/kernel_ext.py" "${EXT}/kernel_ext.py" # used inside the container for `hints`
        # Decide, per compiled kernel, which modules to build and which patches to apply.
        python3 "${SCRIPT_DIR}/kernel_ext.py" plan --ext "${EXT}" --trees "${BUILD_ROOT}/compile-kernel/kernel"
        echo "::group::Build external kernel modules"
        ext_rc=0
        docker exec \
            -e KSRC_ROOT="${CPATH}/kernel" -e EXT_DIR="${CPATH}/ext" \
            -e SIGN="${sign}" -e TOOLCHAIN="${KERNEL_TOOLCHAIN:-gcc}" \
            -e EXT_ALLOW_FAIL="$([[ "${MODULE_FAILURE:-stop}" == "skip" ]] && echo true || echo false)" \
            "${CONTAINER}" bash "${CPATH}/ext/kernel_modules_build.sh" || ext_rc=$?
        echo "::endgroup::"
        write_ext_summary
        if [[ ${ext_rc} -ne 0 ]]; then
            echo "::error::Modul eksternal gagal dibangun (module_failure=stop): $(tr '\n' ' ' <"${EXT}/failed.txt" 2>/dev/null)"
            echo "Kernel OPHUB sendiri sudah selesai dikompilasi. ccache disimpan walau job gagal, jadi setelah modul"
            echo "diperbaiki (make_args / patch / subdir di config/kernel/modules.txt) re-run akan jauh lebih cepat."
            echo "Ingin tetap mendapat kernel tanpa modul yang bermasalah? Jalankan dengan module_failure=skip."
            exit "${ext_rc}"
        fi
        if [[ -s "${EXT}/failed.txt" ]]; then
            echo "::warning::Modul gagal dibangun dan DILEWATI (module_failure=skip): $(tr '\n' ' ' <"${EXT}/failed.txt")"
        fi
    fi

    # Verify kernel options requested through the config fragment (best effort, warnings only)
    if [[ -d "${BUILD_ROOT}/compile-kernel/kernel" ]]; then
        for tree in "${BUILD_ROOT}"/compile-kernel/kernel/*/; do
            [[ -f "${tree}.config" ]] || continue
            ver="$(grep -m1 -oE '^# Linux/arm64 [0-9]+\.[0-9]+' "${tree}.config" | awk '{print $3}' || true)"
            [[ -n "${ver}" ]] || continue
            python3 "${SCRIPT_DIR}/kernel_config.py" verify --config "${tree}.config" --series "${ver}" \
                --file "${WORKSPACE}/config/kernel/config.fragment" \
                --spec="${KERNEL_CONFIG_EXTRA:-}" || true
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
sudo rm -rf "${EXT}/work" "${EXT}/src" || true
ls -lh "${OUTDIR}" || true
''',
    'scripts/kernel_prepare.sh': r'''#!/bin/bash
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
rm -rf "${EXT}/stage" "${EXT}/work" "${EXT}/modules.list" "${EXT}/remove.list" "${EXT}/failed.txt" "${EXT}/plan"

#---- external modules + removal list (order: config file, then workflow input) --------
python3 "${SCRIPT_DIR}/kernel_ext.py" modules --file "${CFG}/modules.txt" \
    --spec="${KERNEL_MODULES_EXTRA:-}" --out "${EXT}/modules.list"
python3 "${SCRIPT_DIR}/kernel_ext.py" remove --file "${CFG}/modules-remove.txt" \
    --spec="${KERNEL_MODULES_REMOVE:-}" --out "${EXT}/remove.list"

while IFS='|' read -r name kind src _rest; do
    [[ "${kind:-}" == "local" ]] || continue
    [[ -d "${WORKSPACE}/${src}" ]] || { echo "::error::Local module source not found: ${src}"; exit 1; }
    rm -rf "${EXT}/src/${name}"
    cp -a "${WORKSPACE}/${src}" "${EXT}/src/${name}"
done <"${EXT}/modules.list"

need_ext_build="false"
need_post="false"
ON_FAIL="${MODULE_FAILURE:-stop}"
if [[ -s "${EXT}/modules.list" ]]; then
    # Patches: download / copy now and test them against the module sources BEFORE the long compile.
    python3 "${SCRIPT_DIR}/kernel_ext.py" fetch --ext "${EXT}" --workspace "${WORKSPACE}" --on-fail "${ON_FAIL}"
    if [[ "${SKIP_PREFLIGHT:-false}" != "true" ]]; then
        python3 "${SCRIPT_DIR}/kernel_ext.py" preflight --ext "${EXT}" --series "${KERNEL_SERIES:-}" \
            --workspace "${WORKSPACE}" --on-fail "${ON_FAIL}"
    fi
fi
# (in "skip" mode failing modules were dropped from the list above)
[[ -s "${EXT}/modules.list" ]] && need_ext_build="true" && need_post="true"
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
        --file "${frag_file}" --spec="${KERNEL_CONFIG_EXTRA:-}"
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
''',
    'scripts/kernel_repack.py': r'''#!/usr/bin/env python3
"""Repack OPHUB kernel outputs after compilation (stdlib only; needs tar, depmod, dpkg-deb).

For every <version>.tar.gz in --output (skipping deb-*.tar.gz):
  1. unpack, find modules-<kname>.tar.gz
  2. delete modules that match the removal patterns            (done first)
  3. merge external modules into <moddir>/kernel/extra/<name>/ (then add)
     NOTE: OPHUB `remake` requires exactly 1 top-level directory (`kernel/`) inside
     /lib/modules/<kname>/, then symlinks all `*.ko` recursively to the root of <kname>/.
     Putting extra modules under `kernel/extra/` satisfies `remake` AND `depmod`.
  4. run depmod so modules.dep/alias include the changes
  5. repack modules tarball, refresh sha256sums, repack the outer archive
  6. write <version>.ext-modules.txt  (kname|name|autoload|mod1,mod2) for the image builder
Optionally also patches linux-image*.deb inside deb-<version>.tar.gz.

Run with sudo when the output directory was created by the Docker container (root-owned).
"""
import argparse
import fnmatch
import glob
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile


def log(msg):
    print(msg, flush=True)


def warn(msg):
    print(f"::warning::{msg}", flush=True)


def die(msg):
    print(f"::error::{msg}", file=sys.stderr)
    sys.exit(1)


def sh(cmd, cwd=None, check=True):
    return subprocess.run(cmd, cwd=cwd, check=check, capture_output=True, text=True)


def norm(name):
    return name.replace("-", "_")


def load_patterns(path):
    if not path or not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [ln.strip() for ln in fh if ln.strip()]


def matches(rel, pats):
    base = os.path.basename(rel)
    mod = re.sub(r"\.ko(\.\w+)?$", "", base) if re.search(r"\.ko(\.\w+)?$", base) else None
    for p in pats:
        if "/" in p or any(c in p for c in "*?["):
            if fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, p.rstrip("/") + "/*"):
                return True
        elif mod is not None and norm(mod) == norm(p):
            return True
    return False


def remove_modules(moddir, pats):
    if not pats:
        return 0
    removed = 0
    for root, _dirs, files in os.walk(moddir):
        for f in files:
            full = os.path.join(root, f)
            rel = os.path.relpath(full, moddir)
            if os.path.islink(full) and not f.endswith(".ko"):
                continue
            if rel.startswith("modules.") or not re.search(r"\.ko(\.\w+)?$", f):
                continue
            if matches(rel, pats):
                os.remove(full)
                removed += 1
    return removed


def merge_extra(stage_k, moddir):
    src = os.path.join(stage_k, "extra")
    if not os.path.isdir(src):
        return 0
    n = 0
    # Place under kernel/extra/ so /lib/modules/<kname>/ keeps a single top-level dir (`kernel/`).
    for root, _d, files in os.walk(src):
        for f in files:
            rel = os.path.relpath(os.path.join(root, f), src)
            dst = os.path.join(moddir, "kernel", "extra", rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(os.path.join(root, f), dst)
            n += 1
    return n


def run_depmod(base, kname):
    exe = shutil.which("depmod") or ("/sbin/depmod" if os.path.isfile("/sbin/depmod") else None)
    if not exe:
        warn("depmod not found: modules.dep was NOT regenerated; extra modules may not autoload.")
        return False
    res = sh([exe, "-a", "-b", base, kname], check=False)
    if res.returncode != 0:
        warn(f"depmod returned {res.returncode}: {res.stderr.strip()[:300]}")
        return False
    log(f"{kname}: depmod updated modules.dep/alias")
    return True


def tar_extract(archive, dest):
    os.makedirs(dest, exist_ok=True)
    sh(["tar", "-xzf", archive, "-C", dest])


def tar_create(archive, base_dir, names):
    tmp = archive + ".new"
    sh(["tar", "--owner=0", "--group=0", "-czf", tmp, "-C", base_dir] + names)
    os.replace(tmp, archive)


def write_sha256sums(directory, suffix=".tar.gz"):
    files = sorted(f for f in os.listdir(directory) if f.endswith(suffix))
    lines = []
    for f in files:
        h = hashlib.sha256()
        with open(os.path.join(directory, f), "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        lines.append(f"{h.hexdigest()}  {f}")
    with open(os.path.join(directory, "sha256sums"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def read_stage_manifest(stage_k):
    path = os.path.join(stage_k, "manifest.txt")
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return [ln.strip() for ln in fh if ln.strip()]
    return []


def process_modules_tree(root_for_depmod, moddir, kname, pats, stage_k):
    removed = remove_modules(moddir, pats)
    added = merge_extra(stage_k, moddir)
    if removed or added:
        run_depmod(root_for_depmod, kname)
    return removed, added


def repack_kernel_archive(path, pats, stage, manifest_dir):
    work = tempfile.mkdtemp(prefix="kernel-repack-")
    try:
        tar_extract(path, work)
        tops = [d for d in os.listdir(work) if os.path.isdir(os.path.join(work, d))]
        if len(tops) != 1:
            warn(f"{os.path.basename(path)}: unexpected layout {tops}; skipped.")
            return None
        vdir = os.path.join(work, tops[0])
        mods = glob.glob(os.path.join(vdir, "modules-*.tar.gz"))
        if len(mods) != 1:
            warn(f"{os.path.basename(path)}: modules tarball not found; skipped.")
            return None
        mod_tar = mods[0]
        kname = os.path.basename(mod_tar)[len("modules-"):-len(".tar.gz")]
        mroot = os.path.join(work, "_m")
        tar_extract(mod_tar, os.path.join(mroot, "lib", "modules"))
        moddir = os.path.join(mroot, "lib", "modules", kname)
        if not os.path.isdir(moddir):
            warn(f"{kname}: expected {moddir} inside modules tarball; skipped.")
            return None
        stage_k = os.path.join(stage, kname)
        removed, added = process_modules_tree(mroot, moddir, kname, pats, stage_k)
        log(f"{kname}: removed {removed} module file(s), added {added} external .ko")
        if removed or added:
            tar_create(mod_tar, os.path.join(mroot, "lib", "modules"), [kname])
            write_sha256sums(vdir)
            tar_create(path, work, [tops[0]])
        manifest = [f"{kname}|{ln}" for ln in read_stage_manifest(stage_k)]
        if manifest_dir:
            mpath = os.path.join(manifest_dir, f"{tops[0]}.ext-modules.txt")
            with open(mpath, "w", encoding="utf-8") as fh:
                fh.write("\n".join(manifest) + ("\n" if manifest else ""))
        return kname
    finally:
        shutil.rmtree(work, ignore_errors=True)


def repack_debs(path, kname, pats, stage):
    if not shutil.which("dpkg-deb"):
        warn("dpkg-deb not found; deb package left unchanged.")
        return
    work = tempfile.mkdtemp(prefix="deb-repack-")
    try:
        tar_extract(path, work)
        changed = False
        for deb in glob.glob(os.path.join(work, "**", "linux-image*.deb"), recursive=True):
            ddir = os.path.join(work, "_d")
            shutil.rmtree(ddir, ignore_errors=True)
            sh(["dpkg-deb", "-R", deb, ddir])
            moddir = None
            for cand in ("usr/lib/modules", "lib/modules"):
                p = os.path.join(ddir, cand, kname)
                if os.path.isdir(p):
                    moddir = p
                    break
            if not moddir:
                warn(f"{os.path.basename(deb)}: modules dir for {kname} not found; unchanged.")
                continue
            removed = remove_modules(moddir, pats)
            added = merge_extra(os.path.join(stage, kname), moddir)
            if removed or added:
                shim = tempfile.mkdtemp(prefix="depmod-shim-")
                try:
                    os.makedirs(os.path.join(shim, "lib", "modules"))
                    os.symlink(moddir, os.path.join(shim, "lib", "modules", kname))
                    run_depmod(shim, kname)
                finally:
                    shutil.rmtree(shim, ignore_errors=True)
                sh(["dpkg-deb", "--build", "--root-owner-group", "-Zxz", ddir, deb + ".new"])
                os.replace(deb + ".new", deb)
                if os.path.isfile(os.path.join(os.path.dirname(deb), "sha256sums")):
                    write_sha256sums(os.path.dirname(deb), ".deb")
                changed = True
        if changed:
            names = [d for d in os.listdir(work) if d != "_d"]
            shutil.rmtree(os.path.join(work, "_d"), ignore_errors=True)
            tar_create(path, work, names)
            log(f"{os.path.basename(path)}: linux-image deb updated")
    except subprocess.CalledProcessError as exc:
        warn(f"deb repack failed for {os.path.basename(path)}: {exc.stderr.strip()[:300] if exc.stderr else exc}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", required=True, help="directory with <version>.tar.gz files")
    ap.add_argument("--stage", default="", help="stage dir with <kname>/extra and manifest.txt")
    ap.add_argument("--remove-file", default="")
    ap.add_argument("--manifest-dir", default="")
    ap.add_argument("--no-debs", action="store_true")
    args = ap.parse_args()

    pats = load_patterns(args.remove_file)
    stage = args.stage or os.path.join(args.output, "_nostage")
    archives = sorted(p for p in glob.glob(os.path.join(args.output, "*.tar.gz"))
                      if not os.path.basename(p).startswith("deb-"))
    if not archives:
        die(f"No kernel archives found in {args.output}")
    for arc in archives:
        log(f"== {os.path.basename(arc)}")
        kname = repack_kernel_archive(arc, pats, stage, args.manifest_dir or args.output)
        if kname and not args.no_debs:
            ver = os.path.basename(arc)[:-len(".tar.gz")]
            for deb_tar in glob.glob(os.path.join(args.output, f"deb-{ver}*.tar.gz")):
                repack_debs(deb_tar, kname, pats, stage)
    log("repack: done")


if __name__ == "__main__":
    main()
''',
    'scripts/openwrt-build.sh': r'''#!/bin/bash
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
''',
    'scripts/openwrt_config.py': r'''#!/usr/bin/env python3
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
''',
    'scripts/ophub_commits.py': r'''#!/usr/bin/env python3
"""Record which OPHUB commits this run is built on (stdlib only).

Workflows call the OPHUB actions at `@main`, so every run uses the newest OPHUB. To make a build
traceable (and a sudden breakage explainable) the head commit of each OPHUB repository is written to
the job summary and exposed as the output `commits`.

    ophub_commits.py owner/repo [owner/repo ...]  [--extra-url URL[@branch]]
Env: OPHUB_BASE_URL (default https://github.com/) allows tests with local repositories.
"""
import os
import subprocess
import sys


def head_sha(url, branch="main"):
    try:
        out = subprocess.run(["git", "ls-remote", url, f"refs/heads/{branch}"], check=True,
                             capture_output=True, text=True, timeout=90).stdout
        return out.split()[0] if out.strip() else "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def main():
    args = sys.argv[1:]
    extra = []
    while "--extra-url" in args:
        i = args.index("--extra-url")
        extra.append(args[i + 1])
        del args[i:i + 2]
    base = os.environ.get("OPHUB_BASE_URL", "https://github.com/")
    rows = []
    for slug in args:
        rows.append((slug, "main", head_sha(base + slug + ("" if base.startswith("file") else ".git"))))
    for item in extra:
        url, _, br = item.partition("@")
        slug = url.rstrip("/").removesuffix(".git").split("github.com/")[-1]
        rows.append((slug, br or "main", head_sha(url, br or "main")))
    line = "; ".join(f"{slug}@{sha[:7]}" for slug, _b, sha in rows)
    print("OPHUB commits used by this run: " + line)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"commits={line}\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("### Commit OPHUB yang dipakai\n")
            fh.write("(workflow memakai `@main`; catat ini bila build tiba-tiba berubah/rusak)\n")
            for slug, br, sha in rows:
                fh.write(f"- `{slug}` ({br}): `{sha}`\n")


if __name__ == "__main__":
    main()
''',
    'scripts/resolve_openwrt_ref.py': r'''#!/usr/bin/env python3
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
''',
    'scripts/rootfs_cache.py': r'''#!/usr/bin/env python3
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
''',
    'scripts/select_boards.py': r'''#!/usr/bin/env python3
"""Select and filter OPHUB boards, then split them into matrix chunks (stdlib only).

The selector grammar mirrors OPHUB `remake -b`:
  all | amlogic|rockchip|allwinner [N | A_B] | firstN | lastN | rangeA_B |
  explicit board names separated by comma / underscore / space / semicolon.

Because this repository builds with *custom or self-hosted kernels* in some modes, the
list is additionally filtered so `remake` never aborts on an unsupported board:
  * kernel_mode compile/release  -> only boards whose KERNEL_TAGS tag is "stable"
    (these are the boards that accept the replaced common-kernel tag).
  * boards that only support kernel series that were not requested are dropped.

Environment / arguments:
  --db FILE          model_database.conf from the OPHUB openwrt repo
  --spec STR         board selector (default: all)
  --kernels STR      kernel list as used by OPHUB, e.g. 6.12.y_6.18.y
  --mode STR         compile | release | ophub
  --auto STR         auto_kernel flag (true/false), only relevant for ophub mode
  --per-job N        boards per package job (default 25)
"""
import argparse
import json
import os
import re
import sys

DEFAULT_TAG = "stable"
KERNELS_5XY = ["5.10", "5.15"]
KERNELS_6XY = ["6.1", "6.6", "6.12", "6.18"]


def load_upstream_env():
    """Mirror constants from OPHUB remake (written by tools/sync_ophub.py)."""
    global DEFAULT_TAG, KERNELS_5XY, KERNELS_6XY
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ophub-upstream.env")
    if not os.path.isfile(path):
        return
    env = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            m = re.match(r"^([A-Z0-9_]+)='(.*)'\s*$", line.strip())
            if m:
                env[m.group(1)] = m.group(2)
    DEFAULT_TAG = env.get("OPHUB_DEFAULT_TAGS", DEFAULT_TAG) or DEFAULT_TAG
    if env.get("OPHUB_SPECIFIC_5XY"):
        KERNELS_5XY = [x[:-2] if x.endswith(".y") else x for x in env["OPHUB_SPECIFIC_5XY"].split()]
    if env.get("OPHUB_SPECIFIC_6XY"):
        KERNELS_6XY = [x[:-2] if x.endswith(".y") else x for x in env["OPHUB_SPECIFIC_6XY"].split()]


def warn(msg):
    print(f"::warning::{msg}")


def die(msg):
    print(f"::error::{msg}", file=sys.stderr)
    sys.exit(1)


def clean(line):
    line = re.sub(r"NA|NULL", "", line)
    return re.sub(r" +", "", line)


def load_db(path):
    rows = []
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.rstrip("\n")
            if not raw.strip() or raw.lstrip().startswith("#"):
                continue
            cols = clean(raw).split(":")
            if len(cols) < 15:
                continue
            rows.append({
                "id": cols[0], "tags": cols[8], "platform": cols[9],
                "board": cols[13], "build": cols[14],
            })
    return rows


def series_of(kernels):
    out = []
    for item in re.split(r"[_,\s;]+", kernels.strip()):
        if not item:
            continue
        m = re.match(r"^(\d+\.\d+)(\.\w+)?$", item)
        if not m:
            die(f"Invalid kernel item '{item}' (expected like 6.12.y).")
        if m.group(1) not in out:
            out.append(m.group(1))
    return out


def board_series(tag_value, requested):
    """Which requested kernel series can this tag/value serve?"""
    value = tag_value.split("/", 1)[1] if "/" in tag_value else "all"
    if value == "all":
        return list(requested)
    allowed = []
    for item in value.split("_"):
        if item == "5.x.y":
            allowed += KERNELS_5XY
        elif item == "6.x.y":
            allowed += KERNELS_6XY
        else:
            m = re.match(r"^(\d+\.\d+)", item)
            if m:
                allowed.append(m.group(1))
    return [s for s in requested if s in allowed]


def slice_range(items, start, end):
    return items[start:end]


def select(rows, spec):
    yes_boards = sorted({r["board"] for r in rows if r["build"] == "yes"})
    spec = (spec or "all").strip()
    if spec == "all":
        return yes_boards
    m = re.match(r"^(amlogic|rockchip|allwinner)(\d+_\d+|\d+)?$", spec)
    if m:
        name, rng = m.group(1), m.group(2)
        boards = sorted({r["board"] for r in rows if r["build"] == "yes" and r["platform"] == name})
        if rng:
            if "_" in rng:
                a, b = (int(x) for x in rng.split("_"))
                boards = slice_range(boards, a, b)
            else:
                boards = boards[: int(rng)]
        return boards
    m = re.match(r"^(first|last)(\d+)$", spec)
    if m:
        n = int(m.group(2))
        return yes_boards[:n] if m.group(1) == "first" else yes_boards[-n:]
    m = re.match(r"^range(\d+)_(\d+)$", spec)
    if m:
        return slice_range(yes_boards, int(m.group(1)), int(m.group(2)))
    names = []
    for item in re.split(r"[,_\s;]+", spec):
        if item and item not in names:
            names.append(item)
    known = {r["board"] for r in rows}
    unknown = [n for n in names if n not in known]
    if unknown:
        sample = ", ".join(sorted(known)[:12])
        die("Unknown board(s): " + ", ".join(unknown) + f". Examples of valid names: {sample} ...")
    return names


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--spec", default="all")
    ap.add_argument("--kernels", default="6.12.y_6.18.y")
    ap.add_argument("--mode", default="compile", choices=["compile", "release", "ophub"])
    ap.add_argument("--auto", default="true")
    ap.add_argument("--per-job", type=int, default=int(os.environ.get("BOARDS_PER_JOB", "25")))
    ap.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY", ""))
    args = ap.parse_args()
    load_upstream_env()

    rows = load_db(args.db)
    if not rows:
        die(f"No boards found in {args.db}")
    requested = series_of(args.kernels)
    selected = select(rows, args.spec)
    if not selected:
        die("Board selector produced an empty list.")

    first_row = {}
    for r in rows:
        first_row.setdefault(r["board"], r)

    custom_kernels = args.mode in ("compile", "release") or (
        args.mode == "ophub" and args.auto.lower() not in ("true", "yes"))
    keep, skipped = [], []
    for b in selected:
        row = first_row.get(b)
        if not row:
            skipped.append((b, "not found in database"))
            continue
        tag = row["tags"].split("/", 1)[0]
        if custom_kernels and tag != DEFAULT_TAG:
            skipped.append((b, f"uses vendor kernel tag '{tag}' (not available for this kernel mode)"))
            continue
        if tag == DEFAULT_TAG and not board_series(row["tags"], requested):
            skipped.append((b, f"supports {row['tags']} but requested {'/'.join(requested)}"))
            continue
        keep.append(b)

    if not keep:
        die("No board is left after filtering. Skipped: " +
            "; ".join(f"{b} ({why})" for b, why in skipped[:10]))

    for b, why in skipped:
        print(f"skip {b}: {why}")
    chunks = [keep[i:i + args.per_job] for i in range(0, len(keep), args.per_job)]
    matrix = {"include": [
        {"chunk": i + 1, "boards": "_".join(c), "count": len(c)} for i, c in enumerate(chunks)]}
    print(f"selected={len(selected)} kept={len(keep)} skipped={len(skipped)} chunks={len(chunks)}")

    outputs = {
        "boards": "_".join(keep),
        "board_count": str(len(keep)),
        "board_matrix": json.dumps(matrix, separators=(",", ":")),
        "kernel_series": " ".join(requested),
    }
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as fh:
            for k, v in outputs.items():
                fh.write(f"{k}={v}\n")
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(f"### Boards\n- Selected by spec `{args.spec}`: **{len(selected)}**\n"
                     f"- Will build: **{len(keep)}** in **{len(chunks)}** job(s)\n")
            if skipped:
                fh.write(f"- Skipped: **{len(skipped)}**\n")
                for b, why in skipped[:40]:
                    fh.write(f"  - `{b}`: {why}\n")
    if not target:
        print(json.dumps(outputs, indent=1))


if __name__ == "__main__":
    main()
''',
    '.github/workflows/ci.yml': r'''name: CI (tes dan pemeriksaan statis)

# Pemeriksaan murah (sekitar 1 menit) untuk skrip yang menjalankan build sungguhan. Tanpa ini, kesalahan
# di skrip modul / diagnosis baru ketahuan setelah build GitHub Actions berjam-jam.
#   - tes unit (tests/): analisis Makefile modul, build modul memakai kbuild mini, diagnosis log OpenWrt
#   - sintaks bash/python dan YAML semua workflow
# Jalankan lokal:  python3 -m unittest discover -s tests -v

on:
  push:
    paths:
      - "scripts/**"
      - "tests/**"
      - "tools/**"
      - ".github/**"
      - "config/kernel/modules.txt"
  pull_request:
    paths:
      - "scripts/**"
      - "tests/**"
      - "tools/**"
      - ".github/**"
      - "config/kernel/modules.txt"
  workflow_dispatch:

permissions:
  contents: read

jobs:
  tests:
    name: Tes unit dan pemeriksaan statis
    runs-on: @@RUNS_ON_OPENWRT@@
    if: ${{ github.event.repository.owner.id == github.event.sender.id }}
    timeout-minutes: 15
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

      - name: Unit tests
        run: python3 -m unittest discover -s tests -v

      - name: Syntax check (bash, python, YAML)
        run: |
          set -e
          for f in scripts/*.sh; do bash -n "${f}"; done
          python3 -m py_compile scripts/*.py tools/*.py tests/*.py
          python3 -c "import yaml" 2>/dev/null || sudo apt-get install -y -qq python3-yaml
          python3 - <<'PY'
          import glob, yaml
          files = glob.glob(".github/**/*.yml", recursive=True)
          for f in files:
              yaml.safe_load(open(f, encoding="utf-8"))
          print(f"{len(files)} YAML file(s) parsed OK")
          PY

      - name: Parse the module list
        run: python3 scripts/kernel_ext.py modules --file config/kernel/modules.txt --out "${RUNNER_TEMP}/modules.list"
''',
    'scripts/openwrt_diag.py': r'''#!/usr/bin/env python3
"""Explain a failed OpenWrt build from the captured `make` logs (stdlib only).

An OpenWrt compile writes tens of thousands of lines; the one that matters ("which package failed and
why") is easy to miss.  This script reads the logs written by `openwrt-build.sh compile`
(make.log = parallel attempt, make-retry.log = `make -j1 V=s` attempt), finds the failed package(s) and
the first compiler error of each, adds advice that is specific to this builder, prints it and appends it
to the job summary.

  openwrt_diag.py --log make.log [--log make-retry.log] [--summary FILE] [--packages-file packages.txt]

Exit code is always 0 (it only reports); the failing step already failed the job.
"""
import argparse
import os
import re
import sys

TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ")  # GitHub raw log timestamp (when a downloaded log is fed in)
FAIL_RE = re.compile(r"^\s*ERROR: ((?:package|target|toolchain|tools)/\S+) failed to build\.")
CC_ERR_RE = re.compile(r"^(\S+\.(?:c|h|cc|cpp|S)):(\d+):(\d+): (?:fatal )?error: (.*)$")
MAKE_ERR_RE = re.compile(r"make\[\d+\]: \*\*\* \[([^\]]*)\] Error (\d+)")
TAIL_LINES = 12


def read_lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return [TS_RE.sub("", ln.rstrip("\n")) for ln in fh]
    except OSError:
        return []


def analyse(lines):
    """Return one record per failed package: {path, name, errors, other, tail, chunk}.

    A package can fail twice in one log (parallel build, then the `-j1 V=s` retry). Only the verbose retry
    shows the compiler output, so the occurrence that carries compiler errors wins (ties: the last one).
    """
    best = {}
    for i, ln in enumerate(lines):
        m = FAIL_RE.match(ln)
        if not m:
            continue
        path = m.group(1)
        window = lines[max(0, i - 400):i]
        name = path.rsplit("/", 1)[-1]
        begin = 0
        # the build of the failing package starts at its last "Entering directory '<...>/<name>'" line
        for j in range(len(window) - 1, -1, -1):
            if "Entering directory" in window[j] and f"/{name}'" in window[j]:
                begin = j
                break
        chunk = window[begin:]
        errors = [c.group(0) for c in (CC_ERR_RE.match(x) for x in chunk) if c]
        other = [x for x in chunk if re.search(r"(^|\W)(error|Error|ERROR)\b", x) and not CC_ERR_RE.match(x)
                 and "failed to build" not in x and "*** [" not in x]
        rec = {"path": path, "name": name, "errors": errors, "other": other[:3],
               "tail": [x for x in chunk if x.strip()][-TAIL_LINES:], "chunk": "\n".join(chunk)}
        if path not in best or len(errors) >= len(best[path]["errors"]):
            best[path] = rec
    return list(best.values())


def advice(f):
    """Advice lines (Indonesian) for one failure."""
    out = []
    name, path, text = f["name"], f["path"], f["chunk"]
    if name.startswith("kmod-"):
        out.append(f"`{name}` adalah modul kernel yang dikompilasi untuk kernel OpenWrt *stok*. Hasilnya DIBUANG oleh "
                   "`remake` OPHUB (isi /lib/modules diganti modul kernel OPHUB), jadi paket ini hanya perlu ada bila "
                   "paket lain bergantung padanya.")
        out.append(f"Jika tidak ada paket yang membutuhkannya: hapus `{name}` dari config/openwrt/packages.txt "
                   "(atau tulis `-" + name + "`). Modul yang benar-benar dipakai di image dibangun dari "
                   "config/kernel/modules.txt terhadap kernel OPHUB.")
        out.append("Jika memang dibutuhkan: perbaiki versi/patch paketnya lewat config/openwrt/diy-part2.sh atau "
                   "pin commit lain di config/openwrt/sources.txt.")
    if re.search(r"\[-Werror[=\]]|all warnings being treated as errors", text):
        out.append("Peringatan compiler dijadikan error (-Werror) oleh paket ini; sumbernya biasanya `ccflags-y += -Werror` "
                   "di Kbuild/Makefile paket atau versi paket yang terlalu lama untuk kernel ini.")
    if re.search(r"No space left on device", text):
        out.append("Disk runner penuh. Kurangi paket, atau pastikan langkah 'Prepare runner' (pembebasan disk) berjalan.")
    if re.search(r"(Download failed|Failed to download|curl: \(\d+\)|404 Not Found|Could not resolve host)", text):
        out.append("Sumber paket gagal diunduh (URL mati / jaringan). Jalankan ulang; bila tetap, periksa URL sumber paket.")
    if re.search(r"(Package .* is missing dependencies|Cannot satisfy dependencies|unable to select packages)", text):
        out.append("Ada dependensi paket yang tidak terpenuhi: periksa nama paket di packages.txt dan feed yang dibutuhkan.")
    if re.search(r"(Killed|Out of memory|oom-kill|virtual memory exhausted)", text):
        out.append("Proses kehabisan memori. Kurangi paralelisme atau pakai runner dengan RAM lebih besar.")
    if not out:
        out.append("Lihat baris error di atas dan log lengkap di langkah 'Compile the OpenWrt rootfs'. "
                   "ccache tetap disimpan, jadi menjalankan ulang setelah perbaikan jauh lebih cepat.")
    return out


def render(failures, logs):
    md = ["### Compile OpenWrt gagal", ""]
    if not failures:
        md += ["Tidak ditemukan baris `ERROR: ... failed to build.` di log " +
               ", ".join(f"`{os.path.basename(x)}`" for x in logs) + ". Lihat bagian akhir log langkah compile.", ""]
        return "\n".join(md)
    for f in failures:
        md.append(f"**Paket gagal:** `{f['path']}`")
        md.append("")
        if f["errors"]:
            md.append("Error compiler pertama:")
            md.append("")
            md.append("```")
            md.extend(f["errors"][:3])
            md.append("```")
        elif f["other"]:
            md.append("```")
            md.extend(f["other"])
            md.append("```")
        else:
            md.append("```")
            md.extend(f["tail"])
            md.append("```")
        md.append("")
        md.append("Saran:")
        md.append("")
        md.extend(f"- {a}" for a in advice(f))
        md.append("")
    md.append("ccache disimpan walau job gagal; setelah perbaikan, jalankan ulang workflow (rootfs akan memakai cache).")
    md.append("")
    return "\n".join(md)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", action="append", default=[], help="make log (repeatable; later logs win)")
    ap.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY", ""))
    args = ap.parse_args()

    failures = []
    for path in args.log:
        found = analyse(read_lines(path))
        if found:
            failures = found  # the last log with a failure is the most verbose (make -j1 V=s)
    text = render(failures, args.log)
    print(text)
    for f in failures:
        first = f["errors"][0] if f["errors"] else (f["other"][0] if f["other"] else "see log")
        print(f"::error title=OpenWrt: {f['name']} gagal dibangun::{first}")
    if args.summary:
        try:
            with open(args.summary, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
''',
    'tests/fakekernel.py': r'''"""A miniature "kernel tree" for the unit tests: its top Makefile reproduces the part of kbuild that matters
for out-of-tree modules (`make -C <tree> M=<dir> modules`):

  * KERNELRELEASE is defined, so the `ifneq ($(KERNELRELEASE),)` branch of a module Makefile is taken
  * a Kbuild file wins over Makefile
  * obj-m is evaluated, every object is compiled and linked into <name>.ko
  * when obj-m ends up empty it prints only MODPOST and still succeeds (rc=0, no .ko) -- exactly what the
    real kbuild did for the Realtek rtl8189fs driver in the failing GitHub Actions run.

Nothing here needs kernel sources, only GNU make, gcc and ld.
"""
import os

TAB = "\t"

KBUILD_MAKEFILE = "\n".join([
    "VERSION = 6",
    "PATCHLEVEL = 12",
    "SUBLEVEL = 121",
    "KERNELRELEASE = 6.12.121-test",
    "export KERNELRELEASE",
    "",
    "ifeq ($(M),)",
    "$(error fake kbuild needs M=<dir>)",
    "endif",
    "MODDIR := $(abspath $(M))",
    "src := $(MODDIR)",
    "",
    "# real kbuild: Kbuild wins over Makefile",
    "ifneq ($(wildcard $(MODDIR)/Kbuild),)",
    "include $(MODDIR)/Kbuild",
    "else",
    "include $(MODDIR)/Makefile",
    "endif",
    "",
    "mods := $(filter %.o,$(obj-m))",
    "",
    "define MODRULE",
    "$$(MODDIR)/$(1:.o=.ko): $$(addprefix $$(MODDIR)/,$$(patsubst %.o,%.c,$$(if $$(strip $$($(1:.o=)-y) "
    "$$($(1:.o=)-objs)),$$($(1:.o=)-y) $$($(1:.o=)-objs),$(1))))",
    TAB + "@echo \"  CC [M]  $$(filter %.c,$$^)\"",
    TAB + "@mkdir -p $$(MODDIR)/.o",
    TAB + "@for c in $$(filter %.c,$$^); do $(CC) -c -DMODULE -I$$(MODDIR) $(KCFLAGS) $$(ccflags-y) $(EXTRA_CFLAGS) "
    "$$$$c -o $$(MODDIR)/.o/$$$$(basename $$$$c .c).o || exit 1; done",
    TAB + "@$(LD) -r -o $$@ $$(MODDIR)/.o/*.o",
    TAB + "@rm -rf $$(MODDIR)/.o",
    "endef",
    "$(foreach m,$(mods),$(eval $(call MODRULE,$(m))))",
    "",
    ".PHONY: modules",
    "modules: $(patsubst %.o,$(MODDIR)/%.ko,$(mods))",
    TAB + "@echo \"  MODPOST $(MODDIR)/Module.symvers\"",
    TAB + "@touch $(MODDIR)/Module.symvers",
    "",
])


def write(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def make_kernel(root):
    """Create <root>/kernel/linux-6.12.y and return its path."""
    tree = os.path.join(root, "kernel", "linux-6.12.y")
    write(os.path.join(tree, "Makefile"), KBUILD_MAKEFILE)
    write(os.path.join(tree, ".config"),
          "# Linux/arm64 6.12.121 Kernel Configuration\nCONFIG_ARM64=y\nCONFIG_MODULES=y\nCONFIG_CFG80211=m\n"
          "# CONFIG_NOTHING is not set\n")
    write(os.path.join(tree, "Module.symvers"), "")
    write(os.path.join(tree, "include", "config", "kernel.release"), "6.12.121-test")
    return tree


# ---- module fixtures (relative path -> content) ---------------------------------------------------------
REALTEK_STYLE = {
    "Makefile": "\n".join([
        "EXTRA_CFLAGS += -O1",
        "CONFIG_PLATFORM_I386_PC = y",
        "MODULE_NAME := 8189fs",
        "ifneq ($(KERNELRELEASE),)",
        "8189fs-y := core/a.o core/b.o",
        "obj-$(CONFIG_RTL8189FS) := $(MODULE_NAME).o",
        "else",
        "export CONFIG_RTL8189FS = m",
        "all: modules",
        "modules:",
        TAB + "$(MAKE) ARCH=$(ARCH) CROSS_COMPILE=$(CROSS_COMPILE) -C $(KSRC) M=$(shell pwd) modules",
        "endif", ""]),
    "core/a.c": "int rtw_a(void){return 1;}\n",
    "core/b.c": "int rtw_b(void){return 2;}\n",
}
PLAIN_OBJ_M = {"Makefile": "obj-m += hello.o\n", "hello.c": "int hello_init(void){return 0;}\n"}
INDIRECT_NATIVE_ONLY = {  # kbuild cannot see the symbol (indirect name), only the project's own Makefile works
    "Makefile": "\n".join([
        "CHIP := FOO", "ifneq ($(KERNELRELEASE),)", "obj-$(CONFIG_$(CHIP)) := foo.o", "else",
        "export CONFIG_FOO = m", "modules:", TAB + "$(MAKE) -C $(KSRC) M=$(shell pwd) modules", "endif", ""]),
    "foo.c": "int foo_init(void){return 0;}\n",
}
COMPILE_ERROR = {"Makefile": "obj-m += broken.o\n", "broken.c": "int broken(void){ return undeclared_symbol_xyz; }\n"}
WERROR_MODULE = {  # the module's own ccflags-y turns a warning into an error (comes AFTER KCFLAGS in kbuild)
    "Makefile": "obj-m += w.o\nccflags-y += -Wmissing-prototypes -Werror=missing-prototypes\n",
    "w.c": "int w_init(void){return 0;}\n",
}
WRONG_SUBDIR = {"Makefile": "all:\n" + TAB + "@echo nothing here\n", "src/Makefile": "obj-m += sd.o\n",
                "src/sd.c": "int sd(void){return 0;}\n"}
AMNEZIA_STYLE = {  # Kbuild + native Makefile in src/, used with `@native @ksrc=kernel`
    "src/Makefile": "\n".join(["KERNELDIR ?= $(CURDIR)/kernel", "PWD := $(shell pwd)", "all: module", "module:",
                               TAB + "@$(MAKE) -C $(KERNELDIR) M=$(PWD) modules", ""]),
    "src/Kbuild": "obj-m := amnez.o\namnez-y := a.o\n",
    "src/a.c": "int amnez_a(void){return 7;}\n",
}


def add_module(ext_dir, name, files):
    for rel, text in files.items():
        write(os.path.join(ext_dir, "src", name, rel), text)
''',
    'tests/test_ext_modules.py': r'''"""Tests for the external kernel module tooling (scripts/kernel_ext.py, scripts/kernel_modules_build.sh).

Run from the repository root:   python3 -m unittest discover -s tests -v

The integration tests use the miniature kbuild in fakekernel.py (needs only bash, make, gcc and ld), so a module
problem such as "rc=0 but 0 .ko produced" (the Realtek rtl8189fs trap) is reproduced and verified in seconds
instead of after a multi-hour kernel compile on GitHub Actions.
"""
import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest

import fakekernel as fk

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ke = load_module("kernel_ext", "kernel_ext.py")


class KbuildHintsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hints-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def mod(self, files):
        fk.add_module(self.tmp, "m", files)
        return os.path.join(self.tmp, "src", "m")

    def test_realtek_style_gets_config_symbol(self):
        res = ke.kbuild_hints(self.mod(fk.REALTEK_STYLE), "KCFLAGS=-Wno-error")
        self.assertEqual(res["extra"], ["CONFIG_RTL8189FS=m"])
        self.assertEqual(res["problems"], [])

    def test_plain_obj_m_needs_nothing(self):
        res = ke.kbuild_hints(self.mod(fk.PLAIN_OBJ_M), "")
        self.assertEqual(res["extra"], [])

    def test_symbol_already_in_make_args(self):
        res = ke.kbuild_hints(self.mod(fk.REALTEK_STYLE), "CONFIG_RTL8189FS=m")
        self.assertEqual(res["extra"], [])

    def test_kernel_config_decides_for_known_symbols(self):
        d = self.mod(fk.REALTEK_STYLE)
        res = ke.kbuild_hints(d, "", {"CONFIG_RTL8189FS": "m"})
        self.assertEqual(res["extra"], [])
        res = ke.kbuild_hints(d, "", {"CONFIG_RTL8189FS": "y"})
        self.assertEqual(res["extra"], [])
        self.assertEqual(res["problems"][0][0], "warn")

    def test_native_mode_adds_nothing(self):
        res = ke.kbuild_hints(self.mod(fk.REALTEK_STYLE), "@native")
        self.assertEqual(res["extra"], [])

    def test_wrong_subdir_is_an_error_with_suggestion(self):
        res = ke.kbuild_hints(self.mod(fk.WRONG_SUBDIR), "", root=os.path.join(self.tmp, "src", "m"))
        level, msg = res["problems"][0]
        self.assertEqual(level, "error")
        self.assertIn("src", msg)

    def test_native_style_makefile_without_obj_is_only_a_warning(self):
        res = ke.kbuild_hints(self.mod(fk.INDIRECT_NATIVE_ONLY), "")
        self.assertEqual(res["problems"][0][0], "warn")

    def test_no_makefile_is_an_error(self):
        os.makedirs(os.path.join(self.tmp, "empty"))
        res = ke.kbuild_hints(os.path.join(self.tmp, "empty"), "")
        self.assertEqual(res["problems"][0][0], "error")

    def test_kbuild_file_wins_over_makefile(self):
        d = self.mod({"Kbuild": "obj-$(CONFIG_AMNEZIAWG) := amnez.o\n", "Makefile": "all:\n\t@true\n"})
        self.assertEqual(ke.scan_kbuild(d)["primary"], "Kbuild")
        self.assertEqual(ke.kbuild_hints(d, "")["extra"], ["CONFIG_AMNEZIAWG=m"])


@unittest.skipUnless(all(shutil.which(t) for t in ("make", "gcc", "ld", "bash")),
                     "needs bash, make, gcc and ld")
class BuildScriptTest(unittest.TestCase):
    """kernel_modules_build.sh against the miniature kbuild."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="extbuild-")
        cls.ext = os.path.join(cls.root, "ext")
        fk.make_kernel(cls.root)
        modules = {
            "rtl8189fs": (fk.REALTEK_STYLE, "||"),
            "hello": (fk.PLAIN_OBJ_M, "||KCFLAGS=-Wno-error"),
            "indirect": (fk.INDIRECT_NATIVE_ONLY, "||"),
            "broken": (fk.COMPILE_ERROR, "||"),
            "werror": (fk.WERROR_MODULE, "||KCFLAGS=-Wno-error"),
            "subdirmod": (fk.WRONG_SUBDIR, "||"),
            "amnez": (fk.AMNEZIA_STYLE, "|src|@native @ksrc=kernel"),
        }
        lines = []
        for name, (files, extra) in modules.items():
            fk.add_module(cls.ext, name, files)
            ref_subdir_margs = extra.split("|")  # "", subdir, margs
            subdir = ref_subdir_margs[1] if len(ref_subdir_margs) > 1 else ""
            margs = ref_subdir_margs[2] if len(ref_subdir_margs) > 2 else ""
            lines.append(f"{name}|local|x||{subdir}|{margs}|yes||")
        os.makedirs(cls.ext, exist_ok=True)
        with open(os.path.join(cls.ext, "modules.list"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        shutil.copy(os.path.join(SCRIPTS, "kernel_ext.py"), cls.ext)
        subprocess.run(["python3", os.path.join(SCRIPTS, "kernel_ext.py"), "plan", "--ext", cls.ext,
                        "--trees", os.path.join(cls.root, "kernel")], check=True, capture_output=True)
        env = dict(os.environ, KSRC_ROOT=os.path.join(cls.root, "kernel"), EXT_DIR=cls.ext, SIGN="-test",
                   TOOLCHAIN="gcc", JOBS="2", EXT_ALLOW_FAIL="true", TOOLCHAIN_ROOT=os.path.join(cls.root, "none"))
        cls.proc = subprocess.run(["bash", os.path.join(SCRIPTS, "kernel_modules_build.sh")], env=env,
                                  capture_output=True, text=True)
        results = {}
        with open(os.path.join(cls.ext, "results.txt"), encoding="utf-8") as fh:
            for line in fh:
                st, _kv, name, mode, detail = line.rstrip("\n").split("|", 4)
                results[name] = (st, mode, detail)
        cls.results = results

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def ko(self, name):
        return os.path.join(self.ext, "stage", "6.12.121-test", "extra", name)

    def test_script_survives_failures_when_skip_is_allowed(self):
        self.assertEqual(self.proc.returncode, 0, self.proc.stdout[-2000:] + self.proc.stderr[-2000:])

    def test_rtl8189fs_trap_is_fixed(self):
        """Realtek-style Makefile: obj-$(CONFIG_RTL8189FS) only works with CONFIG_RTL8189FS=m."""
        st, mode, detail = self.results["rtl8189fs"]
        self.assertEqual(st, "ok", self.proc.stdout[-3000:])
        self.assertEqual(detail, "8189fs")
        self.assertTrue(os.path.isfile(os.path.join(self.ko("rtl8189fs"), "8189fs.ko")))
        self.assertIn("CONFIG_RTL8189FS=m", self.proc.stdout)

    def test_plain_module_builds_with_kbuild(self):
        self.assertEqual(self.results["hello"][:2], ("ok", "kbuild"))

    def test_native_fallback_rescues_a_silent_noop(self):
        st, mode, _ = self.results["indirect"]
        self.assertEqual((st, mode), ("ok", "kbuild -> native fallback"))
        self.assertTrue(os.path.isfile(os.path.join(self.ko("indirect"), "foo.ko")))

    def test_native_with_ksrc_symlink(self):
        self.assertEqual(self.results["amnez"][:2], ("ok", "native"))
        # the symlink into the kernel tree must never make the cleanup touch the kernel tree itself
        self.assertTrue(os.path.isfile(os.path.join(self.root, "kernel", "linux-6.12.y", "Module.symvers")))

    def test_real_compile_error_fails_with_advice(self):
        self.assertEqual(self.results["broken"][0], "fail")
        hint = os.path.join(self.ext, "logs", "6.12.121-test-broken.hint")
        self.assertTrue(os.path.isfile(hint))
        self.assertTrue(os.path.isfile(hint[:-5] + ".log"))

    def test_werror_in_module_kbuild_gets_the_right_advice(self):
        """KCFLAGS=-Wno-error does not help when the module's own ccflags-y adds -Werror."""
        self.assertEqual(self.results["werror"][0], "fail")
        with open(os.path.join(self.ext, "logs", "6.12.121-test-werror.hint"), encoding="utf-8") as fh:
            hint = fh.read()
        self.assertIn("KCFLAGS=-Wno-error", hint)
        self.assertIn("ccflags-y", hint)

    def test_wrong_subdir_fails_and_suggests_the_right_one(self):
        self.assertEqual(self.results["subdirmod"][0], "fail")
        with open(os.path.join(self.ext, "logs", "6.12.121-test-subdirmod.hint"), encoding="utf-8") as fh:
            self.assertIn("src", fh.read())

    def test_failed_modules_are_listed_and_not_staged(self):
        with open(os.path.join(self.ext, "failed.txt"), encoding="utf-8") as fh:
            failed = fh.read()
        self.assertIn("broken", failed)
        self.assertIn("subdirmod", failed)
        self.assertFalse(os.path.exists(self.ko("broken")))
        self.assertNotIn("rtl8189fs", failed)

    def test_manifest_lists_only_successful_modules(self):
        with open(os.path.join(self.ext, "stage", "6.12.121-test", "manifest.txt"), encoding="utf-8") as fh:
            names = {ln.split("|")[0] for ln in fh if ln.strip()}
        self.assertEqual(names, {"rtl8189fs", "hello", "indirect", "amnez"})


class PreflightTest(unittest.TestCase):
    def test_preflight_rejects_wrong_subdir_and_accepts_realtek_style(self):
        tmp = tempfile.mkdtemp(prefix="preflight-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        ws, ext = os.path.join(tmp, "ws"), os.path.join(tmp, "ext")
        os.makedirs(ext)
        fk.add_module(os.path.join(ws, "config", "kernel"), "x", {})  # makes the folder tree
        for name, files in (("rtl8189fs", fk.REALTEK_STYLE), ("subdirmod", fk.WRONG_SUBDIR)):
            for rel, text in files.items():
                fk.write(os.path.join(ws, "config", "kernel", "external", name, rel), text)
        with open(os.path.join(ext, "modules.list"), "w", encoding="utf-8") as fh:
            fh.write("rtl8189fs|local|config/kernel/external/rtl8189fs||||yes||\n"
                     "subdirmod|local|config/kernel/external/subdirmod||||yes||\n")
        cmd = ["python3", os.path.join(SCRIPTS, "kernel_ext.py"), "preflight", "--ext", ext, "--series", "6.12.y",
               "--workspace", ws]
        stop = subprocess.run(cmd + ["--on-fail", "stop"], capture_output=True, text=True)
        self.assertNotEqual(stop.returncode, 0)
        self.assertIn("subdirmod", stop.stdout)
        self.assertIn("CONFIG_RTL8189FS=m", stop.stdout)
        skip = subprocess.run(cmd + ["--on-fail", "skip"], capture_output=True, text=True)
        self.assertEqual(skip.returncode, 0)
        with open(os.path.join(ext, "modules.list"), encoding="utf-8") as fh:
            self.assertNotIn("subdirmod", fh.read())


if __name__ == "__main__":
    unittest.main()
''',
    'tests/test_openwrt_tools.py': r'''"""Tests for the OpenWrt side: scripts/openwrt_diag.py, `openwrt_config.py audit-kmod` and the compile/diagnose
stages of scripts/openwrt-build.sh (with a fake `make`).

Run from the repository root:   python3 -m unittest discover -s tests -v
"""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")

# What OpenWrt printed in the real failing run (shortened): the parallel build only says WHICH package failed,
# the `make -j1 V=s` retry shows the compiler error.
PARALLEL_LOG = """\
 make[3] -C feeds/amnezia/kmod-amneziawg compile
 make[3] -C package/network/utils/nftables compile
    ERROR: package/feeds/amnezia/kmod-amneziawg failed to build.
make -r world: build failed. Please re-run make with -j1 V=s or V=sc for a higher verbosity level
make: *** [/builder/openwrt/include/toplevel.mk:233: world] Error 1
"""
RETRY_LOG = """\
make[3]: Entering directory '/builder/openwrt/feeds/amnezia/kmod-amneziawg'
  CC [M]  /builder/openwrt/build_dir/target-aarch64_generic_musl/linux-armsr_armv8/kmod-amneziawg-0.0.1/send.o
../kmod-amneziawg-0.0.1/send.c:22:5: error: no previous prototype for 'wg_get_random_u32_inclusive' [-Werror=missing-prototypes]
   22 | u32 wg_get_random_u32_inclusive(u32 floor, u32 ceil)
cc1: all warnings being treated as errors
make[3]: Leaving directory '/builder/openwrt/feeds/amnezia/kmod-amneziawg'
    ERROR: package/feeds/amnezia/kmod-amneziawg failed to build.
make: *** [/builder/openwrt/include/toplevel.mk:233: world] Error 2
"""


def write(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class DiagTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="diag-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def run_diag(self, *logs):
        args = ["python3", os.path.join(SCRIPTS, "openwrt_diag.py"), "--summary", os.path.join(self.tmp, "sum.md")]
        for i, text in enumerate(logs):
            path = os.path.join(self.tmp, f"log{i}.txt")
            write(path, text)
            args += ["--log", path]
        proc = subprocess.run(args, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        return proc.stdout

    def test_finds_failed_package_and_compiler_error_from_both_logs(self):
        out = self.run_diag(PARALLEL_LOG, RETRY_LOG)
        self.assertIn("package/feeds/amnezia/kmod-amneziawg", out)
        self.assertIn("send.c:22:5: error: no previous prototype", out)
        self.assertIn("packages.txt", out)  # kmod advice
        self.assertIn("-Werror", out)

    def test_single_combined_log_prefers_the_occurrence_with_the_error(self):
        out = self.run_diag(PARALLEL_LOG + RETRY_LOG)
        self.assertIn("send.c:22:5: error", out)

    def test_github_timestamps_are_ignored(self):
        stamped = "".join("2026-12-08T21:51:03.1234567Z " + ln + "\n" for ln in (PARALLEL_LOG + RETRY_LOG).splitlines())
        self.assertIn("send.c:22:5: error", self.run_diag(stamped))

    def test_no_failure_found_is_reported_gracefully(self):
        out = self.run_diag("all good\n")
        self.assertIn("Tidak ditemukan", out)

    def test_summary_file_is_written(self):
        self.run_diag(PARALLEL_LOG, RETRY_LOG)
        with open(os.path.join(self.tmp, "sum.md"), encoding="utf-8") as fh:
            self.assertIn("Compile OpenWrt gagal", fh.read())


class AuditKmodTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="audit-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        o = self.tmp
        write(f"{o}/feeds/amnezia/kmod-amneziawg/Makefile",
              "define KernelPackage/amneziawg\n  TITLE:=AmneziaWG\nendef\n$(eval $(call KernelPackage,amneziawg))\n")
        write(f"{o}/feeds/amnezia/amneziawg-tools/Makefile", "define Package/amneziawg-tools\n  DEPENDS:=+libc\nendef\n")
        write(f"{o}/package/OpenAppFilter/oaf/Makefile", "define KernelPackage/oaf\n  TITLE:=OAF\nendef\n")
        write(f"{o}/package/OpenAppFilter/open-app-filter/Makefile",
              "define Package/open-app-filter\n  DEPENDS:=+libpthread +kmod-oaf\nendef\n")
        write(f"{o}/.config", "CONFIG_PACKAGE_kmod-amneziawg=y\nCONFIG_PACKAGE_kmod-oaf=y\nCONFIG_PACKAGE_kmod-usb-core=y\n")
        write(f"{o}/requested.txt", "y kmod-amneziawg\ny luci-app-oaf\ny kmod-usb-core\n")
        write(f"{o}/sources.txt", "feed amnezia https://example.invalid/a\npkg OpenAppFilter https://example.invalid/o\n")

    def audit(self):
        env = dict(os.environ, GITHUB_STEP_SUMMARY=os.path.join(self.tmp, "sum.md"))
        return subprocess.run(["python3", os.path.join(SCRIPTS, "openwrt_config.py"), "audit-kmod", "--owrt", self.tmp,
                               "--config", f"{self.tmp}/.config", "--requested", f"{self.tmp}/requested.txt",
                               "--file", f"{self.tmp}/sources.txt"], capture_output=True, text=True, env=env)

    def test_flags_only_the_kmod_nobody_needs(self):
        proc = self.audit()
        self.assertEqual(proc.returncode, 0)
        warnings = [ln for ln in proc.stdout.splitlines() if ln.startswith("::warning::")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("kmod-amneziawg", warnings[0])
        self.assertNotIn("kmod-oaf", warnings[0])  # needed by open-app-filter

    def test_official_kmods_are_not_reported(self):
        self.assertNotIn("kmod-usb-core", self.audit().stdout)

    def test_no_third_party_sources_is_silent_and_safe(self):
        os.remove(f"{self.tmp}/sources.txt")
        proc = subprocess.run(["python3", os.path.join(SCRIPTS, "openwrt_config.py"), "audit-kmod", "--owrt", self.tmp,
                               "--config", f"{self.tmp}/.config"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("no third-party kmod", proc.stdout)


class CompileStageTest(unittest.TestCase):
    """openwrt-build.sh compile / diagnose with a fake `make`."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="compile-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        write(os.path.join(self.tmp, "parallel.txt"), PARALLEL_LOG)
        write(os.path.join(self.tmp, "retry.txt"), RETRY_LOG)
        fake = os.path.join(bindir, "make")
        write(fake, "#!/bin/bash\n"
                    "echo \"[fake make] $*\" >&2\n"
                    "[[ \"${FAKE_MAKE:-ok}\" == ok ]] && { echo build ok; exit 0; }\n"
                    # flaky: the parallel build fails, the verbose -j1 retry succeeds (a typical race)
                    "[[ \"${FAKE_MAKE}\" == flaky ]] && case \"$*\" in *V=s*) echo retry ok; exit 0;; esac\n"
                    f"case \"$*\" in *V=s*) cat {self.tmp}/retry.txt;; *) cat {self.tmp}/parallel.txt;; esac\n"
                    "exit 2\n")
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
        self.owrt = os.path.join(self.tmp, "owrt")
        os.makedirs(self.owrt)
        self.env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], OWRT_REF="v25.12.6",
                        OWRT_DIR=self.owrt, WORKSPACE=self.tmp, GITHUB_STEP_SUMMARY=os.path.join(self.tmp, "sum.md"))

    def stage(self, name, **extra):
        env = dict(self.env, **extra)
        return subprocess.run(["bash", os.path.join(SCRIPTS, "openwrt-build.sh"), name], capture_output=True,
                              text=True, env=env)

    def test_successful_build_does_not_retry(self):
        proc = self.stage("compile", FAKE_MAKE="ok")
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("V=s", proc.stdout + proc.stderr)

    def test_failed_build_retries_verbose_keeps_logs_and_fails(self):
        proc = self.stage("compile", FAKE_MAKE="fail")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("V=s", proc.stdout + proc.stderr)
        logs = os.path.join(self.owrt, ".build-logs")
        self.assertTrue(os.path.isfile(os.path.join(logs, "make.log")))
        self.assertTrue(os.path.isfile(os.path.join(logs, "make-retry.log")))

    def test_retry_that_succeeds_is_a_success(self):
        # regression: rc of the failed parallel build used to survive, so a good retry was still reported as failure
        proc = self.stage("compile", FAKE_MAKE="flaky")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("V=s", proc.stdout + proc.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.owrt, ".build-logs", "make-retry.log")))

    def test_diagnose_after_failure_names_the_package(self):
        self.stage("compile", FAKE_MAKE="fail")
        proc = self.stage("diagnose")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("kmod-amneziawg", proc.stdout)
        self.assertIn("send.c:22:5", proc.stdout)

    def test_diagnose_without_logs_is_harmless(self):
        self.assertEqual(self.stage("diagnose").returncode, 0)


class DiyScriptsTest(unittest.TestCase):
    """feeds-pre runs diy-part1.sh and then diy-part1.extra.sh (from a config_profile) as separate processes."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="diy-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.owrt = os.path.join(self.tmp, "owrt")
        self.cfg = os.path.join(self.tmp, "config", "openwrt")
        os.makedirs(self.owrt)
        write(os.path.join(self.owrt, "feeds.conf.default"), "src-git packages https://example.com/p.git\n")
        write(os.path.join(self.cfg, "sources.txt"), "")

    def feeds_pre(self):
        env = dict(os.environ, OWRT_DIR=self.owrt, WORKSPACE=self.tmp, EXTRA_SOURCES="", OWRT_REF="v25.12.6")
        return subprocess.run(["bash", os.path.join(SCRIPTS, "openwrt-build.sh"), "feeds-pre"], capture_output=True,
                              text=True, env=env)

    def test_extra_script_runs_after_a_builtin_script_that_exits_early(self):
        # `set -e; exit 0` in the built-in script must not cut the profile's script short (why they are not merged)
        write(os.path.join(self.cfg, "diy-part1.sh"), "set -e\necho builtin >> order.txt\nexit 0\n")
        write(os.path.join(self.cfg, "diy-part1.extra.sh"), "echo extra >> order.txt\n")
        proc = self.feeds_pre()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(read(os.path.join(self.owrt, "order.txt")).split(), ["builtin", "extra"])

    def test_extra_script_alone_and_failure_propagates(self):
        write(os.path.join(self.cfg, "diy-part1.extra.sh"), "echo extra >> order.txt\nexit 3\n")
        proc = self.feeds_pre()
        self.assertNotEqual(proc.returncode, 0)  # a failing profile script fails the stage
        self.assertEqual(read(os.path.join(self.owrt, "order.txt")).split(), ["extra"])

    def test_no_diy_scripts_is_fine(self):
        self.assertEqual(self.feeds_pre().returncode, 0)


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


if __name__ == "__main__":
    unittest.main()
''',
    '.github/actions/apply-profile/action.yml': r'''name: Apply config profile
description: >-
  Download the config-profile artifact (the snapshot the first job took once from the external
  profile repository) and apply it to the checked out workspace. The profile repository is not
  contacted again, so pushes to it during a build have no effect.

inputs:
  kernel_mode:
    description: "compile / release / ophub (only used to warn about an ignored kernel/ folder)"
    default: "compile"

runs:
  using: composite
  steps:
    - name: Download config profile snapshot
      uses: @@ACTION_DOWNLOAD_ARTIFACT@@
      with:
        name: config-profile
        path: ${{ runner.temp }}/config-profile

    - name: Apply config profile
      shell: bash
      env:
        KERNEL_MODE: ${{ inputs.kernel_mode }}
      run: |
        python3 scripts/config_profile.py apply --archive "${RUNNER_TEMP}/config-profile/config-profile.tar.gz" \
          --workspace "${GITHUB_WORKSPACE}" --kernel-mode "${KERNEL_MODE}"

    - name: Snapshot missing
      if: ${{ failure() }}
      shell: bash
      run: |
        echo "::error::Snapshot config-profile tidak bisa diambil/diterapkan. Artifact hanya disimpan 1 hari; bila sudah kedaluwarsa gunakan 'Re-run all jobs'."
''',
    '.github/workflows/delete-older-releases-workflows.yml': r'''#==============================================================================
# Delete older Releases/Tags and workflow runs  (ophub/delete-releases-workflows)
#
# Membersihkan Release + Tag lama dan riwayat workflow runs lama: Build OpenWrt,
# Compile kernel (custom), CI, dan lainnya (semua run yang sudah selesai).
#
#   * Release dengan tag yang memuat salah satu kata di releases_keep_keyword TIDAK dihapus:
#       rootfs_cache  cache rootfs OpenWrt (dipakai ulang agar build 3-5 jam dilewati)
#       kernel_       kernel kustom (sumber update kernel online & kernel_mode=release)
#   * Yang dihitung "terbaru" hanya Release di luar keyword itu: Release image bulanan
#     OpenWrt_openwrt_<seri>_<YYYY.MM> dan Release manual lain buatan Anda.
#     Beri tag yang mengandung salah satu keyword untuk melindungi Release manual.
#   * Berjalan otomatis tiap Minggu 03:00 UTC (nilai bawaan di bawah) dan bisa dijalankan manual.
#     Hapus blok `schedule:` bila hanya ingin menjalankannya manual.
#
# Dibuat oleh tools/sync_ophub.py.
#==============================================================================
name: Delete older Releases and workflow runs

run-name: "Bersih-bersih · ${{ github.event_name == 'schedule' && 'terjadwal' || 'manual' }} · simpan ${{ inputs.releases_keep_latest || '5' }} Release, run < ${{ inputs.workflows_keep_day || '7' }} hari"

on:
  workflow_dispatch:
    inputs:
      delete_releases:
        description: "Hapus Release/Tag lama"
        required: false
        default: true
        type: boolean
      releases_keep_latest:
        description: "Jumlah Release terbaru yang disimpan (di luar yang dilindungi keyword)"
        required: false
        default: "5"
        type: string
      releases_keep_keyword:
        description: "Release yang tag-nya memuat keyword ini dilindungi (pisah '/'); jangan dikosongkan agar cache tetap aman"
        required: false
        default: "rootfs_cache/kernel_"
        type: string
      delete_tags:
        description: "Hapus juga Tag dari Release yang dihapus"
        required: false
        default: true
        type: boolean
      delete_workflows:
        description: "Hapus riwayat workflow runs lama"
        required: false
        default: true
        type: boolean
      workflows_keep_day:
        description: "Run yang lebih baru dari N hari disimpan (run yang sedang berjalan tidak pernah dihapus)"
        required: false
        default: "7"
        type: string
      workflows_keep_keyword:
        description: "Run yang namanya memuat keyword ini dilindungi (pisah '/'; kosong = tidak ada)"
        required: false
        default: ""
        type: string
  schedule:
    - cron: "0 3 * * 0"

permissions:
  contents: write # delete Releases and Tags
  actions: write # delete workflow runs

jobs:
  cleanup:
    runs-on: @@RUNS_ON_OPENWRT@@
    if: ${{ github.event_name == 'schedule' || github.event.repository.owner.id == github.event.sender.id }}
    steps:
      # On a schedule there are no inputs: the defaults below apply (the keywords protect the caches).
      - name: Delete older Releases, Tags and workflow runs
        uses: ophub/delete-releases-workflows@main
        with:
          gh_token: ${{ secrets.GITHUB_TOKEN }}
          delete_releases: ${{ github.event_name == 'schedule' || inputs.delete_releases }}
          releases_keep_latest: ${{ inputs.releases_keep_latest || '5' }}
          releases_keep_keyword: ${{ github.event_name == 'schedule' && 'rootfs_cache/kernel_' || inputs.releases_keep_keyword }}
          delete_tags: ${{ github.event_name == 'schedule' || inputs.delete_tags }}
          delete_workflows: ${{ github.event_name == 'schedule' || inputs.delete_workflows }}
          workflows_keep_day: ${{ inputs.workflows_keep_day || '7' }}
          workflows_keep_keyword: ${{ inputs.workflows_keep_keyword }}
''',
    'docs/CONFIG-PROFILE.md': r'''# Config profile: kustomisasi dari repo Git eksternal

Satu input, `config_profile`, memuat kustomisasi dari **repo Git lain** tanpa mengubah file default di repo ini.
Cocok untuk memegang beberapa varian (mis. satu profil per board atau per teman) dengan repo builder yang sama.
Input `extra_*` dan `kernel_*_extra` tetap inline (untuk tambah/hapus singkat) dan **dijalankan sesudah profil**.

## Format

```text
https://github.com/USER/REPO[@branch_or_tag][:subdir]
```

| Contoh | Artinya |
|---|---|
| `https://github.com/me/profil` | branch bawaan repo, isi di root |
| `https://github.com/me/profil@v2` | tag `v2` |
| `https://github.com/me/profil@dev:s905x3` | branch `dev`, folder `s905x3/` (satu repo, banyak profil) |

Aturan: hanya `https://github.com/...`; repo harus **publik**; branch/tag dan subdir tanpa spasi. Format dicek di awal
run (`scripts/check_inputs.py`), jadi salah ketik gagal dalam hitungan detik. Jangan menyalin URL `.../tree/main/...`
dari browser; tulis `@main` dan `:folder`.

## Isi repo profil

Meniru folder `config/` repo ini. Semua entri **opsional**; yang tidak dikenali diabaikan dengan peringatan.

```text
profile.env                   MODE=append (bawaan) atau MODE=replace
openwrt/
├─ seed.config  packages.txt  sources.txt
├─ diy-part1.sh  diy-part2.sh
└─ files/                     overlay rootfs (etc/uci-defaults/*, dll.)
image-files/                  overlay ke image saat packaging
kernel/                       (hanya berlaku bila kernel dikompilasi)
├─ config.fragment  modules.txt  modules-remove.txt
├─ patches/                   patch source kernel
└─ external/                  source modul lokal
```

Di `modules.txt` profil, sumber lokal ditulis relatif ke root repo builder, mis.
`local:config/kernel/external/driverku` (folder `external/` profil digabung ke `config/kernel/external/`).

## Mode

| | `MODE=append` (bawaan) | `MODE=replace` |
|---|---|---|
| `seed.config`, `packages.txt`, `sources.txt`, `config.fragment`, `modules.txt`, `modules-remove.txt` | isi profil **ditambahkan** di bawah file bawaan (dipisah baris baru). Untuk kunci yang sama, baris yang lebih bawah menang | file bawaan **diganti** |
| `diy-part1.sh`, `diy-part2.sh` | **tidak digabung.** Disimpan sebagai `diy-part1.extra.sh` / `diy-part2.extra.sh` dan dijalankan **setelah** skrip bawaan | skrip bawaan **diganti** |
| `files/`, `image-files/`, `kernel/patches/`, `kernel/external/` | **digabung**; berkas bernama sama ditimpa profil | seluruh folder bawaan **diganti** |

File atau folder yang tidak ada di profil tidak disentuh pada kedua mode. Skrip di `etc/uci-defaults/*` (pada
`openwrt/files/` dan `image-files/`) otomatis dibuat executable.

Skrip bawaan dan skrip profil dijalankan sebagai proses `bash` terpisah, jadi `set -e` atau `exit 0` di salah satunya
tidak memotong yang lain. Skrip profil yang gagal menggagalkan tahap itu.

### Urutan prioritas (yang terakhir menang)

1. `config/` di repo ini (dasar)
2. profil (`append` atau `replace`)
3. input inline (`extra_packages`, `extra_sources`, `extra_config`, `kernel_modules_extra`, `kernel_modules_remove`,
   `kernel_config_extra`, `uci_defaults_inline`)

## Cara kerja dan keamanan terhadap perubahan di tengah build

Build bisa berjalan berjam-jam. Agar commit atau force-push ke repo profil **selama build** tidak membuat job saling
tidak konsisten:

1. Job awal (`prepare` di *Build OpenWrt*, `setup` di *Compile kernel*) meng-**clone repo profil satu kali**,
   mengemas isi yang dikenali menjadi `config-profile.tar.gz`, dan mengunggahnya sebagai artifact `config-profile`
   (retensi 1 hari).
2. Di `prepare`, profil diterapkan **sebelum** sidik jari rootfs dihitung, sehingga cache `rootfs_cache` akurat:
   mengubah `packages.txt` profil memicu rebuild rootfs, mengubah `kernel/` atau `image-files/` tidak.
3. Job lain (`check-kernel`, `kernel`, `rootfs`, `package`; `check` dan `build` di *Compile kernel*) hanya mengunduh
   artifact itu dan menerapkannya. Repo profil tidak dihubungi lagi.

Pembersihan artifact:

| Kejadian | Artifact `config-profile` |
|---|---|
| Build sukses (`package` sukses / `build` sukses) | dihapus saat itu juga (step di job `finalize` / job penutup `cleanup`) |
| Build gagal | tetap ada paling lama 1 hari, agar **Re-run failed jobs** memakai profil yang sama |
| `check_only` | dibiarkan kedaluwarsa sendiri dalam 1 hari |

Lebih dari 1 hari setelah kegagalan, artifact sudah hilang: gunakan **Re-run all jobs** (profil di-clone ulang) atau
jalankan workflow baru.

## Keamanan

- Skrip profil (`diy-part*.sh`), `kernel/patches`, dan sumber paket berjalan di runner. **Pakai hanya repo profil
  yang Anda percaya.** Workflow hanya bisa dijalankan pemilik repo, tetapi isi profil tetap kode yang dieksekusi.
- Job `rootfs` (tempat skrip diy dijalankan) tidak menerima `GH_TOKEN` dan checkout-nya tidak menyimpan kredensial.
- Repo profil publik: jangan taruh password/token di dalamnya (ikut masuk image bila ada di `files/`).
- Symlink sebagai entri utama profil (`openwrt/seed.config`, dst.) ditolak; symlink di dalam folder overlay disalin
  sebagai symlink, tidak pernah diikuti ke berkas runner.
- Berkas teks dari Windows dinormalkan (BOM dan CRLF dibuang), dan sintaks `diy-part*.sh` dicek (`bash -n`) saat clone.

## Contoh

Profil minimal untuk satu board (satu repo `me/profil`, folder `s905x3/`):

```text
s905x3/
├─ profile.env               MODE=append
├─ openwrt/packages.txt      luci-app-statistics
│                            -luci-app-ttyd
├─ openwrt/files/etc/uci-defaults/50-wifi
└─ kernel/modules.txt        modul eksternal khusus board ini
```

Jalankan *Build OpenWrt stable system image* dengan `config_profile` =
`https://github.com/me/profil@main:s905x3`. Coba dulu dengan `check_only=true`.

Profil yang mengganti total daftar paket dan menjalankan skrip sendiri:

```text
profile.env                  MODE=replace
openwrt/packages.txt         (daftar paket baru, menggantikan bawaan)
openwrt/diy-part2.sh         (menggantikan diy-part2.sh bawaan)
```

## Perlu diketahui

- Image dari profil berbeda pada bulan yang sama masuk ke **Release bulanan yang sama**
  (`OpenWrt_openwrt_<seri>_<YYYY.MM>`). Nama berkas memuat board, kernel, dan tanggal, bukan profil, sehingga dua
  profil di hari yang sama untuk board dan kernel yang sama saling menimpa; update online luci-app-amlogic juga tidak
  membedakan profil. Gunakan `signature` untuk membedakan banner/kernel, dan jalankan profil bergantian.
- Folder `kernel/` diabaikan (dengan peringatan) bila `kernel_mode` bukan `compile`.
- Input `config_profile` juga ada di workflow *Compile kernel (custom)*; di sana hanya folder `kernel/` yang berpengaruh.

## Pemecahan masalah

| Pesan | Penyebab / tindakan |
|---|---|
| `format tidak valid` | gunakan `https://github.com/USER/REPO[@branch_or_tag][:subdir]` |
| `gagal clone ...` | repo bukan publik, nama salah, atau branch/tag tidak ada |
| `tidak ada isi profil yang dikenali` | `subdir` salah atau nama berkas salah ketik (peringatan di atasnya menyebut yang diabaikan) |
| `... memiliki kesalahan sintaks bash` | perbaiki `diy-part*.sh` di repo profil |
| `profile.env: MODE harus append atau replace` | isi `MODE=append` atau `MODE=replace` |
| `Snapshot config-profile tidak bisa diambil` | artifact kedaluwarsa (> 1 hari): **Re-run all jobs** |
''',
    'scripts/config_profile.py': r'''#!/usr/bin/env python3
"""External config profile: one extra Git repository that customises a build (stdlib only).

Workflow input `config_profile`:
    https://github.com/USER/REPO[@branch_or_tag][:subdir]

The profile mirrors the config/ folder of this repository (every entry is optional):
    profile.env              MODE=append (default) | MODE=replace
    openwrt/{seed.config,packages.txt,sources.txt,diy-part1.sh,diy-part2.sh,files/}
    image-files/
    kernel/{config.fragment,modules.txt,modules-remove.txt,patches/,external/}

Sub-commands:
    fetch  --url URL --out FILE.tar.gz
        Clone ONCE, keep only the entries listed above and pack them. The first job uploads this
        snapshot as an artifact, so later pushes / force-pushes to the profile repository cannot
        change (or break) a build that is already running.
    apply  --archive FILE.tar.gz [--workspace DIR] [--kernel-mode compile|release|ophub]
        Apply the snapshot to a freshly checked out workspace (run once per job).

MODE=append   text files are appended, folders are merged (profile wins on equal names) and
              diy-part*.sh are stored next to the built-in scripts as diy-part*.extra.sh.
MODE=replace  every file / folder present in the profile replaces its counterpart.
"""
import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

PROFILE_ENV = "profile.env"
TEXT_FILES = {
    "openwrt/seed.config": "config/openwrt/seed.config",
    "openwrt/packages.txt": "config/openwrt/packages.txt",
    "openwrt/sources.txt": "config/openwrt/sources.txt",
    "kernel/config.fragment": "config/kernel/config.fragment",
    "kernel/modules.txt": "config/kernel/modules.txt",
    "kernel/modules-remove.txt": "config/kernel/modules-remove.txt",
}
SCRIPTS = {
    "openwrt/diy-part1.sh": "config/openwrt/diy-part1.sh",
    "openwrt/diy-part2.sh": "config/openwrt/diy-part2.sh",
}
DIRS = {
    "openwrt/files": "config/openwrt/files",
    "image-files": "config/image-files",
    "kernel/patches": "config/kernel/patches",
    "kernel/external": "config/kernel/external",
}
# folders whose etc/uci-defaults/* get +x
OVERLAY_DIRS = ("openwrt/files", "image-files")
MARKER = b"# --- config_profile ---\n"
FORMAT_HINT = "https://github.com/USER/REPO[@branch_or_tag][:subdir]"

URL_RE = re.compile(
    r"^https://github\.com/"
    r"(?P<owner>[A-Za-z0-9][A-Za-z0-9_-]*)/"
    r"(?P<repo>[A-Za-z0-9._-]+?)(?:\.git)?/?"
    r"(?:@(?P<ref>[^:@]+))?"
    r"(?::(?P<subdir>[^:@]+))?$")
REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+-]*$")
SUBDIR_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


class ProfileError(Exception):
    pass


def warn(msg):
    print(f"::warning::config_profile: {msg}")


def parse_profile_url(text):
    """Return {url, owner, repo, clone_url, ref, subdir}; raise ValueError (message for the user)."""
    raw = (text or "").strip()
    m = URL_RE.match(raw)
    if not m or m.group("repo") in (".", ".."):
        hint = ""
        if "/tree/" in raw or "/blob/" in raw:
            hint = " Jangan menyalin URL /tree/... dari browser; tulis branch sebagai @branch dan folder sebagai :subdir."
        raise ValueError(f"format tidak valid: '{raw}'. Gunakan {FORMAT_HINT}.{hint}")
    ref = m.group("ref") or ""
    if ref and (not REF_RE.match(ref) or ".." in ref or "//" in ref or ref.endswith(("/", ".", ".lock"))):
        raise ValueError(f"nama branch/tag tidak valid: '{ref}'.")
    subdir = m.group("subdir") or ""
    if subdir:
        if subdir.startswith("/") or not SUBDIR_RE.match(subdir):
            raise ValueError(f"subdir tidak valid: '{subdir}' (path relatif, tanpa spasi).")
        subdir = subdir.rstrip("/")
        if any(part in ("", ".", "..") for part in subdir.split("/")):
            raise ValueError(f"subdir tidak valid: '{subdir}' (tidak boleh berisi '.', '..' atau '//').")
    owner, repo = m.group("owner"), m.group("repo")
    return {"url": raw, "owner": owner, "repo": repo, "ref": ref, "subdir": subdir,
            "clone_url": f"https://github.com/{owner}/{repo}"}


def clone(info, dest, attempts=3):
    """One shallow clone (retried only for transient errors). Returns the commit SHA."""
    cmd = ["git", "clone", "--quiet", "--depth=1", "--single-branch"]
    if info["ref"]:
        cmd += ["--branch", info["ref"]]
    cmd += ["--", info["clone_url"], dest]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    message = ""
    for attempt in range(1, attempts + 1):
        res = subprocess.run(cmd, capture_output=True, text=True, env=env)
        if res.returncode == 0:
            return subprocess.run(["git", "-C", dest, "rev-parse", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()
        message = (res.stderr or res.stdout).strip()
        shutil.rmtree(dest, ignore_errors=True)
        permanent = ("not found", "could not read Username", "Authentication failed")
        if attempt == attempts or any(p in message for p in permanent):
            break
        time.sleep(5 * attempt)
    raise ProfileError(f"gagal clone {info['clone_url']}" + (f" @{info['ref']}" if info["ref"] else "") +
                       f": {message[-300:]} (repo harus publik, dan branch/tag harus ada).")


def parse_env(text):
    mode = "append"
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        key = key.strip()
        value = value.split("#", 1)[0].strip().strip("\"'")
        if not sep or key != "MODE":
            warn(f"baris profile.env diabaikan: '{line}'")
            continue
        mode = value.lower()
        if mode not in ("append", "replace"):
            raise ProfileError(f"profile.env: MODE harus append atau replace (bukan '{value}').")
    return mode


def find_items(base):
    """Recognised entries of the profile folder (type checked, symlinked entry points rejected)."""
    for parent in ("openwrt", "kernel"):
        path = os.path.join(base, parent)
        if os.path.lexists(path) and (os.path.islink(path) or not os.path.isdir(path)):
            raise ProfileError(f"'{parent}' harus berupa folder biasa.")
    items = []
    for rel in [PROFILE_ENV, *TEXT_FILES, *SCRIPTS]:
        path = os.path.join(base, rel)
        if os.path.lexists(path):
            if os.path.islink(path) or not os.path.isfile(path):
                raise ProfileError(f"'{rel}' harus berupa file biasa (bukan folder / symlink).")
            items.append(rel)
    for rel in DIRS:
        path = os.path.join(base, rel)
        if os.path.lexists(path):
            if os.path.islink(path) or not os.path.isdir(path):
                raise ProfileError(f"'{rel}' harus berupa folder biasa (bukan file / symlink).")
            items.append(rel)
    return items


def warn_unknown(base):
    """Typos such as openwrt/package.txt would otherwise be ignored silently."""
    known = {PROFILE_ENV, *TEXT_FILES, *SCRIPTS, *DIRS, "openwrt", "kernel"}
    for parent in ("", "openwrt", "kernel"):
        folder = os.path.join(base, parent)
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            rel = f"{parent}/{name}" if parent else name
            lowered = name.lower()
            if (rel in known or name.startswith(".") or lowered.startswith(("readme", "license"))
                    or lowered.endswith((".md", ".sample"))):
                continue
            warn(f"'{rel}' tidak dikenali dan diabaikan (cek ejaan / struktur di docs/CONFIG-PROFILE.md).")


def normalise_text(path):
    """Files edited on Windows: drop a UTF-8 BOM and turn CRLF into LF (a CRLF script cannot run)."""
    with open(path, "rb") as fh:
        data = fh.read()
    clean = data[3:] if data.startswith(b"\xef\xbb\xbf") else data
    clean = clean.replace(b"\r\n", b"\n")
    if clean != data:
        with open(path, "wb") as fh:
            fh.write(clean)


def is_uci_default(rel_dir, root, name):
    rel = os.path.relpath(os.path.join(root, name), rel_dir).replace(os.sep, "/")
    return rel.startswith("etc/uci-defaults/")


def stage(base, items, staging):
    """Copy the recognised entries into `staging` and normalise the text files."""
    for rel in items:
        src, dst = os.path.join(base, rel), os.path.join(staging, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if rel in DIRS:
            shutil.copytree(src, dst, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        else:
            shutil.copy2(src, dst)
            normalise_text(dst)
    for rel in OVERLAY_DIRS:
        top = os.path.join(staging, rel)
        for root, _dirs, files in os.walk(top):
            for name in files:
                path = os.path.join(root, name)
                if not os.path.islink(path) and is_uci_default(top, root, name):
                    normalise_text(path)
    bash = shutil.which("bash")
    for rel in SCRIPTS:
        if rel in items and bash:
            res = subprocess.run([bash, "-n", os.path.join(staging, rel)], capture_output=True, text=True)
            if res.returncode != 0:
                raise ProfileError(f"{rel} memiliki kesalahan sintaks bash: {res.stderr.strip()[-300:]}")


def fetch(url, out):
    """Clone the profile once and write the snapshot archive. Returns the metadata dict."""
    try:
        info = parse_profile_url(url)
    except ValueError as exc:
        raise ProfileError(str(exc)) from None
    with tempfile.TemporaryDirectory(prefix="profile-") as tmp:
        repo_dir = os.path.join(tmp, "repo")
        commit = clone(info, repo_dir)
        base = os.path.join(repo_dir, info["subdir"]) if info["subdir"] else repo_dir
        root = os.path.realpath(repo_dir)
        if os.path.realpath(base) != root and not os.path.realpath(base).startswith(root + os.sep):
            raise ProfileError("subdir menunjuk ke luar repo (symlink).")
        if not os.path.isdir(base):
            raise ProfileError(f"subdir '{info['subdir']}' tidak ada di repo profil.")
        items = find_items(base)
        warn_unknown(base)  # before the check below: a typo is the usual reason for an "empty" profile
        if not [i for i in items if i != PROFILE_ENV]:
            raise ProfileError("tidak ada isi profil yang dikenali (cek subdir dan struktur folder; "
                               "lihat docs/CONFIG-PROFILE.md).")
        mode = "append"
        if PROFILE_ENV in items:
            with open(os.path.join(base, PROFILE_ENV), encoding="utf-8-sig", errors="replace") as fh:
                mode = parse_env(fh.read())
        meta = {"url": info["url"], "ref": info["ref"], "subdir": info["subdir"], "commit": commit,
                "mode": mode, "items": items}
        staging = os.path.join(tmp, "stage")
        stage(base, items, staging)

        def anonymous(member):
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            return member

        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        payload = json.dumps(meta, indent=2).encode("utf-8")
        with tarfile.open(out, "w:gz") as tar:
            entry = tarfile.TarInfo("profile.json")
            entry.size = len(payload)
            entry.mtime = int(time.time())
            tar.addfile(entry, io.BytesIO(payload))
            tar.add(staging, arcname="profile", filter=anonymous)
    return meta


def extract(archive, dest):
    with tarfile.open(archive, "r:gz") as tar:
        if hasattr(tarfile, "tar_filter"):
            tar.extractall(dest, filter="tar")
            return
        for member in tar.getmembers():  # older Python without extraction filters
            if member.name.startswith("/") or ".." in member.name.split("/"):
                raise ProfileError(f"arsip profil berisi path tidak aman: {member.name}")
        tar.extractall(dest)


def remove(path):
    if os.path.islink(path) or os.path.isfile(path):
        os.unlink(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)


def append_text(src, dst):
    base = b""
    if os.path.isfile(dst):
        with open(dst, "rb") as fh:
            base = fh.read()
    with open(src, "rb") as fh:
        added = fh.read()
    if base:
        base = base.rstrip(b"\n") + b"\n\n" + MARKER
    data = base + added
    if data and not data.endswith(b"\n"):
        data += b"\n"
    remove(dst)
    with open(dst, "wb") as fh:
        fh.write(data)


def merge_tree(src, dst):
    """Copy src over dst without ever writing through a symlink."""
    if os.path.islink(dst) or os.path.isfile(dst):
        os.unlink(dst)
    os.makedirs(dst, exist_ok=True)
    for name in sorted(os.listdir(src)):
        source, target = os.path.join(src, name), os.path.join(dst, name)
        if os.path.isdir(source) and not os.path.islink(source):
            merge_tree(source, target)
            continue
        if os.path.isdir(target) and not os.path.islink(target):
            raise ProfileError(f"konflik: '{target}' adalah folder di repo utama tetapi file/symlink di profil.")
        remove(target)
        if os.path.islink(source):
            os.symlink(os.readlink(source), target)
        else:
            shutil.copy2(source, target)


def chmod_uci_defaults(workspace):
    for rel in OVERLAY_DIRS:
        folder = os.path.join(workspace, DIRS[rel], "etc", "uci-defaults")
        for root, _dirs, files in os.walk(folder):
            for name in files:
                path = os.path.join(root, name)
                if not os.path.islink(path):
                    os.chmod(path, 0o755)


def apply(archive, workspace, kernel_mode="compile"):
    """Apply the snapshot to the workspace. Returns the metadata dict."""
    if not os.path.isfile(archive):
        raise ProfileError(f"arsip profil tidak ditemukan: {archive}")
    with tempfile.TemporaryDirectory(prefix="profile-") as tmp:
        extract(archive, tmp)
        with open(os.path.join(tmp, "profile.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
        base, replace = os.path.join(tmp, "profile"), meta["mode"] == "replace"
        print(f"config_profile: {meta['url']} (commit {meta['commit'][:12]}, MODE={meta['mode']})")
        for rel in meta["items"]:
            src = os.path.join(base, rel)
            if rel == PROFILE_ENV:
                continue
            if rel in TEXT_FILES:
                target, action = TEXT_FILES[rel], "replace" if replace else "append"
            elif rel in SCRIPTS:
                target = SCRIPTS[rel] if replace else SCRIPTS[rel][:-len(".sh")] + ".extra.sh"
                action = "replace" if replace else "run after"
            else:
                target, action = DIRS[rel], "replace" if replace else "merge"
            dst = os.path.join(workspace, target)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if action == "append":
                append_text(src, dst)
            elif action == "merge":
                merge_tree(src, dst)
            else:
                remove(dst)
                if rel in DIRS:
                    shutil.copytree(src, dst, symlinks=True)
                else:
                    shutil.copy2(src, dst)
            print(f"  {action:9s} {rel} -> {target}")
        chmod_uci_defaults(workspace)
        if kernel_mode != "compile" and any(i.startswith("kernel/") for i in meta["items"]):
            warn(f"folder kernel/ diabaikan karena kernel_mode={kernel_mode} (tidak ada kernel yang dibangun).")
    return meta


def write_outputs(meta):
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"mode={meta['mode']}\n"
                 f"commit={meta['commit']}\n"
                 f"items={' '.join(i for i in meta['items'] if i != PROFILE_ENV)}\n")


def main():
    ap = argparse.ArgumentParser(description="External config profile")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--url", required=True)
    f.add_argument("--out", required=True)
    a = sub.add_parser("apply")
    a.add_argument("--archive", required=True)
    a.add_argument("--workspace", default=os.environ.get("GITHUB_WORKSPACE", "."))
    a.add_argument("--kernel-mode", default="compile")
    args = ap.parse_args()
    try:
        if args.cmd == "fetch":
            meta = fetch(args.url, args.out)
            write_outputs(meta)
            print(f"config_profile: snapshot commit {meta['commit'][:12]} (MODE={meta['mode']}): "
                  f"{', '.join(meta['items'])}")
        else:
            apply(args.archive, args.workspace, args.kernel_mode or "compile")
    except (ProfileError, OSError, tarfile.TarError) as exc:
        print(f"::error::config_profile: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
''',
    'scripts/run_summary.py': r'''#!/usr/bin/env python3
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
''',
    'tests/test_config_profile.py': r'''"""Tests for scripts/config_profile.py (external config profile) and the changes around it:
the single `signature` input, `config_profile` / `openwrt_size` validation, the fingerprint, the run
description and the structure of the workflows.

The profile "repository" is a real local Git repository: `url.<base>.insteadOf` makes
https://github.com/USER/REPO resolve to a directory under a temp folder, so `fetch` runs unmodified.

Run from the repository root:   python3 -m unittest discover -s tests -v
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)
import config_profile  # noqa: E402


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    if mode:
        os.chmod(path, mode)


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def script(name, *args, env=None, cwd=None):
    return subprocess.run([sys.executable, os.path.join(SCRIPTS, name), *args], capture_output=True, text=True,
                          env=env or os.environ, cwd=cwd)


class ParseUrlTest(unittest.TestCase):
    def test_accepted_forms(self):
        cases = {
            "https://github.com/me/prof": ("me", "prof", "", ""),
            "https://github.com/me/prof.git": ("me", "prof", "", ""),
            "https://github.com/me/prof/": ("me", "prof", "", ""),
            "https://github.com/me/prof@main": ("me", "prof", "main", ""),
            "https://github.com/me/prof@v1.2.3": ("me", "prof", "v1.2.3", ""),
            "https://github.com/me/prof@feature/x": ("me", "prof", "feature/x", ""),
            "https://github.com/me/prof:profiles/s905x3": ("me", "prof", "", "profiles/s905x3"),
            "https://github.com/me/prof@dev:profiles/a/": ("me", "prof", "dev", "profiles/a"),
            "  https://github.com/me/prof@dev  ": ("me", "prof", "dev", ""),
        }
        for text, (owner, repo, ref, subdir) in cases.items():
            info = config_profile.parse_profile_url(text)
            self.assertEqual((info["owner"], info["repo"], info["ref"], info["subdir"]), (owner, repo, ref, subdir), text)
            self.assertEqual(info["clone_url"], f"https://github.com/{owner}/{repo}")

    def test_rejected_forms(self):
        for text in ("", "http://github.com/me/prof", "https://gitlab.com/me/prof", "https://github.com/me",
                     "https://github.com/me/prof@", "https://github.com/me/prof:", "git@github.com:me/prof.git",
                     "https://github.com/me/prof@-evil", "https://github.com/me/prof@a..b",
                     "https://github.com/me/prof@a b", "https://github.com/me/prof:/abs",
                     "https://github.com/me/prof:../x", "https://github.com/me/prof:a/../b",
                     "https://github.com/me/prof:a b", "https://github.com/me/prof@a:b:c",
                     "https://github.com/-me/prof", "https://github.com/me/.."):
            with self.assertRaises(ValueError, msg=text):
                config_profile.parse_profile_url(text)

    def test_browser_url_gets_a_hint(self):
        with self.assertRaises(ValueError) as ctx:
            config_profile.parse_profile_url("https://github.com/me/prof/tree/main/x")
        self.assertIn("@branch", str(ctx.exception))


class GitCase(unittest.TestCase):
    """Local 'GitHub': repos live in <base>/<owner>/<repo>."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="profile-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.hub = os.path.join(self.tmp, "hub")
        self.env = dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.file://{self.hub}/.insteadOf",
                        GIT_CONFIG_VALUE_0="https://github.com/", GIT_TERMINAL_PROMPT="0",
                        GITHUB_OUTPUT=os.path.join(self.tmp, "output.txt"))
        self.env.pop("GITHUB_WORKSPACE", None)

    def git(self, repo, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                               "-C", repo, *args], check=True, capture_output=True, text=True).stdout.strip()

    def make_repo(self, files, name="prof", branch="main"):
        repo = os.path.join(self.hub, "me", name)
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", "-b", branch, repo], check=True)
        self.commit(repo, files)
        return repo

    def commit(self, repo, files, message="update"):
        for rel, text in files.items():
            write(os.path.join(repo, rel), text)
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", message)
        return self.git(repo, "rev-parse", "HEAD")

    def workspace(self, name="ws"):
        ws = os.path.join(self.tmp, name)
        shutil.rmtree(ws, ignore_errors=True)
        cfg = os.path.join(ws, "config")
        write(os.path.join(cfg, "openwrt", "seed.config"), "CONFIG_A=y\n")
        write(os.path.join(cfg, "openwrt", "packages.txt"), "luci\n")  # no trailing "\n" issue tested separately
        write(os.path.join(cfg, "openwrt", "sources.txt"), "feed base https://example.com/base.git")
        write(os.path.join(cfg, "openwrt", "diy-part1.sh"), "set -e\necho base1\nexit 0\n")
        write(os.path.join(cfg, "openwrt", "diy-part2.sh"), "echo base2\n")
        write(os.path.join(cfg, "openwrt", "files", "etc", "keep.conf"), "keep\n")
        write(os.path.join(cfg, "openwrt", "files", "etc", "uci-defaults", "10-base"), "# base\n", 0o755)
        write(os.path.join(cfg, "image-files", "etc", "banner"), "base\n")
        write(os.path.join(cfg, "kernel", "config.fragment"), "CONFIG_K=y\n")
        write(os.path.join(cfg, "kernel", "modules.txt"), "mod1|https://example.com/m1.git\n")
        write(os.path.join(cfg, "kernel", "modules-remove.txt"), "")
        write(os.path.join(cfg, "kernel", "patches", "README.md"), "base\n")
        write(os.path.join(cfg, "kernel", "external", "README.md"), "base\n")
        return ws

    def fetch(self, url, out=None):
        out = out or os.path.join(self.tmp, "snap.tar.gz")
        return script("config_profile.py", "fetch", "--url", url, "--out", out, env=self.env), out

    def apply(self, archive, ws, kernel_mode="compile"):
        return script("config_profile.py", "apply", "--archive", archive, "--workspace", ws,
                      "--kernel-mode", kernel_mode, env=self.env)

    def run_ok(self, url, ws=None, kernel_mode="compile"):
        proc, out = self.fetch(url)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        ws = ws or self.workspace()
        proc = self.apply(out, ws, kernel_mode)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return ws, proc


FULL_PROFILE = {
    "profile.env": "# comment\nMODE=append\n",
    "openwrt/seed.config": "CONFIG_B=y",
    "openwrt/packages.txt": "luci-app-x\n-ppp\n",
    "openwrt/sources.txt": "feed extra https://example.com/extra.git\n",
    "openwrt/diy-part1.sh": "echo profile1\nexit 0\n",
    "openwrt/diy-part2.sh": "echo profile2\n",
    "openwrt/files/etc/profile.conf": "p\n",
    "openwrt/files/etc/uci-defaults/20-profile": "# profile\n",
    "image-files/etc/banner": "profile\n",
    "image-files/etc/uci-defaults/30-img": "# img\n",
    "kernel/config.fragment": "CONFIG_P=m\n",
    "kernel/modules.txt": "mod2|https://example.com/m2.git\n",
    "kernel/modules-remove.txt": "oldmod\n",
    "kernel/patches/fix.patch": "--- a\n+++ b\n",
    "kernel/external/drv/Makefile": "obj-m += drv.o\n",
}


class AppendModeTest(GitCase):
    def test_text_files_are_appended_with_a_newline_separator(self):
        self.make_repo(FULL_PROFILE)
        ws, _ = self.run_ok("https://github.com/me/prof")
        cfg = os.path.join(ws, "config")
        packages = read(os.path.join(cfg, "openwrt", "packages.txt"))
        self.assertTrue(packages.startswith("luci\n"))
        self.assertIn("\nluci-app-x\n-ppp\n", packages)
        self.assertTrue(packages.endswith("\n"))
        # the base file had no trailing newline: the last base line must not be glued to the profile
        sources = read(os.path.join(cfg, "openwrt", "sources.txt"))
        self.assertIn("feed base https://example.com/base.git\n", sources)
        self.assertIn("feed extra https://example.com/extra.git\n", sources)
        self.assertEqual(read(os.path.join(cfg, "openwrt", "seed.config")).splitlines()[-1], "CONFIG_B=y")
        self.assertIn("CONFIG_P=m", read(os.path.join(cfg, "kernel", "config.fragment")))
        self.assertIn("CONFIG_K=y", read(os.path.join(cfg, "kernel", "config.fragment")))
        self.assertIn("mod2|", read(os.path.join(cfg, "kernel", "modules.txt")))
        self.assertEqual(read(os.path.join(cfg, "kernel", "modules-remove.txt")), "oldmod\n")

    def test_diy_scripts_are_not_merged_but_kept_separate(self):
        self.make_repo(FULL_PROFILE)
        ws, _ = self.run_ok("https://github.com/me/prof")
        cfg = os.path.join(ws, "config", "openwrt")
        self.assertEqual(read(os.path.join(cfg, "diy-part1.sh")), "set -e\necho base1\nexit 0\n")
        self.assertEqual(read(os.path.join(cfg, "diy-part2.sh")), "echo base2\n")
        self.assertEqual(read(os.path.join(cfg, "diy-part1.extra.sh")), "echo profile1\nexit 0\n")
        self.assertEqual(read(os.path.join(cfg, "diy-part2.extra.sh")), "echo profile2\n")

    def test_directories_are_merged_and_uci_defaults_become_executable(self):
        self.make_repo(FULL_PROFILE)
        ws, _ = self.run_ok("https://github.com/me/prof")
        cfg = os.path.join(ws, "config")
        self.assertEqual(read(os.path.join(cfg, "openwrt", "files", "etc", "keep.conf")), "keep\n")  # base kept
        self.assertEqual(read(os.path.join(cfg, "openwrt", "files", "etc", "profile.conf")), "p\n")
        self.assertEqual(read(os.path.join(cfg, "image-files", "etc", "banner")), "profile\n")  # profile wins
        self.assertTrue(os.path.isfile(os.path.join(cfg, "kernel", "patches", "README.md")))
        self.assertTrue(os.path.isfile(os.path.join(cfg, "kernel", "patches", "fix.patch")))
        self.assertTrue(os.path.isfile(os.path.join(cfg, "kernel", "external", "drv", "Makefile")))
        for rel in ("openwrt/files/etc/uci-defaults/20-profile", "image-files/etc/uci-defaults/30-img"):
            self.assertTrue(os.access(os.path.join(cfg, rel), os.X_OK), rel)

    def test_mode_defaults_to_append_without_profile_env(self):
        files = dict(FULL_PROFILE)
        del files["profile.env"]
        self.make_repo(files)
        proc, out = self.fetch("https://github.com/me/prof")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with tarfile.open(out) as tar:
            meta = json.load(tar.extractfile("profile.json"))
        self.assertEqual(meta["mode"], "append")
        self.assertNotIn("profile.env", meta["items"])

    def test_outputs_for_the_workflow(self):
        repo = self.make_repo(FULL_PROFILE)
        proc, _ = self.fetch("https://github.com/me/prof")
        self.assertEqual(proc.returncode, 0)
        outputs = read(self.env["GITHUB_OUTPUT"])
        self.assertIn("mode=append", outputs)
        self.assertIn(f"commit={self.git(repo, 'rev-parse', 'HEAD')}", outputs)
        self.assertIn("openwrt/packages.txt", outputs)


class ReplaceModeTest(GitCase):
    def test_present_files_and_directories_replace_their_counterparts(self):
        self.make_repo({
            "profile.env": "MODE=replace\n",
            "openwrt/packages.txt": "only-this\n",
            "openwrt/diy-part1.sh": "echo replaced\n",
            "openwrt/files/etc/new.conf": "new\n",
            "kernel/patches/new.patch": "p\n",
        })
        ws, _ = self.run_ok("https://github.com/me/prof")
        cfg = os.path.join(ws, "config")
        self.assertEqual(read(os.path.join(cfg, "openwrt", "packages.txt")), "only-this\n")
        self.assertEqual(read(os.path.join(cfg, "openwrt", "diy-part1.sh")), "echo replaced\n")
        self.assertFalse(os.path.exists(os.path.join(cfg, "openwrt", "diy-part1.extra.sh")))
        # the whole directory is replaced ...
        self.assertFalse(os.path.exists(os.path.join(cfg, "openwrt", "files", "etc", "keep.conf")))
        self.assertTrue(os.path.isfile(os.path.join(cfg, "openwrt", "files", "etc", "new.conf")))
        self.assertFalse(os.path.exists(os.path.join(cfg, "kernel", "patches", "README.md")))
        # ... and what the profile does not mention is untouched
        self.assertEqual(read(os.path.join(cfg, "openwrt", "seed.config")), "CONFIG_A=y\n")
        self.assertEqual(read(os.path.join(cfg, "openwrt", "diy-part2.sh")), "echo base2\n")
        self.assertTrue(os.path.isfile(os.path.join(cfg, "image-files", "etc", "banner")))
        self.assertTrue(os.path.isfile(os.path.join(cfg, "kernel", "external", "README.md")))

    def test_invalid_mode_is_an_error(self):
        self.make_repo({"profile.env": "MODE=merge\n", "openwrt/packages.txt": "x\n"})
        proc, _ = self.fetch("https://github.com/me/prof")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("MODE", proc.stderr)


class SnapshotTest(GitCase):
    def test_force_push_after_the_snapshot_changes_nothing(self):
        repo = self.make_repo({"openwrt/packages.txt": "from-first-commit\n"})
        proc, archive = self.fetch("https://github.com/me/prof")
        self.assertEqual(proc.returncode, 0)
        # the owner force-pushes while the build is running
        self.git(repo, "checkout", "-q", "--orphan", "rewritten")
        self.commit(repo, {"openwrt/packages.txt": "from-rewritten-history\n"})
        self.git(repo, "branch", "-q", "-M", "main")
        ws1, ws2 = self.workspace("ws1"), self.workspace("ws2")  # two "jobs", each with a fresh checkout
        self.assertEqual(self.apply(archive, ws1).returncode, 0)
        self.assertEqual(self.apply(archive, ws2).returncode, 0)
        for ws in (ws1, ws2):  # every job sees the same bytes, none contacts the repository
            text = read(os.path.join(ws, "config", "openwrt", "packages.txt"))
            self.assertIn("from-first-commit", text)
            self.assertNotIn("rewritten", text)

    def test_apply_needs_no_network_or_git(self):
        self.make_repo({"openwrt/packages.txt": "x\n"})
        _, archive = self.fetch("https://github.com/me/prof")
        env = dict(self.env, PATH="/nonexistent")  # no git on PATH
        proc = subprocess.run([sys.executable, os.path.join(SCRIPTS, "config_profile.py"), "apply", "--archive", archive,
                               "--workspace", self.workspace()], capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class SourceSelectionTest(GitCase):
    def test_ref_and_subdir(self):
        repo = self.make_repo({"openwrt/packages.txt": "main-pkg\n"})
        self.git(repo, "checkout", "-q", "-b", "dev")
        self.commit(repo, {"openwrt/packages.txt": "dev-pkg\n", "profiles/a/openwrt/packages.txt": "sub-dev\n"})
        self.git(repo, "tag", "v1")
        self.git(repo, "checkout", "-q", "main")
        for url, expect in (("https://github.com/me/prof", "main-pkg"),
                            ("https://github.com/me/prof@dev", "dev-pkg"),
                            ("https://github.com/me/prof@v1", "dev-pkg"),
                            ("https://github.com/me/prof@dev:profiles/a", "sub-dev")):
            ws, _ = self.run_ok(url)
            self.assertIn(expect, read(os.path.join(ws, "config", "openwrt", "packages.txt")), url)

    def test_unknown_ref_and_missing_subdir_are_clear_errors(self):
        self.make_repo({"openwrt/packages.txt": "x\n"})
        proc, _ = self.fetch("https://github.com/me/prof@nope")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("gagal clone", proc.stderr)
        proc, _ = self.fetch("https://github.com/me/prof:missing")
        self.assertIn("subdir", proc.stderr)
        proc, _ = self.fetch("https://github.com/me/absent")
        self.assertNotEqual(proc.returncode, 0)


class ContentChecksTest(GitCase):
    def test_nothing_recognised_is_an_error_and_typos_are_warned(self):
        self.make_repo({"README.md": "hi\n", "openwrt/package.txt": "typo\n"})
        proc, _ = self.fetch("https://github.com/me/prof")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("tidak ada isi profil", proc.stderr)
        self.assertIn("openwrt/package.txt", proc.stdout)  # warned about the misspelt name

    def test_symlinked_entry_points_are_rejected(self):
        repo = self.make_repo({"openwrt/packages.txt": "x\n", "secret.txt": "s\n"})
        os.symlink("../secret.txt", os.path.join(repo, "openwrt", "seed.config"))
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "link")
        proc, _ = self.fetch("https://github.com/me/prof")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("seed.config", proc.stderr)

    def test_symlinks_inside_overlays_are_preserved_not_followed(self):
        repo = self.make_repo({"openwrt/files/etc/real": "r\n"})
        os.symlink("/tmp/localtime", os.path.join(repo, "openwrt", "files", "etc", "localtime"))
        os.symlink("/etc/passwd", os.path.join(repo, "openwrt", "files", "etc", "leak"))
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "links")
        ws, _ = self.run_ok("https://github.com/me/prof")
        etc = os.path.join(ws, "config", "openwrt", "files", "etc")
        self.assertTrue(os.path.islink(os.path.join(etc, "localtime")))
        self.assertEqual(os.readlink(os.path.join(etc, "leak")), "/etc/passwd")  # a link, not the runner's file

    def test_crlf_and_bom_are_normalised(self):
        self.make_repo({"openwrt/packages.txt": "\ufefffoo\r\nbar\r\n", "openwrt/diy-part2.sh": "echo x\r\n",
                        "openwrt/files/etc/uci-defaults/10-win": "# a\r\n"})
        ws, _ = self.run_ok("https://github.com/me/prof")
        cfg = os.path.join(ws, "config", "openwrt")
        with open(os.path.join(cfg, "packages.txt"), "rb") as fh:
            self.assertNotIn(b"\r", fh.read())
        self.assertNotIn("\ufeff", read(os.path.join(cfg, "packages.txt")))
        with open(os.path.join(cfg, "diy-part2.extra.sh"), "rb") as fh:
            self.assertEqual(fh.read(), b"echo x\n")
        with open(os.path.join(cfg, "files", "etc", "uci-defaults", "10-win"), "rb") as fh:
            self.assertEqual(fh.read(), b"# a\n")

    @unittest.skipUnless(shutil.which("bash"), "bash required")
    def test_syntax_error_in_a_diy_script_fails_fast(self):
        self.make_repo({"openwrt/diy-part1.sh": "if then fi (\n"})
        proc, _ = self.fetch("https://github.com/me/prof")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("diy-part1.sh", proc.stderr)

    def test_kernel_folder_is_reported_as_ignored_outside_compile_mode(self):
        self.make_repo({"kernel/modules.txt": "m|https://example.com/m.git\n", "openwrt/packages.txt": "x\n"})
        _, proc = self.run_ok("https://github.com/me/prof", kernel_mode="ophub")
        self.assertIn("kernel_mode=ophub", proc.stdout)

    def test_a_folder_in_the_base_repo_cannot_be_overwritten_by_a_profile_file(self):
        self.make_repo({"openwrt/files/etc/keep.conf/x": "now a directory in the profile\n"})
        proc, archive = self.fetch("https://github.com/me/prof")
        self.assertEqual(proc.returncode, 0)
        ws = self.workspace()  # keep.conf is a FILE here, a directory in the profile: the profile wins cleanly
        self.assertEqual(self.apply(archive, ws).returncode, 0)
        self.assertTrue(os.path.isfile(os.path.join(ws, "config", "openwrt", "files", "etc", "keep.conf", "x")))


class FingerprintTest(GitCase):
    def fingerprint(self, ws):
        shutil.copytree(SCRIPTS, os.path.join(ws, "scripts"), dirs_exist_ok=True)
        env = dict(os.environ, OWRT_REF="v25.12.6", OWRT_SHA="abc", REPO_SLUG="me/repo", KERNEL_MODE="compile")
        proc = script("rootfs_cache.py", "fingerprint", "--workspace", ws, "--offline", env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return re.search(r"rootfs fingerprint: (\w+)", proc.stdout).group(1), proc.stdout

    def test_extra_diy_scripts_change_the_fingerprint(self):
        base = self.workspace()
        fp0, _ = self.fingerprint(base)
        self.make_repo({"openwrt/diy-part2.sh": "echo profile2\n"})
        with_profile, _ = self.run_ok("https://github.com/me/prof")
        fp1, out = self.fingerprint(with_profile)
        self.assertNotEqual(fp0, fp1)
        self.assertIn("diy2_extra", out)
        self.assertNotIn("diy1_extra", out)
        edited = self.commit(os.path.join(self.hub, "me", "prof"), {"openwrt/diy-part2.sh": "echo changed\n"})
        self.assertTrue(edited)
        with_edit, _ = self.run_ok("https://github.com/me/prof")
        self.assertNotEqual(fp1, self.fingerprint(with_edit)[0])

    def test_profile_changes_outside_the_rootfs_do_not_change_it(self):
        repo = self.make_repo({"openwrt/packages.txt": "x\n", "kernel/modules.txt": "m|https://e.com/m.git\n"})
        first, _ = self.run_ok("https://github.com/me/prof")
        fp1 = self.fingerprint(first)[0]
        self.commit(repo, {"kernel/modules.txt": "m|https://e.com/other.git\n", "image-files/etc/x": "1\n"})
        second, _ = self.run_ok("https://github.com/me/prof")
        self.assertEqual(fp1, self.fingerprint(second)[0])

    def test_dangling_and_directory_symlinks_do_not_crash_the_fingerprint(self):
        ws = self.workspace()
        etc = os.path.join(ws, "config", "openwrt", "files", "etc")
        os.symlink("/tmp/does-not-exist-on-the-runner", os.path.join(etc, "localtime"))
        os.symlink("real-dir", os.path.join(etc, "linkdir"))
        fp1, _ = self.fingerprint(ws)
        os.unlink(os.path.join(etc, "localtime"))
        os.symlink("/tmp/another-target", os.path.join(etc, "localtime"))
        self.assertNotEqual(fp1, self.fingerprint(ws)[0])  # the link target is part of the content


class CheckInputsTest(unittest.TestCase):
    def run_check(self, kind="image", **inputs):
        tmp = tempfile.mkdtemp(prefix="check-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("IN_")}
        env.update(GITHUB_OUTPUT=os.path.join(tmp, "out"), GITHUB_STEP_SUMMARY=os.path.join(tmp, "sum"),
                   GITHUB_REPOSITORY="me/repo", SERIES_BRANCH="openwrt-25.12", ALL_KERNEL_VERSIONS="6.12.y 6.18.y")
        env.update({"IN_" + k.upper(): v for k, v in inputs.items()})
        proc = script("check_inputs.py", kind, env=env)
        outputs = {}
        self.summary = read(env["GITHUB_STEP_SUMMARY"]) if os.path.exists(env["GITHUB_STEP_SUMMARY"]) else ""
        if os.path.exists(env["GITHUB_OUTPUT"]):
            for line in read(env["GITHUB_OUTPUT"]).splitlines():
                key, _, value = line.partition("=")
                outputs[key] = value
        return proc, outputs

    BASE = dict(kernel_mode="ophub", openwrt_kernel="6.12.y", openwrt_board="s905x3")

    def test_one_signature_names_kernel_and_image(self):
        for raw, sign, builder in (("", "-custom", "custom"), ("nama", "-nama", "nama"),
                                   ("-nama", "-nama", "nama"), ("my name", "-my-name", "my-name"),
                                   ("rel_1.2", "-rel_1.2", "rel_1.2")):
            proc, out = self.run_check(signature=raw, **self.BASE)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual((out["kernel_sign"], out["builder"]), (sign, builder), raw)

    def test_signature_is_not_a_compile_only_option(self):
        proc, _ = self.run_check(signature="mine", **self.BASE)  # kernel_mode=ophub: used for the image banner only
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_bad_signatures(self):
        for raw in ("a/b", "x" * 41, "na$me", ".hidden", "_x"):
            proc, _ = self.run_check(signature=raw, **self.BASE)
            self.assertEqual(proc.returncode, 1, raw)
            self.assertIn("signature", proc.stdout)

    def test_kernel_workflow_uses_the_same_signature(self):
        proc, out = self.run_check("kernel", signature="nama", kernel_version="6.12.y")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(out["sign"], "-nama")

    def test_config_profile_format(self):
        proc, _ = self.run_check(config_profile="https://github.com/me/prof@v1:sub", signature="x", **self.BASE)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("config_profile", self.summary)
        proc, _ = self.run_check(config_profile="github.com/me/prof", signature="x", **self.BASE)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("config_profile", proc.stdout)
        proc, _ = self.run_check("kernel", config_profile="https://example.com/x", kernel_version="6.12.y")
        self.assertEqual(proc.returncode, 1)

    def test_openwrt_size_matches_what_remake_accepts(self):
        for size, ok in (("", True), ("1024", True), ("2048", True), ("512/2048", True), ("256/1024", True),
                         ("512", False), ("1023", False), ("128/2048", False), ("512/512", False), ("abc", False),
                         ("512/", False)):
            proc, _ = self.run_check(openwrt_size=size, signature="x", **self.BASE)
            self.assertEqual(proc.returncode == 0, ok, size)


class DashArgumentTest(unittest.TestCase):
    """A bare value such as `-ppp` (the documented way to REMOVE something) used to crash argparse."""

    def test_extra_packages_and_config_starting_with_a_dash(self):
        tmp = tempfile.mkdtemp(prefix="dash-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        write(os.path.join(tmp, "seed"), "CONFIG_X=y\n")
        out = os.path.join(tmp, "out")
        proc = script("openwrt_config.py", "compose", "--seed", os.path.join(tmp, "seed"),
                      "--extra-packages=-ppp", "--extra-config=-CONFIG_X", "--out", out)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = read(out)
        self.assertIn("# CONFIG_PACKAGE_ppp is not set", text)
        self.assertIn("# CONFIG_X is not set", text)

    def test_kernel_config_spec_starting_with_a_dash(self):
        tmp = tempfile.mkdtemp(prefix="dash-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        write(os.path.join(tmp, "src", "config-6.12"), "CONFIG_BAR=y\n")
        proc = script("kernel_config.py", "apply", "--src", os.path.join(tmp, "src"), "--dst", os.path.join(tmp, "dst"),
                      "--spec=-CONFIG_BAR")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_no_call_passes_a_user_value_as_a_separate_argument(self):
        pattern = re.compile(r"--(spec|extra-packages|extra-config|custom|kernels|mode)\s+\"")
        offenders = []
        for folder in ("scripts", os.path.join(".github", "workflows"), os.path.join(".github", "actions")):
            for root, _dirs, files in os.walk(os.path.join(ROOT, folder)):
                for name in files:
                    path = os.path.join(root, name)
                    if name.endswith((".sh", ".yml", ".py")) and pattern.search(read(path)):
                        offenders.append(os.path.relpath(path, ROOT))
        self.assertEqual(offenders, [], "use --option=\"${VALUE}\" so a value starting with '-' is not read as an option")


class SourcesOverrideTest(unittest.TestCase):
    def test_a_later_feed_line_replaces_an_earlier_one(self):
        tmp = tempfile.mkdtemp(prefix="sources-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        write(os.path.join(tmp, "owrt", "feeds.conf.default"), "src-git packages https://example.com/packages.git\n")
        write(os.path.join(tmp, "sources.txt"), "feed amnezia https://example.com/old.git\n")
        proc = script("openwrt_config.py", "sources", "--owrt", os.path.join(tmp, "owrt"),
                      "--file", os.path.join(tmp, "sources.txt"),
                      "--spec=feed amnezia https://example.com/new.git main; feed other https://example.com/o.git")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        feeds = read(os.path.join(tmp, "owrt", "feeds.conf.default"))
        self.assertIn("src-git amnezia https://example.com/new.git;main", feeds)
        self.assertNotIn("old.git", feeds)
        self.assertEqual(feeds.count("src-git amnezia"), 1)
        self.assertIn("src-git other", feeds)


class RunSummaryTest(unittest.TestCase):
    def run_summary(self, kind, **env):
        tmp = tempfile.mkdtemp(prefix="summary-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        full = {k: v for k, v in os.environ.items() if not k.startswith(("IN_", "PLAN_", "PROFILE_"))}
        full.update(GITHUB_STEP_SUMMARY=os.path.join(tmp, "sum.md"))
        full.update(env)
        proc = script("run_summary.py", kind, env=full)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return read(os.path.join(tmp, "sum.md")), proc.stdout

    def test_image_summary_lists_only_what_was_filled_in(self):
        text, notice = self.run_summary(
            "image", IN_OPENWRT_RELEASE="latest-stable", IN_OPENWRT_BOARD="s905x3", IN_KERNEL_MODE="compile",
            IN_OPENWRT_KERNEL="6.12.y", IN_KERNEL_USAGE="stable", IN_SIGNATURE="nama", PLAN_SIGNATURE="nama",
            PLAN_REF="v25.12.6", PLAN_SHA="0123456789abcdef", PLAN_FP="aaaabbbbccccdddd", PLAN_CACHED="true",
            PLAN_BOARDS="1", IN_EXTRA_PACKAGES="luci-app-x -ppp pkg:m", IN_KERNEL_MODULES_EXTRA="m|https://e.com/m.git",
            IN_CONFIG_PROFILE="https://github.com/me/prof", PROFILE_MODE="append", PROFILE_COMMIT="f" * 40,
            PROFILE_ITEMS="openwrt/packages.txt kernel/modules.txt")
        for expected in ("aaaabbbbccccdddd", "dipakai ulang", "`-nama`", "**Paket ditambah:** `luci-app-x`",
                         "**Paket dihapus:** `ppp`", "(:m)", "kernel_modules_extra", "https://github.com/me/prof",
                         "MODE=append", "`kernel/modules.txt`", "Tidak diisi:", "`extra_config`"):
            self.assertIn(expected, text)
        self.assertNotIn("**extra_config**", text)  # empty inputs are summarised, not listed
        self.assertIn("::notice", notice)
        self.assertIn("rootfs aaaabbbbccccdddd", notice)

    def test_nothing_filled_in(self):
        text, _ = self.run_summary("image", IN_SIGNATURE="custom", IN_KERNEL_MODE="ophub", PLAN_REF="v25.12.6")
        self.assertIn("tidak dipakai", text)  # no profile
        self.assertNotIn("kernel_modules_extra", text)  # kernel customisation is irrelevant for kernel_mode=ophub

    def test_check_only_banner_and_kernel_report(self):
        text, notice = self.run_summary("kernel", IN_CHECK_ONLY="true", IN_KERNEL_VERSION="6.18.y", IN_SIGNATURE="-x",
                                        IN_KERNEL_USAGE="stable", PLAN_SIGNATURE="-x")
        self.assertIn("MODE CEK SAJA", text)
        self.assertIn("`uname -r` berakhiran `-x`", text)
        self.assertIn("kernel_stable", notice)


class WorkflowShapeTest(unittest.TestCase):
    def workflow(self, name):
        return read(os.path.join(ROOT, ".github", "workflows", name))

    def input_names(self, text):
        block = text.split("  workflow_dispatch:\n    inputs:\n", 1)[1].split("\nenv:\n", 1)[0].split("\npermissions:\n", 1)[0]
        return re.findall(r"^      ([a-z_]+):\n        description:", block, re.M)

    def test_input_counts_and_the_new_inputs(self):
        build = self.input_names(self.workflow("build-openwrt-image.yml"))
        kernel = self.input_names(self.workflow("compile-kernel.yml"))
        self.assertLessEqual(len(build), 25, "GitHub allows at most 25 workflow_dispatch inputs")
        for names in (build, kernel):
            self.assertEqual(names.count("config_profile"), 1)
            self.assertEqual(names.count("signature"), 1)
            self.assertNotIn("kernel_sign", names)
        self.assertNotIn("builder_name", build)

    def test_every_input_used_is_declared_and_every_declared_input_is_used(self):
        for name in ("build-openwrt-image.yml", "compile-kernel.yml", "delete-older-releases-workflows.yml"):
            text = self.workflow(name)
            declared = set(self.input_names(text))
            used = set(re.findall(r"\binputs\.(\w+)", text))
            self.assertEqual(used - declared, set(), f"{name}: inputs used but not declared")
            self.assertEqual(declared - used, set(), f"{name}: inputs declared but never used")

    def test_every_job_output_that_is_referenced_exists(self):
        for name in ("build-openwrt-image.yml", "compile-kernel.yml"):
            text = self.workflow(name)
            jobs = "\n" + text.split("\njobs:\n", 1)[1]
            for job, output in sorted(set(re.findall(r"needs\.([\w-]+)\.outputs\.(\w+)", text))):
                block = jobs.split(f"\n  {job}:\n", 1)[1]
                block = re.split(r"\n  [\w-]+:\n", block, 1)[0]
                outputs = block.split("    outputs:\n", 1)[1].split("    steps:\n", 1)[0]
                self.assertRegex(outputs, rf"(?m)^      {output}: ", f"{name}: needs.{job}.outputs.{output}")

    def test_descriptions_are_in_the_basic_group(self):
        for name in ("build-openwrt-image.yml", "compile-kernel.yml"):
            text = self.workflow(name)
            for key in ("signature", "config_profile"):
                self.assertRegex(text, rf'      {key}:\n        description: "\[DASAR\] ')

    def test_run_names_are_set_and_differ_from_the_workflow_names(self):
        for name in ("build-openwrt-image.yml", "compile-kernel.yml"):
            text = self.workflow(name)
            self.assertRegex(text, r"(?m)^run-name: ")
            self.assertIn("inputs.signature", text.split("run-name:", 1)[1].splitlines()[0])

    def test_release_uploads_never_reset_the_release_metadata(self):
        for name in os.listdir(os.path.join(ROOT, ".github", "workflows")):
            self.assertNotRegex(self.workflow(name), r"allow_updates:\s*true", name)

    def test_profile_snapshot_lifecycle(self):
        build, kernel = self.workflow("build-openwrt-image.yml"), self.workflow("compile-kernel.yml")
        for text in (build, kernel):
            self.assertIn("name: config-profile", text)
            self.assertIn("retention-days: 1", text)
            self.assertEqual(text.count("config_profile.py fetch"), 1)  # cloned exactly once per run
        # build: applied before the fingerprint, cleaned up inside the existing finalize job
        self.assertLess(build.index("Apply config profile"), build.index("Rootfs fingerprint"))
        self.assertNotRegex(build, r"(?m)^  cleanup:")
        finalize = build.split("\n  finalize:\n", 1)[1]
        self.assertIn("inputs.config_profile != '' && needs.package.result == 'success'", finalize)
        # kernel: small closing job
        cleanup = kernel.split("\n  cleanup:\n", 1)[1]
        self.assertIn("needs.build.result == 'success'", cleanup)
        for job in ("check-kernel", "kernel", "rootfs", "package"):
            body = build.split(f"\n  {job}:\n", 1)[1].split("\n  #-----", 1)[0]
            self.assertIn("apply-profile", body, job)
        for job in ("check", "build"):
            body = kernel.split(f"\n  {job}:\n", 1)[1].split("\n  build:\n" if job == "check" else "\n  cleanup:\n", 1)[0]
            self.assertIn("apply-profile", body, job)

    def test_rootfs_job_does_not_hand_the_token_to_profile_scripts(self):
        build = self.workflow("build-openwrt-image.yml")
        body = build.split("\n  rootfs:\n", 1)[1].split("\n  #-----", 1)[0]
        job_env = body.split("    steps:\n", 1)[0]
        code = "\n".join(line for line in job_env.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("GH_TOKEN", code)
        self.assertIn("persist-credentials: false", body)

    def test_cleanup_workflow_protects_the_caches(self):
        text = self.workflow("delete-older-releases-workflows.yml")
        self.assertIn("uses: ophub/delete-releases-workflows@main", text)
        self.assertIn('default: "rootfs_cache/kernel_"', text)
        self.assertIn("'rootfs_cache/kernel_'", text)  # the scheduled run has no inputs
        for real_input in re.findall(r"^          ([a-z_]+): ", text.split("with:\n", 1)[1], re.M):
            self.assertIn(real_input, ("gh_token", "delete_releases", "releases_keep_latest", "releases_keep_keyword",
                                       "delete_tags", "delete_workflows", "workflows_keep_day", "workflows_keep_keyword"))


if __name__ == "__main__":
    unittest.main()
''',
})
if __name__ == "__main__":
    sys.exit(main())
