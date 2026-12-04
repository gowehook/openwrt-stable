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
        user-owned files (created only once): config/**, README.md, .gitignore
  4. Records the upstream fingerprint in .ophub-sync.json so the next run can tell you
     exactly which OPHUB parts changed.

EXAMPLES
  python3 sync_ophub.py --out ./openwrt-stable-ophub            # auto-detect / download OPHUB
  python3 sync_ophub.py --out . --openwrt ../amlogic-s9xxx-openwrt-main.zip \\
                        --armbian ../amlogic-s9xxx-armbian-main.zip
  python3 sync_ophub.py --out . --check                          # CI: exit 1 when out of date
  python3 sync_ophub.py --out . --dry-run                        # show what would change
  python3 sync_ophub.py --out ./repo --zip ./repo.zip            # also write a reproducible zip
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

GENERATOR_VERSION = 1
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
OPENWRT_RELEASE_DEFAULTS = ["v25.12.6", "v25.12.5", "v24.10.8"]
OPENWRT_RELEASE_KEYWORDS = ["latest-stable", "old-stable"]
OPENWRT_BRANCH_DEFAULTS = ["openwrt-25.12", "openwrt-24.10"]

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

USER_OWNED_PREFIXES = ("config/", "README.md", ".gitignore")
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
        "ACTION_UPLOAD_ARTIFACT": v["action_upload_artifact"],
        "ACTION_DOWNLOAD_ARTIFACT": v["action_download_artifact"],
        "OPHUB_OPENWRT_ACTION": v["action_openwrt"], "OPHUB_ARMBIAN_ACTION": v["action_armbian"],
        "OPHUB_UPLOAD_ACTION": v["action_upload"], "OPHUB_OPENWRT_REPO": v["openwrt_repo"],
        "OPHUB_OPENWRT_ACTION_PATH": v["openwrt_action_path"],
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
        if exists and is_user_owned(rel) and not args.force_user_files:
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
    """Latest 3 patch tags of the newest 2 stable series (needs network + git)."""
    res = subprocess.run(["git", "ls-remote", "--refs", "--tags", "https://github.com/openwrt/openwrt", "refs/tags/v*"],
                         capture_output=True, text=True, timeout=timeout, check=True)
    tags = set()
    for line in res.stdout.splitlines():
        m = re.search(r"refs/tags/v(\d+)\.(\d+)\.(\d+)$", line)
        if m:
            tags.add(tuple(int(x) for x in m.groups()))
    series = sorted({t[:2] for t in tags}, reverse=True)[:2]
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
                    help="also overwrite user-owned files (config/**, README.md)")
    ap.add_argument("--force", action="store_true", help="continue despite compatibility problems")
    ap.add_argument("--zip", metavar="FILE", help="also write a reproducible zip of the repository")
    ap.add_argument("--version", action="version", version=f"sync_ophub {GENERATOR_VERSION}")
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
    # Optional sources (luci / upload) that were not available this time keep their old fingerprint
    # so that they are not reported as "changed".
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
    new_lock = {"generator_version": GENERATOR_VERSION, "fingerprints": fps, "values": values_for_lock,
                "openwrt_releases": releases}
    files[LOCK_NAME] = json.dumps(new_lock, indent=2, sort_keys=True) + "\n"

    changes = summarize_changes(lock, new_lock)
    info("Upstream status: " + ("no change since last sync" if not changes else f"{len(changes)} change(s)"))
    for c in changes[:25]:
        print(f"         - {c}")

    stats = write_files(out, files, args)
    print(f"created={len(stats['created'])} updated={len(stats['updated'])} "
          f"unchanged={len(stats['unchanged'])} kept(user)={len(stats['kept'])}")
    for rel in stats["created"] + stats["updated"]:
        tag = "would write" if (args.dry_run or args.check) else "wrote"
        print(f"  {tag}: {rel}")

    if args.zip and not (args.dry_run or args.check):
        make_zip(out, os.path.abspath(args.zip), os.path.basename(out.rstrip(os.sep)))
    if args.check and (stats["created"] or stats["updated"]):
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
  recipes:
    description: "Recipe names (config/recipes/*.conf), comma separated"
    default: ""
  use_patches:
    description: "Apply patches from config/kernel/patches"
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

    - name: Cache ccache
      uses: @@ACTION_CACHE@@
      with:
        path: /builder/ccache
        key: kernel-${{ inputs.kernel_toolchain }}-${{ inputs.kernel_version }}-${{ env.source_hash }}
        restore-keys: |
          kernel-${{ inputs.kernel_toolchain }}-${{ inputs.kernel_version }}-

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
        RECIPES: ${{ inputs.recipes }}
        KERNEL_SERIES: ${{ inputs.kernel_version }}
        USE_PATCHES: ${{ inputs.use_patches }}
        KERNEL_PACKAGE: ${{ inputs.kernel_package }}
        DELETE_SOURCE: ${{ inputs.delete_source }}
      run: bash "${GITHUB_WORKSPACE}/scripts/kernel_prepare.sh"

    - name: Compile the kernel [ ${{ inputs.kernel_version }} ]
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
      shell: bash
      env:
        WORKSPACE: ${{ github.workspace }}
        BUILD_ROOT: /builder
        KERNEL_SIGN: ${{ inputs.kernel_sign }}
        KERNEL_TOOLCHAIN: ${{ inputs.kernel_toolchain }}
        KERNEL_CONFIG_EXTRA: ${{ inputs.kernel_config_extra }}
        KERNEL_DELETE_SOURCE: ${{ inputs.delete_source }}
        NEED_EXT_BUILD: ${{ steps.prep.outputs.need_ext_build }}
        NEED_POST: ${{ steps.prep.outputs.need_post }}
      run: bash "${GITHUB_WORKSPACE}/scripts/kernel_post.sh"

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
# Build OpenWrt (stable release) system images for Amlogic / Rockchip / Allwinner
# boxes with the OPHUB packaging chain, optionally with a custom-built kernel.
#
# prepare -> kernel (matrix, optional) -> rootfs -> package (matrix of board chunks)
#         -> finalize
#
# Generated by tools/sync_ophub.py from the OPHUB workflows. Persistent
# customisation lives in config/ (packages, uci-defaults, kernel modules ...).
#==============================================================================
name: Build OpenWrt stable system image

on:
  workflow_dispatch:
    inputs:
      openwrt_release:
        description: "OpenWrt version (latest-stable / old-stable are resolved at run time)"
        required: false
        default: "latest-stable"
        type: choice
        options:
          @@OPTIONS_OPENWRT_RELEASE@@
      openwrt_custom_ref:
        description: "Only for openwrt_release=custom: any tag or branch of openwrt/openwrt (e.g. v23.05.6)"
        required: false
        default: ""
        type: string
      openwrt_board:
        description: "Boards: all | amlogic | rockchip | allwinner | first50 | range0_30 | s905x3,h68k,... (names from docs/boards.txt)"
        required: false
        default: "all"
        type: string
      kernel_mode:
        description: "Kernel: compile = build custom kernel now (REQUIRED for kernel_sign / modules / config) | release = kernels from a Release of this repo | ophub = official ophub/kernel (signature stays -ophub)"
        required: false
        default: "compile"
        type: choice
        options:
          - compile
          - release
          - ophub
      openwrt_kernel:
        description: "Select kernel version"
        required: false
        default: "@@DEFAULT_OPENWRT_KERNEL@@"
        type: choice
        options:
          @@OPTIONS_OPENWRT_KERNEL@@
      kernel_sign:
        description: "[compile only] Kernel signature / name, e.g. -myname (needs kernel_mode=compile)"
        required: false
        default: "-custom"
        type: string
      kernel_usage:
        description: "Kernel tag family (kernel_<usage>); luci-app-amlogic understands stable / flippy / beta"
        required: false
        default: "@@DEFAULT_KERNEL_USAGE@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_USAGE@@
      kernel_modules_extra:
        description: "[compile] Extra external kernel modules: name|git-url|ref|subdir|make-args|autoload|patches|kernel ; separated by ';' (docs/EXTERNAL-MODULES.md)"
        required: false
        default: ""
        type: string
      kernel_modules_remove:
        description: "[compile] Built-in kernel modules to remove: names or globs"
        required: false
        default: ""
        type: string
      kernel_config_extra:
        description: "[compile] Kernel config changes, e.g. CONFIG_FOO=m; -CONFIG_BAR"
        required: false
        default: ""
        type: string
      recipes:
        description: "Recipe bundles from config/recipes/*.conf, comma separated (e.g. oaf,rtl8189fs); kernel parts need kernel_mode=compile"
        required: false
        default: ""
        type: string
      kernel_publish:
        description: "[compile] Also publish the kernel to this repo's Release kernel_<usage> (for online kernel update)"
        required: false
        default: true
        type: boolean
      kernel_repo:
        description: "[release] owner/repo that hosts the kernel Release (empty = this repository)"
        required: false
        default: ""
        type: string
      auto_kernel:
        description: "[release/ophub] Auto use the latest kernel of the selected series"
        required: false
        default: true
        type: boolean
      extra_packages:
        description: "Packages to add/remove, e.g. luci-app-statistics collectd -ppp (prefix - removes; :m = build only)"
        required: false
        default: ""
        type: string
      extra_sources:
        description: "Third-party sources: 'feed <name> <url> [branch]' or 'pkg <name> <url> [branch]' ; separated by ';'"
        required: false
        default: ""
        type: string
      extra_config:
        description: "Raw OpenWrt .config lines separated by ';', e.g. CONFIG_LUCI_LANG_id=y"
        required: false
        default: ""
        type: string
      uci_defaults_inline:
        description: "Inline uci-defaults shell commands run once on first boot (use ; or \\n to separate)"
        required: false
        default: ""
        type: string
      openwrt_ip:
        description: "Set OpenWrt default IP address."
        required: false
        default: "192.168.1.1"
        type: string
      openwrt_size:
        description: "Set the rootfs size in MiB (empty = OPHUB default)"
        required: false
        default: ""
        type: string
      use_ccache:
        description: "Auto use ccache."
        required: false
        default: true
        type: boolean
      openwrt_storage:
        description: "Select image storage type."
        required: false
        default: "save"
        type: choice
        options:
          - save
          - temp
      builder_name:
        description: "Set OpenWrt builder signature (shown in the image)."
        required: false
        default: "yourname"
        type: string
      kernel_source:
        description: "[compile] Select the kernel source"
        required: false
        default: "@@DEFAULT_KERNEL_SOURCE@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_SOURCE@@
      kernel_toolchain:
        description: "[compile] Select the compilation toolchain"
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
    outputs:
      ref: ${{ steps.ref.outputs.ref }}
      repo_url: ${{ steps.ref.outputs.repo_url }}
      version: ${{ steps.ref.outputs.version }}
      series_branch: ${{ steps.ref.outputs.series_branch }}
      feeds_url: ${{ steps.ref.outputs.feeds_url }}
      slug: ${{ steps.ref.outputs.slug }}
      kernel_matrix: ${{ steps.names.outputs.kernel_matrix }}
      kernel_sign: ${{ steps.names.outputs.kernel_sign }}
      kernel_repo_slug: ${{ steps.names.outputs.kernel_repo_slug }}
      build_tag: ${{ steps.names.outputs.build_tag }}
      builder: ${{ steps.names.outputs.builder }}
      board_matrix: ${{ steps.boards.outputs.board_matrix }}
      board_count: ${{ steps.boards.outputs.board_count }}
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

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
        run: python3 scripts/resolve_openwrt_ref.py "${SELECTOR}" --custom "${CUSTOM_REF}"

      - name: Check recipes and kernel options against kernel_mode
        env:
          KERNEL_MODE: ${{ inputs.kernel_mode }}
          KERNEL_SIGN: ${{ inputs.kernel_sign }}
          MODULES_EXTRA: ${{ inputs.kernel_modules_extra }}
          MODULES_REMOVE: ${{ inputs.kernel_modules_remove }}
          CONFIG_EXTRA: ${{ inputs.kernel_config_extra }}
          RECIPES: ${{ inputs.recipes }}
        run: |
          python3 scripts/recipes.py check --names "${RECIPES}" --dir config/recipes
          # These options only take effect when the kernel is compiled in this run.
          [[ "${KERNEL_MODE}" == "compile" ]] && exit 0
          ignored=()
          sign="${KERNEL_SIGN// /}"
          [[ -n "${sign}" && "${sign}" != "-custom" && "${sign}" != "custom" ]] && ignored+=("kernel_sign")
          [[ -n "${MODULES_EXTRA//[[:space:]]/}" ]] && ignored+=("kernel_modules_extra")
          [[ -n "${MODULES_REMOVE//[[:space:]]/}" ]] && ignored+=("kernel_modules_remove")
          [[ -n "${CONFIG_EXTRA//[[:space:]]/}" ]] && ignored+=("kernel_config_extra")
          python3 scripts/recipes.py has-kernel --names "${RECIPES}" --dir config/recipes && ignored+=("recipes (kernel parts)")
          if [[ ${#ignored[@]} -gt 0 ]]; then
            echo "::error::kernel_mode=${KERNEL_MODE} uses a prebuilt kernel, so these inputs would be IGNORED: ${ignored[*]}. Set kernel_mode=compile to apply them, or clear them."
            exit 1
          fi

      - name: Validate inputs and compute names
        id: names
        env:
          KERNEL_MODE: ${{ inputs.kernel_mode }}
          KERNELS: ${{ inputs.openwrt_kernel }}
          KERNEL_SIGN: ${{ inputs.kernel_sign }}
          KERNEL_REPO: ${{ inputs.kernel_repo }}
          BUILDER_NAME: ${{ inputs.builder_name }}
          STORAGE: ${{ inputs.openwrt_storage }}
          SERIES_BRANCH: ${{ steps.ref.outputs.series_branch }}
        run: |
          sign="${KERNEL_SIGN// /-}"
          [[ -n "${sign}" ]] || sign="-custom"
          [[ "${sign:0:1}" == "-" ]] || sign="-${sign}"
          [[ "${sign}" =~ ^-[A-Za-z0-9._-]+$ ]] || { echo "::error::Invalid kernel_sign."; exit 1; }

          builder="${BUILDER_NAME// /-}"
          [[ "${builder}" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "::error::Invalid builder_name."; exit 1; }

          matrix='{"include":[{"kernel_version":"none"}]}'
          if [[ "${KERNEL_MODE}" == "compile" ]]; then
            items=""
            for k in ${KERNELS//_/ }; do
              [[ "${k}" =~ ^[0-9]+\.[0-9]+\.y$ ]] || { echo "::error::Invalid kernel item ${k}"; exit 1; }
              items+="{\"kernel_version\":\"${k}\"},"
            done
            matrix="{\"include\":[${items%,}]}"
          fi

          case "${KERNEL_MODE}" in
            ophub) kernel_repo="ophub/kernel" ;;
            *) kernel_repo="${KERNEL_REPO:-${GITHUB_REPOSITORY}}" ;;
          esac
          [[ "${kernel_repo}" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || { echo "::error::Invalid kernel_repo."; exit 1; }

          build_tag="OpenWrt_openwrt_${SERIES_BRANCH}_${STORAGE}_$(date +%Y.%m)"
          {
            echo "kernel_matrix=${matrix}"
            echo "kernel_sign=${sign}"
            echo "kernel_repo_slug=${kernel_repo}"
            echo "build_tag=${build_tag}"
            echo "builder=${builder}"
          } >> "${GITHUB_OUTPUT}"

      - name: Select boards
        id: boards
        env:
          SPEC: ${{ inputs.openwrt_board }}
          KERNELS: ${{ inputs.openwrt_kernel }}
          MODE: ${{ inputs.kernel_mode }}
          AUTO: ${{ inputs.auto_kernel }}
        run: |
          python3 scripts/select_boards.py \
            --db .ophub-openwrt/make-openwrt/openwrt-files/common-files/etc/model_database.conf \
            --spec "${SPEC}" --kernels "${KERNELS}" --mode "${MODE}" --auto "${AUTO}"

      - name: Create release(s) once (parallel jobs only add assets)
        env:
          GH_TOKEN: ${{ github.token }}
          GH_REPO: ${{ github.repository }}
          BUILD_TAG: ${{ steps.names.outputs.build_tag }}
          KERNEL_TAG: kernel_${{ inputs.kernel_usage }}
          KERNEL_MODE: ${{ inputs.kernel_mode }}
          KERNEL_PUBLISH: ${{ inputs.kernel_publish }}
        run: |
          gh release view "${BUILD_TAG}" >/dev/null 2>&1 ||
            gh release create "${BUILD_TAG}" --title "${BUILD_TAG}" --target "${GITHUB_SHA}" \
              --notes "Build in progress..." || true
          if [[ "${KERNEL_MODE}" == "compile" && "${KERNEL_PUBLISH}" == "true" ]]; then
            gh release view "${KERNEL_TAG}" >/dev/null 2>&1 ||
              gh release create "${KERNEL_TAG}" --title "${KERNEL_TAG}" --target "${GITHUB_SHA}" \
                --notes "Custom kernels built with OPHUB scripts." || true
          fi

  #----------------------------------------------------------------------------
  kernel:
    needs: prepare
    if: ${{ inputs.kernel_mode == 'compile' }}
    runs-on: @@RUNS_ON_KERNEL@@
    permissions:
      contents: write
    strategy:
      fail-fast: false
      matrix: ${{ fromJSON(needs.prepare.outputs.kernel_matrix) }}
    name: kernel-${{ matrix.kernel_version }}
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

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
          recipes: ${{ inputs.recipes }}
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

      - name: Upload kernel to Release
        uses: @@OPHUB_UPLOAD_ACTION@@
        if: ${{ inputs.kernel_publish && !cancelled() }}
        with:
          tag: kernel_${{ inputs.kernel_usage }}
          artifacts: ${{ steps.kernel.outputs.output_path }}/*.tar.gz
          allow_updates: true
          remove_artifacts: false
          replaces_artifacts: true
          make_latest: false
          gh_token: ${{ secrets.GITHUB_TOKEN }}

  #----------------------------------------------------------------------------
  rootfs:
    needs: prepare
    runs-on: @@RUNS_ON_OPENWRT@@
    timeout-minutes: 360
    permissions:
      contents: write
    env:
      OWRT_DIR: /builder/openwrt
      OWRT_REPO_URL: ${{ needs.prepare.outputs.repo_url }}
      OWRT_REF: ${{ needs.prepare.outputs.ref }}
      OWRT_VERSION: ${{ needs.prepare.outputs.version }}
      OWRT_SERIES_BRANCH: ${{ needs.prepare.outputs.series_branch }}
      OWRT_FEEDS_URL: ${{ needs.prepare.outputs.feeds_url }}
      OWRT_IP: ${{ inputs.openwrt_ip }}
      USE_CCACHE: ${{ inputs.use_ccache }}
      EXTRA_PACKAGES: ${{ inputs.extra_packages }}
      EXTRA_SOURCES: ${{ inputs.extra_sources }}
      EXTRA_CONFIG: ${{ inputs.extra_config }}
      UCI_INLINE: ${{ inputs.uci_defaults_inline }}
      RECIPES: ${{ inputs.recipes }}
      REPO_SLUG: ${{ github.repository }}
      KERNEL_MODE: ${{ inputs.kernel_mode }}
      KERNEL_REPO_SLUG: ${{ needs.prepare.outputs.kernel_repo_slug }}
      OUT_DIR: /builder/output
      CCACHE_DIR: /builder/openwrt/.ccache
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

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

      - name: Download package sources
        run: bash scripts/openwrt-build.sh download

      - name: Cache ccache
        if: ${{ inputs.use_ccache }}
        uses: @@ACTION_CACHE@@
        with:
          path: /builder/openwrt/.ccache
          key: openwrt-${{ needs.prepare.outputs.ref }}-${{ steps.clone.outputs.commit }}
          restore-keys: |
            openwrt-${{ needs.prepare.outputs.ref }}-

      - name: Compile the OpenWrt rootfs
        id: compile
        run: |
          cd "${OWRT_DIR}"
          echo -e "Compiling with $(nproc) threads"
          make -j$(($(nproc) + 1)) V=s || make -j1 || make -j1 V=s

          echo -e "ccache statistics:"
          ccache -s 2>/dev/null || true
          du -sh "$(pwd)/.ccache" 2>/dev/null || echo "No ccache directory found."

      - name: Collect rootfs, config and package manifest
        run: bash scripts/openwrt-build.sh collect

      - name: Upload rootfs as workflow artifact
        uses: @@ACTION_UPLOAD_ARTIFACT@@
        with:
          name: rootfs
          path: /builder/output/*rootfs.tar.gz
          retention-days: 2
          if-no-files-found: error

      - name: Upload OpenWrt rootfs to Release
        uses: @@OPHUB_UPLOAD_ACTION@@
        if: ${{ !cancelled() }}
        with:
          tag: ${{ needs.prepare.outputs.build_tag }}
          artifacts: /builder/output/*
          allow_updates: true
          remove_artifacts: false
          replaces_artifacts: true
          make_latest: false
          gh_token: ${{ secrets.GITHUB_TOKEN }}

  #----------------------------------------------------------------------------
  package:
    needs: [prepare, kernel, rootfs]
    if: ${{ !cancelled() && needs.prepare.result == 'success' && needs.rootfs.result == 'success' && (needs.kernel.result == 'success' || needs.kernel.result == 'skipped') }}
    runs-on: @@RUNS_ON_OPENWRT@@
    permissions:
      contents: write
    strategy:
      fail-fast: false
      matrix: ${{ fromJSON(needs.prepare.outputs.board_matrix) }}
    name: package-${{ matrix.chunk }} (${{ matrix.count }} boards)
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

      - name: Prepare runner
        uses: ./.github/actions/prepare-runner
        with:
          kind: openwrt

      - name: Download rootfs
        uses: @@ACTION_DOWNLOAD_ARTIFACT@@
        with:
          name: rootfs
          path: ${{ github.workspace }}/artifacts/rootfs

      - name: Download custom kernels
        if: ${{ inputs.kernel_mode == 'compile' }}
        uses: @@ACTION_DOWNLOAD_ARTIFACT@@
        with:
          pattern: kernel-*
          merge-multiple: true
          path: ${{ github.workspace }}/artifacts/kernel

      - name: Stage kernels and image overlay
        id: stage
        env:
          KERNEL_MODE: ${{ inputs.kernel_mode }}
          KERNEL_USAGE: ${{ inputs.kernel_usage }}
          OPENWRT_KERNEL: ${{ inputs.openwrt_kernel }}
          AUTO_KERNEL: ${{ inputs.auto_kernel }}
        run: |
          set -euo pipefail
          ACTION_DIR="/home/runner/work/_actions/@@OPHUB_OPENWRT_ACTION_PATH@@"
          [[ -d "${ACTION_DIR}" ]] || { echo "::error::OPHUB action directory not found: ${ACTION_DIR}"; exit 1; }

          # Keep the large working directory of the OPHUB action on the big /builder volume.
          sudo mkdir -p /builder/openwrt && sudo chown -R runner:runner /builder
          rm -rf "${ACTION_DIR}/openwrt"
          ln -sfn /builder/openwrt "${ACTION_DIR}/openwrt"

          kernel_list="${OPENWRT_KERNEL}"
          auto="${AUTO_KERNEL}"
          overlay="${RUNNER_TEMP}/image-files"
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

            # Autoload external modules at boot (/etc/modules.d), from the kernel job manifests.
            mkdir -p "${overlay}/etc/modules.d"
            cat artifacts/kernel/*.ext-modules.txt 2>/dev/null | while IFS='|' read -r kname name autoload mods; do
              [[ "${autoload}" == "yes" && -n "${mods}" ]] || continue
              echo "${mods}" | tr ',' '\n' >> "${overlay}/etc/modules.d/80-ext-${name}"
            done || true
            for f in "${overlay}"/etc/modules.d/80-ext-*; do
              [[ -f "${f}" ]] && sort -u -o "${f}" "${f}"
            done
            ls -l "${overlay}/etc/modules.d" || true
          fi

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
          allow_updates: true
          remove_artifacts: false
          replaces_artifacts: true
          make_latest: false
          gh_token: ${{ secrets.GITHUB_TOKEN }}

  #----------------------------------------------------------------------------
  finalize:
    needs: [prepare, package]
    if: ${{ !cancelled() && needs.package.result != 'skipped' }}
    runs-on: @@RUNS_ON_OPENWRT@@
    permissions:
      contents: write
    steps:
      - name: Write release notes
        env:
          GH_TOKEN: ${{ github.token }}
          GH_REPO: ${{ github.repository }}
          BUILD_TAG: ${{ needs.prepare.outputs.build_tag }}
          OWRT_REF: ${{ needs.prepare.outputs.ref }}
          OWRT_VERSION: ${{ needs.prepare.outputs.version }}
          KERNEL_MODE: ${{ inputs.kernel_mode }}
          KERNEL_SIGN: ${{ needs.prepare.outputs.kernel_sign }}
          KERNELS: ${{ inputs.openwrt_kernel }}
          BOARD_COUNT: ${{ needs.prepare.outputs.board_count }}
          IP: ${{ inputs.openwrt_ip }}
          RESULT: ${{ needs.package.result }}
        run: |
          sig=""
          [[ "${KERNEL_MODE}" == "compile" ]] && sig="; signature: \`${KERNEL_SIGN}\`"
          cat > notes.md <<EOF
          ### OpenWrt image information
          - OpenWrt: \`${OWRT_REF}\` (${OWRT_VERSION}), official stable sources built with the OPHUB packaging chain
          - Kernel mode: \`${KERNEL_MODE}\`; series: \`${KERNELS}\`${sig}
          - Boards in this build: ${BOARD_COUNT} (package result: ${RESULT})
          - Default IP: \`${IP}\`, user: \`root\`, password: \`password\`
          ### Install to eMMC
          - Login to OpenWrt -> \`System\` -> \`Amlogic Service\` -> \`Install OpenWrt\`
          ### Files
          - \`*.img.gz\`: system images per board; \`*rootfs.tar.gz\`, \`config\`, \`packages.manifest\`: build inputs/outputs
          EOF
          gh release edit "${BUILD_TAG}" --notes-file notes.md --latest || true
''',
    '.github/workflows/compile-kernel.yml': r'''#==============================================================================
# Compile kernel (custom) - uses the official OPHUB kernel build chain.
# Generated by tools/sync_ophub.py from the OPHUB workflows. Do not hand-edit
# the option lists: edit config/kernel/* for persistent customisation instead.
#==============================================================================
name: Compile kernel (custom)

on:
  workflow_dispatch:
    inputs:
      kernel_source:
        description: "Select the kernel source"
        required: false
        default: "@@DEFAULT_KERNEL_SOURCE@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_SOURCE@@
      kernel_version:
        description: "Select kernel version"
        required: false
        default: "@@DEFAULT_KERNEL_VERSION@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_VERSION@@
      kernel_sign:
        description: "Kernel signature / name (suffix of uname -r), e.g. -myname"
        required: false
        default: "-custom"
        type: string
      kernel_usage:
        description: "Release tag to publish to (kernel_<usage>); luci-app-amlogic looks at stable / flippy / beta"
        required: false
        default: "@@DEFAULT_KERNEL_USAGE@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_USAGE@@
      kernel_modules_extra:
        description: "Extra external modules: name|git-url|ref|subdir|make-args|autoload|patches|kernel ; separated by ';' (also config/kernel/modules.txt; see docs/EXTERNAL-MODULES.md)"
        required: false
        default: ""
        type: string
      kernel_modules_remove:
        description: "Built-in modules to remove: names or globs separated by space/comma (also config/kernel/modules-remove.txt)"
        required: false
        default: ""
        type: string
      kernel_config_extra:
        description: "Kernel config changes, e.g. CONFIG_FOO=m; -CONFIG_BAR (also config/kernel/config.fragment)"
        required: false
        default: ""
        type: string
      recipes:
        description: "Recipe bundles from config/recipes/*.conf, comma separated (kernel parts are used: modules, patches, config)"
        required: false
        default: ""
        type: string
      config_flavor:
        description: "OPHUB kernel config flavor (stable / rk3588 / rk35xx / h6 ...)"
        required: false
        default: "@@DEFAULT_CONFIG_FLAVOR@@"
        type: string
      use_patches:
        description: "Apply patches from config/kernel/patches (if any)"
        required: false
        default: true
        type: boolean
      kernel_auto:
        description: "Auto use the latest kernel"
        required: false
        default: true
        type: boolean
      delete_source:
        description: "Delete source after compilation"
        required: false
        default: true
        type: boolean
      kernel_package:
        description: "Select compile package list"
        required: false
        default: "@@DEFAULT_KERNEL_PACKAGE@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_PACKAGE@@
      kernel_toolchain:
        description: "Select the compilation toolchain"
        required: false
        default: "@@DEFAULT_KERNEL_TOOLCHAIN@@"
        type: choice
        options:
          @@OPTIONS_KERNEL_TOOLCHAIN@@
      ccache_clear:
        description: "Set whether to clear the cache"
        required: false
        default: false
        type: boolean
      docker_image:
        description: "Select Armbian docker image"
        required: false
        default: "@@DEFAULT_DOCKER_IMAGE@@"
        type: choice
        options:
          @@OPTIONS_DOCKER_IMAGE@@
      upload_release:
        description: "Publish the kernel to this repository's Releases (tag kernel_<usage>)"
        required: false
        default: true
        type: boolean

env:
  TZ: Etc/UTC

jobs:
  setup:
    runs-on: @@RUNS_ON_OPENWRT@@
    if: ${{ github.event.repository.owner.id == github.event.sender.id }}
    outputs:
      matrix: ${{ steps.set-matrix.outputs.matrix }}
      sign: ${{ steps.set-matrix.outputs.sign }}
    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

      - name: Validate recipes
        env:
          RECIPES: ${{ inputs.recipes }}
        run: python3 scripts/recipes.py check --names "${RECIPES}" --dir config/recipes

      - name: Validate inputs and set build matrix
        id: set-matrix
        env:
          KERNEL_VERSION: ${{ inputs.kernel_version }}
          KERNEL_SIGN: ${{ inputs.kernel_sign }}
        run: |
          sign="${KERNEL_SIGN// /-}"
          [[ -n "${sign}" ]] || sign="-custom"
          [[ "${sign:0:1}" == "-" ]] || sign="-${sign}"
          if [[ ! "${sign}" =~ ^-[A-Za-z0-9._-]+$ ]]; then
            echo "::error::kernel_sign may only contain letters, digits, '.', '_' and '-'."
            exit 1
          fi
          if [[ "${KERNEL_VERSION}" == "all" ]]; then
            MATRIX='@@KERNEL_MATRIX_ALL@@'
          else
            MATRIX="{\"include\":[{\"kernel_version\":\"${KERNEL_VERSION}\"}]}"
          fi
          echo "matrix=${MATRIX}" >> "${GITHUB_OUTPUT}"
          echo "sign=${sign}" >> "${GITHUB_OUTPUT}"

  build:
    needs: setup
    runs-on: @@RUNS_ON_KERNEL@@
    permissions:
      contents: write

    strategy:
      fail-fast: false
      matrix: ${{ fromJSON(needs.setup.outputs.matrix) }}

    name: compile-kernel-${{ matrix.kernel_version }}

    steps:
      - name: Checkout
        uses: @@ACTION_CHECKOUT@@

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
          recipes: ${{ inputs.recipes }}
          use_patches: ${{ inputs.use_patches }}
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
        if: ${{ inputs.upload_release && !cancelled() }}
        with:
          tag: kernel_${{ inputs.kernel_usage }}
          artifacts: ${{ steps.kernel.outputs.output_path }}/*.tar.gz
          allow_updates: true
          remove_artifacts: false
          replaces_artifacts: true
          make_latest: false
          gh_token: ${{ secrets.GITHUB_TOKEN }}
''',
    '.gitignore': r'''__pycache__/
*.pyc
.kernel-config/
.ophub-openwrt/
output/
artifacts/
*.zip
''',
    'README.md': r'''# OpenWrt Stable × OPHUB Builder

Bangun **image OpenWrt versi stable resmi** (mis. `v25.12.6`, old-stable `v24.10.8`, dst.) untuk STB/board
Amlogic · Rockchip · Allwinner memakai rantai build **OPHUB**, **tanpa memodifikasi fork OPHUB**.
Repo ini hanya berisi workflow + skrip + file konfigurasi; semua kode OPHUB dipanggil langsung:

| Komponen OPHUB | Dipakai sebagai |
|---|---|
| `ophub/amlogic-s9xxx-openwrt@main` | packaging rootfs → image per board (`remake`) |
| `ophub/amlogic-s9xxx-armbian@main` | compile kernel (container Docker Armbian) |
| `ophub/upload-to-releases@main` | upload ke GitHub Releases |
| `ophub/luci-app-amlogic` | menu install / update OpenWrt & kernel di STB |

> Repo ini **dihasilkan & disinkronkan** oleh `tools/sync_ophub.py` (lihat bagian *Sinkronisasi*).
> Kustomisasi Anda taruh di folder `config/` — file di sana tidak pernah ditimpa oleh sinkronisasi.

---

## 1. Mulai cepat

1. Buat repo GitHub (publik disarankan — runner ARM & release gratis, dan update online di STB butuh repo publik),
   upload isi folder ini.
2. *Settings → Actions → General → Workflow permissions* → **Read and write permissions**.
3. Tab **Actions** → pilih workflow → **Run workflow** → isi opsi → jalankan.

Hasil: image `*.img.gz` per board di **Releases** (`OpenWrt_openwrt_openwrt-25.12_save_YYYY.MM`),
beserta `rootfs.tar.gz`, `config`, dan `packages.manifest` (daftar paket yang benar-benar masuk).
Kernel kustom (jika `kernel_publish`) di Release `kernel_stable` / `kernel_flippy` / `kernel_beta`.

---

## 2. Dua workflow

### A. `Build OpenWrt stable system image` (`build-openwrt-image.yml`)
`prepare → kernel (opsional) → rootfs → package (per kelompok board) → finalize`

| Input | Fungsi |
|---|---|
| `openwrt_release` | `latest-stable`, `old-stable` (otomatis dicari dari tag resmi), tag tertentu (`v25.12.6`), branch (`openwrt-25.12`), atau `custom` |
| `openwrt_custom_ref` | tag/branch bebas bila `custom` (mis. `v23.05.6`) |
| `openwrt_board` | `all` · `amlogic`/`rockchip`/`allwinner` · `first50` · `range0_30` · atau daftar nama `s905x3,h68k` (lihat `docs/boards.txt`) |
| `kernel_mode` | `compile` = compile kernel kustom sekarang · `release` = pakai kernel dari Release repo ini · `ophub` = kernel resmi `ophub/kernel` |
| `openwrt_kernel` | seri kernel, mis. `6.12.y_6.18.y` |
| `kernel_sign` | **signature/nama kernel**, mis. `-nama` → `uname -r` = `6.12.58-nama` |
| `kernel_usage` | keluarga tag kernel: `stable` / `flippy` / `beta` |
| `kernel_modules_extra` | modul kernel **eksternal**: `nama\|git-url\|ref\|subdir\|make-args\|autoload\|patches\|kernel` dipisah `;` (patch + syarat versi: lihat `docs/EXTERNAL-MODULES.md`) |
| `recipes` | paket fitur dari `config/recipes/*.conf` (modul + patch + paket + sumber), mis. `oaf,rtl8189fs` |
| `kernel_modules_remove` | modul bawaan kernel yang **dihapus** (nama atau glob) |
| `kernel_config_extra` | ubah `.config` kernel: `CONFIG_FOO=m; -CONFIG_BAR` |
| `kernel_publish` | publikasikan kernel ke Release `kernel_<usage>` (untuk update kernel online) |
| `extra_packages` | tambah/hapus paket: `luci-app-statistics collectd -ppp` |
| `extra_sources` | feed/repo pihak ketiga: `feed nama url [branch]` · `pkg nama url [branch]` |
| `extra_config` | baris `.config` OpenWrt mentah, mis. `CONFIG_LUCI_LANG_zh_Hans=y` |
| `uci_defaults_inline` | perintah shell yang dijalankan sekali saat boot pertama |
| `openwrt_ip`, `openwrt_size`, `use_ccache`, `openwrt_storage`, `builder_name` | seperti workflow OPHUB asli |

### B. `Compile kernel (custom)` (`compile-kernel.yml`)
Hanya compile kernel. Semua pilihan versi/toolchain/docker image **diambil dari workflow OPHUB**
(`kernel_source`, `kernel_version`, `kernel_package`, `kernel_toolchain`, `docker_image`, `ccache_clear`…),
ditambah: `kernel_sign`, `kernel_usage`, `kernel_modules_extra`, `kernel_modules_remove`, `kernel_config_extra`,
`config_flavor`, `use_patches`, `upload_release`. Hasil: artifact workflow + Release `kernel_<usage>`.

---

## 3. Kustomisasi permanen (`config/`)

```
config/
├─ openwrt/
│  ├─ seed.config        config minimal (target armsr/armv8 + rootfs tar.gz)
│  ├─ packages.txt       daftar paket default  (sintaks: pkg · pkg:m · -pkg)
│  ├─ sources.txt        feed / repo paket pihak ketiga
│  ├─ diy-part1.sh       hook sebelum feeds update
│  ├─ diy-part2.sh       hook setelah feeds install, sebelum defconfig
│  └─ files/             overlay ke rootfs OpenWrt (etc/uci-defaults/* dsb.)
├─ image-files/          overlay ke image saat packaging (etc/modules.d, modprobe.d, firmware…)
└─ kernel/
   ├─ modules.txt        modul kernel eksternal (tambah)
   ├─ modules-remove.txt modul bawaan kernel yang dihapus
   ├─ config.fragment    perubahan .config kernel
   ├─ patches/           patch untuk SOURCE KERNEL (*.patch)
   └─ external/          source modul eksternal milik sendiri
config/recipes/          bundel fitur (modul + patch + paket + sumber), aktif via input `recipes`
```

**Paket.** Edit `config/openwrt/packages.txt` atau isi input `extra_packages`. `-paket` menghapus paket
(termasuk paket bawaan OpenWrt), `paket:m` hanya meng-compile. Paket yang tidak ada di versi terpilih dibuang
`make defconfig` dan **dilaporkan sebagai warning** di log; `luci-app-amlogic` wajib ada (build gagal bila hilang).

**uci-defaults.** Taruh skrip di `config/openwrt/files/etc/uci-defaults/` (file `*.sample` tidak ikut),
atau pakai input `uci_defaults_inline`. Dijalankan sekali pada boot pertama.

**Modul kernel eksternal, patch, dan recipe** (untuk pengguna lanjut): baca `docs/EXTERNAL-MODULES.md`.
Ringkasnya: tiap modul punya kolom `patches` (patch untuk source modul, URL raw atau berkas di repo, dengan syarat
versi kernel seperti `>=6.12.101:`) dan kolom `kernel` (modul hanya dibangun untuk kernel yang cocok). Patch diuji
terhadap source modul *sebelum* compile kernel dimulai. Paket userspace TIDAK ditambahkan otomatis: Anda yang
memutuskannya lewat `extra_packages` / `extra_sources` atau sebuah recipe.

**Modul kernel eksternal.** Dibangun *setelah* kernel OPHUB selesai, dengan toolchain & source tree yang sama,
lalu dimasukkan ke `modules-<versi>.tar.gz` (`extra/<nama>/`), `depmod` dijalankan ulang, `sha256sums` dan paket
`.deb` diperbarui. Nama `.ko` otomatis ditulis ke `/etc/modules.d/80-ext-<nama>` di image (kecuali `autoload=no`).
Karena `remake` mengganti seluruh `/lib/modules` OpenWrt dengan modul kernel OPHUB, **inilah satu-satunya jalur**
agar modul tambahan benar-benar ikut. Driver yang bentrok dengan bawaan (mis. NIC r8125 vs r8169) → hapus modul
bawaan lewat `modules-remove.txt` dan/atau blacklist di `config/image-files/etc/modprobe.d/`.

---

## 4. Soal file config (make menuconfig)

Config snapshot OPHUB (`openwrt_main`) adalah `.config` penuh untuk snapshot; simbol & nama paketnya berubah antar
versi. Karena itu repo ini **tidak menyalinnya**. Perubahan minimum yang dibutuhkan ekosistem OPHUB hanyalah:

1. Target **armsr / armv8 / generic**, output `*-generic-rootfs.tar.gz` (EXT4/SquashFS/initramfs dimatikan:
   kernel & modul memang diganti kernel OPHUB saat packaging).
2. Paket yang dibutuhkan skrip OPHUB: `luci-app-amlogic` (+ `bash, blkid, block-mount, curl, dosfstools,
   e2fsprogs, fdisk, jq, losetup, lsblk, parted, perl(+perlbase-*), pv, uuidgen, btrfs-progs, f2fs-tools, xfs-*`).
3. Penyesuaian sumber (sama seperti `diy-part2.sh` OPHUB): IP default, hash password `password`,
   baris `DISTRIB_SOURCEREPO/CODE/BRANCH` di `/etc/openwrt_release`, dan `luci-app-amlogic` di `package/`.

`scripts/openwrt_config.py` menyusun `.config` minimal dari `seed.config` + `packages.txt` + input, lalu
`make defconfig` melengkapi dependensinya untuk versi yang dipilih. Untuk build bertag rilis (`vX.Y.Z`) versi
dan URL feed resmi ikut ditanam (`CONFIG_VERSION_NUMBER`/`VERSION_REPO`) sehingga `apk`/`opkg` mengarah ke
repo paket rilis tersebut.

---

## 5. Sinkronisasi dengan commit terbaru OPHUB

```bash
# dari root repo ini (otomatis mencari / mengunduh snapshot OPHUB terbaru dari GitHub)
python3 tools/sync_ophub.py --out .

# atau dari snapshot lokal (folder atau .zip)
python3 tools/sync_ophub.py --out . --openwrt ../amlogic-s9xxx-openwrt-main.zip \
                                    --armbian ../amlogic-s9xxx-armbian-main.zip

python3 tools/sync_ophub.py --out . --check      # exit 1 bila repo ketinggalan dari OPHUB
python3 tools/sync_ophub.py --out . --dry-run    # lihat apa yang akan berubah
python3 tools/sync_ophub.py --out . --refresh-openwrt-versions   # perbarui dropdown versi OpenWrt
```

Skrip hanya memakai **Python 3 standard library**, bersifat **idempoten** (tanpa perubahan upstream = tidak ada
file yang ditulis), dan:

- menyalin opsi/versi/toolchain/docker image, label runner, versi action, serta skrip *init* & *virtual disk*
  langsung dari workflow OPHUB;
- membaca konstanta (container, repo config kernel, hash password, URL `luci-app-amlogic`, tag default `stable`,
  daftar board) dan menulis `scripts/ophub-upstream.env` + `docs/boards.txt`;
- **memvalidasi** bahwa input action OPHUB yang dipakai repo ini masih ada; bila OPHUB berubah tak terduga,
  skrip berhenti dengan pesan jelas (bukan menghasilkan workflow rusak);
- mencatat sidik jari upstream di `.ophub-sync.json` dan menampilkan *apa* yang berubah sejak sinkron terakhir.

File **generated** (`.github/**`, `scripts/**`, `docs/**`, `tools/**`) selalu diperbarui; file **milik pengguna**
(`config/**`, `README.md`, `.gitignore`) hanya dibuat jika belum ada (`--force-user-files` untuk menimpa).

---

## 6. Batasan penting

- **Kernel kustom hanya untuk board bertag `stable`** (± 156 dari 188 board). Board dengan kernel vendor
  (`rk3588`, `rk35xx`, `s905x4`, …) otomatis dilewati pada mode `compile`/`release`; gunakan `kernel_mode=ophub`
  untuk board tersebut. Board yang hanya mendukung kernel 6.18 dilewati bila Anda hanya memilih 6.12, dst.
  Ringkasan yang dilewati muncul di *Job summary*.
- Compile kernel butuh runner **`ubuntu-26.04-arm`**. Sejak Januari 2026 runner arm64 standar juga tersedia di repo
  privat, tetapi hanya **2 vCPU** (repo publik: 4 vCPU, gratis tanpa batas) dan memakai kuota menit paket Anda.
- Waktu build OpenWrt dari source (termasuk toolchain) ± 1,5–3 jam di repo publik (4 vCPU); di repo **privat**
  (2 vCPU) bisa 4–5 jam atau lebih. Limit GitHub per job 6 jam: compile kernel di runner 2 vCPU berisiko mendekati
  batas itu, jadi untuk `kernel_mode=compile` repo publik jauh lebih aman (jangan simpan rahasia di `config/`).
- `kernel_sign`, `kernel_modules_*`, `kernel_config_extra` **hanya berlaku** bila `kernel_mode=compile`. Pada mode
  `ophub`/`release` kernel sudah jadi (mis. `6.12.x-ophub`), sehingga workflow berhenti dengan error bila opsi itu terisi.
- OpenWrt 24.10 sudah **EOL** (versi stabil resmi terbaru ada di dropdown `latest-stable`).
- Modul kernel eksternal ikut sumber pihak ketiga: **periksa kode & lisensinya**; kompatibilitas dengan seri kernel
  tertentu (mis. 6.18) tidak dijamin.
- Workflow ini diverifikasi secara statis dan skrip bantunya diuji dengan data tiruan; **belum dijalankan di
  GitHub Actions sungguhan**. Jalankan dulu dengan 1–2 board (`openwrt_board=s905x3`) untuk uji awal.

## 7. Struktur repo

```
.github/workflows/   build-openwrt-image.yml · compile-kernel.yml
.github/actions/     prepare-runner · kernel-build
scripts/             resolve_openwrt_ref.py · select_boards.py · openwrt_config.py · openwrt-build.sh · recipes.py
                     kernel_prepare.sh · kernel_post.sh · kernel_modules_build.sh · kernel_config.py
                     kernel_ext.py · kernel_repack.py · ophub-upstream.env (generated)
config/              kustomisasi Anda
docs/boards.txt      daftar board (generated)
tools/sync_ophub.py  generator / sinkronisasi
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
''',
    'config/kernel/modules.txt': r'''# =============================================================================
# modules.txt - modul kernel EKSTERNAL (out-of-tree) yang ikut di-compile
# =============================================================================
# Dibangun setelah kernel OPHUB selesai dikompilasi, memakai toolchain & source tree
# yang sama, lalu dimasukkan ke modules-<versi>.tar.gz (folder extra/<nama>/).
# Hasilnya otomatis ikut ke image OpenWrt dan release kernel.
#
# Format (satu modul per baris; di input `kernel_modules_extra` dipisah dengan ';'):
#   nama | sumber | ref | subdir | make_args | autoload | patches | kernel
#
#   nama       nama proyek (huruf/angka . _ -)
#   sumber     URL git (https/git/ssh)  ATAU  local:config/kernel/external/<folder>
#   ref        opsional: branch / tag / commit SHA
#   subdir     opsional: sub-folder tempat Makefile berada (mis. src)
#   make_args  opsional: argumen make, pisah spasi (mis. KCFLAGS=-Wno-error). Token khusus
#              `@native` = jalankan Makefile proyek sendiri (bukan kbuild M=)
#   autoload   yes (default) / no -> tulis nama .ko ke /etc/modules.d image
#   patches    opsional: patch untuk SOURCE MODUL, dipisah spasi, bentuk [SYARAT:]https://... atau
#              [SYARAT:]local:path.patch ; SYARAT versi kernel mis. >=6.12.101  <6.13  >=6.1&<6.12
#   kernel     opsional: syarat versi kernel agar modul dibangun (selain itu dilewati)
#
# Singkatan:  nama=URL[@ref]
# Panduan lengkap (patch, syarat versi, recipe, checklist): docs/EXTERNAL-MODULES.md
#
# Contoh (GANTI dengan repo yang Anda percaya & sudah dicek kompatibel dengan kernel):
#   mydriver | https://github.com/USER/mydriver.git | main | src | | yes
#   mylocal  | local:config/kernel/external/mylocal
#   newapi   | https://github.com/USER/drv.git | v1.2 | | | yes | >=6.12.101:https://raw.githubusercontent.com/USER/drv/main/fix.patch
#
# CATATAN: driver yang bentrok dengan driver bawaan kernel (mis. NIC r8125 vs r8169)
# perlu blacklist di config/image-files/etc/modprobe.d/ dan/atau hapus modul bawaan
# lewat config/kernel/modules-remove.txt.
# =============================================================================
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
    'config/kernel/patches/common-kernel-patches/.gitkeep': '',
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

exit 0
''',
    'config/openwrt/packages.txt': r'''# =============================================================================
# packages.txt - daftar paket default image (dipakai semua build)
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

# --- [B] Tools & LuCI dasar ---------------------------------------------------
ca-bundle ca-certificates wget-ssl ip-full ethtool iperf3 iftop nano
luci-app-firewall luci-app-package-manager luci-app-opkg luci-theme-bootstrap
luci-app-ttyd ttyd
luci-app-upnp miniupnpd-nftables
luci-app-ddns ddns-scripts
luci-app-samba4 samba4-server
wireguard-tools luci-proto-wireguard

# --- [C] Kernel module (hanya untuk metadata dependensi & /etc/modules.d) -----
# Modul .ko sebenarnya berasal dari kernel OPHUB, bukan dari OpenWrt. Paket kmod di
# sini membuat apk/opkg menganggap dependensi sudah terpenuhi dan menyediakan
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
''',
    'config/openwrt/seed.config': r'''# =============================================================================
# seed.config - konfigurasi MINIMAL untuk OpenWrt stable (armsr/armv8)
# -----------------------------------------------------------------------------
# Hanya berisi hal yang wajib agar cocok dengan ekosistem OPHUB:
#   * target  : armsr / armv8 / generic  (rootfs aarch64 generik untuk STB)
#   * output  : *-generic-rootfs.tar.gz  (dibungkus jadi image oleh OPHUB `remake`)
#   * kernel & modul TIDAK dipakai dari OpenWrt: `remake` mengganti /lib/modules
#     dengan kernel OPHUB, jadi image ext4/squashfs/initramfs dimatikan (hemat waktu).
# Sisanya (dependensi paket, opsi turunan) diselesaikan `make defconfig`, sehingga
# file ini aman dipakai lintas versi (25.12, 24.10, 23.05, dst).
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
''',
    'config/recipes/README.md': r'''# recipes

Satu recipe = satu berkas `nama.conf` yang menggabungkan SEMUA yang dibutuhkan sebuah fitur
(modul kernel, patch, sumber/paket OpenWrt, config, catatan). Aktifkan lewat input workflow
`recipes` (nama dipisah koma, mis. `oaf,rtl8189fs`). Recipe tidak menyembunyikan apa pun:
setiap bagian memakai sintaks yang SAMA dengan berkas/input biasa, lalu digabung ke jalurnya.

| Bagian | Sintaks sama dengan | Dipakai oleh |
|---|---|---|
| `[info]` | teks bebas (baris pertama = judul) | log / job summary |
| `[modules]` | `config/kernel/modules.txt` | compile kernel |
| `[module-remove]` | `config/kernel/modules-remove.txt` | compile kernel |
| `[kernel-config]` | `config/kernel/config.fragment` | compile kernel |
| `[sources]` | `config/openwrt/sources.txt` | build rootfs OpenWrt |
| `[packages]` | `config/openwrt/packages.txt` | build rootfs OpenWrt |
| `[openwrt-config]` | baris `.config` OpenWrt mentah | build rootfs OpenWrt |
| `[notes]` | teks bebas | log: asumsi & hal yang harus Anda periksa |

Urutan penggabungan: file `config/...` biasa → recipe (urut sesuai input) → input workflow.
Definisi modul bernama sama yang datang belakangan menimpa yang lebih awal.

Recipe dengan bagian kernel (`modules`, `module-remove`, `kernel-config`) hanya berlaku bila
`kernel_mode=compile`; pada mode lain workflow berhenti dengan pesan error (agar tidak sia-sia).

Contoh yang disertakan (SEMUA berstatus contoh/eksperimen, periksa sebelum dipakai):
`rtl8189fs.conf`, `oaf.conf`. Salin salah satunya sebagai titik awal recipe Anda sendiri.
''',
    'config/recipes/oaf.conf': r'''[info]
OpenAppFilter (OAF) - modul kernel + daemon + LuCI - CONTOH, BELUM DIUJI

[sources]
# Seperti README OAF: repo di-clone ke package/OpenAppFilter. Berisi tiga paket sumber:
#   oaf (modul kernel / kmod-oaf), open-app-filter (daemon), luci-app-oaf (antarmuka).
pkg OpenAppFilter https://github.com/destan19/OpenAppFilter.git master

[packages]
# luci-app-oaf menarik open-app-filter dan kmod-oaf sebagai dependensi (sesuai README OAF).
luci-app-oaf

[modules]
# name | source | ref | subdir | make_args | autoload | patches | kernel
# ASUMSI (periksa): source modul kernel ada di oaf/src dan memakai kbuild (obj-m).
oaf | https://github.com/destan19/OpenAppFilter.git | master | oaf/src | | yes

[notes]
Kenapa modul dibangun dua kali: paket kmod-oaf di rootfs dikompilasi untuk kernel bawaan OpenWrt dan folder
/lib/modules-nya DIBUANG oleh remake (diganti modul kernel OPHUB). Karena itu oaf.ko harus dibangun lagi
terhadap kernel OPHUB lewat bagian [modules]; paket kmod-oaf hanya memenuhi dependensi apk/opkg.
Syarat kernel: netfilter + conntrack aktif. Jika modul gagal dimuat, lihat dmesg (unknown symbol) dan
tambahkan opsi di [kernel-config]. Versi kernel baru bisa butuh patch API: pakai kolom patches dengan syarat versi.
Lisensi OAF: GPL-2.0; gratis untuk pribadi, perusahaan perlu izin penulis (lihat README repo OAF).
''',
    'config/recipes/rtl8189fs.conf': r'''[info]
RTL8189FS SDIO Wi-Fi (HG680P / B860H, Amlogic S905X) - CONTOH, BELUM DIUJI
Sumber driver + patch cfg80211 mengikuti alur repo Ag2sap/HG680P-WiFi-Fix-Armbian-ARM64-RTL8189FS-Driver-Kernel-6.12-

[modules]
# name | source | ref | subdir | make_args | autoload | patches | kernel
# ref = commit yang dipakai install.sh repo Ag2sap saat patch dibuat (boleh disingkat; periksa kembali).
# patches = patch untuk SOURCE DRIVER (bukan kernel). Syarat >=6.12.101 mengikuti catatan Armbian
# (API set_monitor_channel berubah; mainline 6.13, di-backport ke 6.12.y). Tidak dipakai di kernel lebih lama.
rtl8189fs | https://github.com/gustiarto/rtl8189fs-armbian.git | 786a5816 | | KCFLAGS=-Wno-error | yes | >=6.12.101:https://raw.githubusercontent.com/Ag2sap/HG680P-WiFi-Fix-Armbian-ARM64-RTL8189FS-Driver-Kernel-6.12-/refs/heads/main/patches/kernel-6.12/0001-cfg80211-set-monitor-channel-signature.patch
# Alternatif: pohon driver DKMS (Makefile di root) - belum dicek apakah sudah memuat perbaikan cfg80211:
# rtl8189fs | https://github.com/elsangithub/Driver_rtl8189fs_for_HG680P_Wifion.git | main | | KCFLAGS=-Wno-error | yes

[packages]
# Userspace yang kemungkinan dibutuhkan agar wlan bisa dipakai di OpenWrt (modul cfg80211 sudah ada di kernel OPHUB).
wpad-basic-mbedtls iw kmod-cfg80211 wireless-regdb

[notes]
Chip hanya aktif bila DTB board menyalakan SDIO-nya. Cek di STB: cat /sys/bus/sdio/devices/*/device -> 0xf179.
Bila kosong, modul tetap terpasang tanpa efek (tidak membuat boot/compile gagal), tetapi wlan tidak muncul.
Build memakai toolchain SAMA dengan kernel, jadi workaround CONFIG_CC_HAS_MIN_FUNCTION_ALIGNMENT milik skrip
on-device tidak diperlukan; KCFLAGS=-Wno-error mengikuti skrip tersebut (hapus bila tidak perlu).
Kernel lain selain 6.12 (mis. 6.18) mungkin butuh patch API tambahan: tambahkan patch baru dengan syarat versinya.
Lisensi driver: GPL-2.0 (periksa repo sumber).
''',
    'docs/EXTERNAL-MODULES.md': r'''# Modul kernel eksternal, patch, dan recipe (untuk pengguna lanjut)

Menambah modul kernel eksternal **bukan** sekadar "tambah modul". Selalu ada tiga lapisan yang
harus Anda putuskan sendiri; workflow tidak menebak dan tidak menambah paket secara diam-diam.

| Lapisan | Pertanyaan | Dikendalikan lewat |
|---|---|---|
| 1. Modul kernel (`.ko`) | Sumbernya apa? Perlu patch? Untuk versi kernel mana? | `kernel_modules_extra` / `config/kernel/modules.txt` |
| 2. Kernel itu sendiri | Opsi kernel apa yang harus aktif / mati? | `kernel_config_extra` / `config.fragment` |
| 3. Isi image OpenWrt | Paket userspace apa yang ikut (daemon, LuCI, wpad, firmware)? Blacklist apa? | `extra_packages`, `extra_sources`, `config/image-files/` |

Karena `remake` mengganti seluruh `/lib/modules` OpenWrt dengan modul kernel OPHUB, modul eksternal
HARUS dibangun terhadap kernel OPHUB (lapisan 1). Paket `kmod-*` OpenWrt hanya memenuhi dependensi apk/opkg.

## 1. Tiga cara memasukkan modul

1. **Input workflow** `kernel_modules_extra` (satu baris, modul dipisah `;`) - paling cepat.
2. **Berkas** `config/kernel/modules.txt` - permanen untuk repo Anda.
3. **Recipe** `config/recipes/<nama>.conf` + input `recipes=<nama>` - modul + paket + sumber + catatan dalam satu paket.

Tidak perlu menyalin source ke repo bila sumbernya ada di Git (URL cukup). Source milik sendiri boleh
ditaruh di `config/kernel/external/<nama>/` dan ditulis `local:config/kernel/external/<nama>`.

## 2. Format satu modul (8 kolom, dipisah `|`, kolom belakang boleh dikosongkan)

```
nama | sumber | ref | subdir | make_args | autoload | patches | kernel
```

| Kolom | Arti |
|---|---|
| `nama` | nama proyek (huruf, angka, `. _ -`) |
| `sumber` | URL git (`https://`, `git://`, `ssh://`) atau `local:path/di/repo` |
| `ref` | branch / tag / **commit SHA** (boleh disingkat) |
| `subdir` | folder berisi `Makefile`/`Kbuild` (mis. `src`) |
| `make_args` | argumen make, mis. `KCFLAGS=-Wno-error`; token `@native` = jalankan Makefile proyek sendiri, bukan kbuild `M=` |
| `autoload` | `yes` (default) menulis nama `.ko` ke `/etc/modules.d/80-ext-<nama>`; `no` = tidak |
| `patches` | daftar patch untuk **source modul**, dipisah spasi (lihat bawah) |
| `kernel` | syarat versi kernel: modul hanya dibangun bila cocok, selain itu dilewati |

Singkatan: `nama=URL@ref`.

## 3. Patch untuk source modul

Patch di sini mengubah **source driver**, bukan kernel (untuk patch kernel pakai `config/kernel/patches/`).
Bentuk: `[SYARAT:]SUMBER` dengan SUMBER = `https://...` (URL *raw*) atau `local:path/di/repo.patch`.

- Syarat versi: `>=6.12.101`, `<6.13`, `>=6.1&<6.12` (AND dengan `&`), operator `< <= > >= = == !=`.
  `=6.12` cocok untuk semua `6.12.x`. Tanpa syarat = selalu dipakai.
- Satu daftar modul bisa dipakai untuk banyak kernel: patch API baru diberi `>=...`, patch API lama `<...`.
- Patch diterapkan dengan `patch -p1` (lalu `-p0` bila gagal) di akar source modul, berurutan.
- **Kode patch tidak bisa ditempel langsung di input workflow**: kolom input GitHub satu baris dan
  patch sensitif terhadap spasi/tab/baris baru. Gunakan URL raw (GitHub *Raw*, Gist) atau commit berkas
  `.patch` ke repo lalu tulis `local:`.
- Sebelum compile kernel (yang berjam-jam), workflow mengunduh patch dan **mencobanya ke source modul**
  untuk seri kernel yang dipilih. Patch tidak cocok / subdir salah / URL 404 = gagal dalam hitungan menit.
  Preflight mengasumsikan sub-versi terbaru dari seri itu.

Contoh (satu baris di input):

```
rtl8189fs|https://github.com/gustiarto/rtl8189fs-armbian.git|786a5816||KCFLAGS=-Wno-error|yes|>=6.12.101:https://raw.githubusercontent.com/USER/REPO/main/0001-fix.patch
```

## 4. Checklist lanjutan (hal yang menjadi tanggung jawab Anda)

- **API kernel berubah antar versi.** Cari tahu sejak versi berapa (mainline vs backport ke LTS) dan tulis
  syaratnya di kolom `patches`/`kernel`. Contoh nyata: `set_monitor_channel` cfg80211 (mainline 6.13,
  di-backport ke 6.12.y - catatan Armbian menyebut 6.12.101). Satu modul gagal build = seluruh job gagal.
- **Dependensi kernel.** Opsi Kconfig yang dibutuhkan (netfilter, conntrack, cfg80211...) -> `kernel_config_extra`.
  Opsi yang dependensinya tak terpenuhi dikembalikan Kconfig dan dilaporkan sebagai warning setelah compile.
- **Paket di image.** Modul Wi-Fi butuh `wpad-*`/`iw`/`wireless-regdb`; modul jaringan/filter biasanya butuh
  daemon + LuCI. Tambahkan lewat `extra_packages` / `extra_sources`.
- **Konflik dengan driver bawaan.** Hapus modul bawaan (`modules-remove.txt`) dan/atau blacklist di
  `config/image-files/etc/modprobe.d/*.conf`.
- **Perangkat keras.** Modul untuk chip yang tidak ada di STB tertentu tetap aman: ia terpasang tanpa efek dan
  tidak membuat compile atau boot gagal. Wi-Fi SDIO butuh DTB yang menyalakan chipnya.
- **Lisensi dan kepercayaan.** Kode pihak ketiga dijalankan di runner Anda dan masuk ke image; periksa isinya.

## 5. Recipe

`config/recipes/<nama>.conf` menggabungkan bagian `[info] [modules] [module-remove] [kernel-config]
[sources] [packages] [openwrt-config] [notes]` (sintaks sama dengan berkas/input biasa). Aktifkan dengan
`recipes=nama1,nama2`. Urutan penggabungan: berkas `config/...` -> recipe -> input workflow.
Recipe dengan bagian kernel hanya berlaku pada `kernel_mode=compile`.

Contoh yang disertakan: `rtl8189fs` dan `oaf` (OpenAppFilter: modul kernel + daemon + LuCI). **Keduanya contoh
yang belum diuji**; baca `[notes]` di dalamnya dan sesuaikan.

## 6. Membaca log

- `plan: kernel X.Y.Z (...)` menunjukkan modul/patch apa yang dipakai untuk tiap kernel (`applied` / `skipped`).
- `preflight: <modul>: OK` = source + patch + subdir valid. Error di sini muncul sebelum compile dimulai.
- `[ OK ] <modul>: N module(s)` = `.ko` terbentuk; `vermagic ... != kernel` = modul tidak dibangun terhadap
  kernel yang sama (periksa `kernel_sign`).
- Hasil akhir ada di `modules-<versi>.tar.gz` -> folder `extra/<modul>/`.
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

External module spec (one per line in config/kernel/modules.txt or in a recipe; or ';'
separated in the `kernel_modules_extra` workflow input):

    name | source | ref | subdir | make_args | autoload | patches | kernel

  name       module/project name (letters, digits, . _ -)
  source     git URL (https/git/ssh)  OR  local:<path inside this repo>
  ref        optional branch / tag / commit SHA (git sources only)
  subdir     optional sub directory that contains the Makefile (e.g. src)
  make_args  optional extra make arguments, space separated (KEY=value ...)
             special token  @native  = run the project's own Makefile instead of kbuild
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

Sub-commands: modules | remove | cond | fetch | plan | preflight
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


def cmd_fetch(args):
    mods = load_modules(os.path.join(args.ext, "modules.list"))
    pdir = os.path.join(args.ext, "patches")
    shutil.rmtree(pdir, ignore_errors=True)
    ws = os.path.realpath(args.workspace)
    total = 0
    for name, _k, _s, _r, _sd, _ma, _au, patches, _kc in mods:
        for idx, tok in enumerate(patches.split(), 1):
            cond, src = split_patch_token(tok)
            dest_dir = os.path.join(pdir, name)
            os.makedirs(dest_dir, exist_ok=True)
            dest = os.path.join(dest_dir, f"{idx:02d}.patch")
            if src.startswith("local:"):
                path = os.path.realpath(os.path.join(ws, src[len("local:"):]))
                if not path.startswith(ws + os.sep) or not os.path.isfile(path):
                    die(f"Module {name}: local patch not found in the repository: {src}")
                with open(path, "rb") as fh:
                    data = fh.read()
            else:
                req = urllib.request.Request(src, headers={"User-Agent": "openwrt-stable-ophub"})
                try:
                    with urllib.request.urlopen(req, timeout=60) as resp:  # nosec - https only, validated
                        data = resp.read(MAX_PATCH_BYTES + 1)
                except Exception as exc:  # noqa: BLE001
                    die(f"Module {name}: cannot download patch {src}: {exc}")
            if len(data) > MAX_PATCH_BYTES:
                die(f"Module {name}: patch {src} is larger than {MAX_PATCH_BYTES // 1024} KiB")
            text = data.decode("utf-8", errors="replace")
            if not looks_like_patch(text):
                die(f"Module {name}: {src} does not look like a unified diff "
                    f"(for GitHub use the 'Raw' URL, not the HTML page)")
            with open(dest, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text if text.endswith("\n") else text + "\n")
            total += 1
            print(f"fetch: {name}/{idx:02d}.patch  cond={cond or 'always'}  <- {src}")
    print(f"fetch: {total} patch file(s)")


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


def cmd_preflight(args):
    mods = load_modules(os.path.join(args.ext, "modules.list"))
    m = re.match(r"^(\d+)\.(\d+)", args.series or "")
    if not m or not mods:
        print("preflight: nothing to check")
        return
    kver = (int(m.group(1)), int(m.group(2)), 999)  # newest of the series (kernel_auto=true)
    ws = os.path.realpath(args.workspace)
    tmp = tempfile.mkdtemp(prefix="preflight-")
    failures = 0
    try:
        for name, kind, src, ref, subdir, margs, auto, patches, kcond in mods:
            if not cond_match(kcond, kver):
                print(f"preflight: {name}: skipped for series {args.series} (kernel condition '{kcond}')")
                continue
            dest = os.path.join(tmp, name)
            try:
                clone_module(kind, src, ref, dest, ws)
            except subprocess.CalledProcessError as exc:
                print(f"::error::Module {name}: cannot fetch source ({src} {ref}): "
                      f"{(exc.stderr or '').strip()[-300:]}")
                failures += 1
                continue
            notes, broken = [], False
            for idx, tok in enumerate(patches.split(), 1):
                cond, _s = split_patch_token(tok)
                if not cond_match(cond, kver):
                    notes.append(f"patch {idx:02d} not needed for {args.series}")
                    continue
                pfile = os.path.abspath(os.path.join(args.ext, "patches", name, f"{idx:02d}.patch"))
                level, msg = apply_patch(pfile, dest)
                if level is None:
                    print(f"::error::Module {name}: patch {idx:02d} (condition '{cond or 'always'}') does not apply "
                          f"to {src} {ref or '(default branch)'} for kernel series {args.series}:\n{msg}\n"
                          f"Fix the patch/ref, or restrict it with a kernel condition such as '>=6.12.101:'.")
                    failures += 1
                    broken = True
                    break
                notes.append(f"patch {idx:02d} applies ({level})")
            if broken:
                continue
            mdir = os.path.join(dest, subdir) if subdir else dest
            has_mk = any(os.path.isfile(os.path.join(mdir, f)) for f in ("Makefile", "Kbuild", "GNUmakefile"))
            if not os.path.isdir(mdir) or not has_mk:
                print(f"::error::Module {name}: no Makefile/Kbuild in '{subdir or '.'}' of the source tree; "
                      f"check the subdir field.")
                failures += 1
                continue
            print(f"preflight: {name}: OK" + (" | " + "; ".join(notes) if notes else ""))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if failures:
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
    f.set_defaults(fn=cmd_fetch)
    p = sub.add_parser("plan")
    p.add_argument("--ext", required=True)
    p.add_argument("--trees", required=True)
    p.set_defaults(fn=cmd_plan)
    pf = sub.add_parser("preflight")
    pf.add_argument("--ext", required=True)
    pf.add_argument("--series", default="")
    pf.add_argument("--workspace", required=True)
    pf.set_defaults(fn=cmd_preflight)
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
''',
    'scripts/kernel_post.sh': r'''#!/bin/bash
#==============================================================================
# kernel_post.sh - host side post-processing after the OPHUB kernel compile.
#   1. build external modules inside the (still running) OPHUB container
#   2. verify requested kernel options survived Kconfig
#   3. repack kernel tarballs (remove modules, add external ones, depmod, sha256sums)
#   4. optional cleanup of the kernel source trees we kept alive for step 1
#
# Environment: KERNEL_SIGN, KERNEL_TOOLCHAIN, NEED_EXT_BUILD, NEED_POST, KERNEL_DELETE_SOURCE,
#   KERNEL_CONFIG_EXTRA, PACKAGED_OUTPUTPATH (set by the OPHUB action), BUILD_ROOT, EXT_ALLOW_FAIL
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
            -e EXT_ALLOW_FAIL="${EXT_ALLOW_FAIL:-false}" \
            "${CONTAINER}" bash "${CPATH}/ext/kernel_modules_build.sh"
        echo "::endgroup::"
    fi

    # Verify kernel options requested through the config fragment (best effort, warnings only)
    if [[ -d "${BUILD_ROOT}/compile-kernel/kernel" ]]; then
        for tree in "${BUILD_ROOT}"/compile-kernel/kernel/*/; do
            [[ -f "${tree}.config" ]] || continue
            ver="$(grep -m1 -oE '^# Linux/arm64 [0-9]+\.[0-9]+' "${tree}.config" | awk '{print $3}')"
            [[ -n "${ver}" ]] || continue
            python3 "${SCRIPT_DIR}/kernel_config.py" verify --config "${tree}.config" --series "${ver}" \
                --file "${WORKSPACE}/config/kernel/config.fragment" --file "${EXT}/recipes/config.fragment" \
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
''',
    'scripts/kernel_repack.py': r'''#!/usr/bin/env python3
"""Repack OPHUB kernel outputs after compilation (stdlib only; needs tar, depmod, dpkg-deb).

For every <version>.tar.gz in --output (skipping deb-*.tar.gz):
  1. unpack, find modules-<kname>.tar.gz
  2. delete modules that match the removal patterns            (done first)
  3. merge external modules from <stage>/<kname>/extra/         (then add)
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
    for root, _d, files in os.walk(src):
        for f in files:
            rel = os.path.relpath(os.path.join(root, f), src)
            dst = os.path.join(moddir, "extra", rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(os.path.join(root, f), dst)
            n += 1
    return n


def run_depmod(base, kname):
    exe = shutil.which("depmod")
    if not exe:
        warn("depmod not found: modules.dep was NOT regenerated; extra modules may not autoload.")
        return False
    res = sh([exe, "-a", "-b", base, kname], check=False)
    if res.returncode != 0:
        warn(f"depmod returned {res.returncode}: {res.stderr.strip()[:300]}")
        return False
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
    out = []
    path = os.path.join(stage_k, "manifest.txt")
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            out = [ln.strip() for ln in fh if ln.strip()]
    return out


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
                # depmod -b expects <base>/lib/modules/<kname>; emulate for usr/lib layout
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
#   feeds-pre  extra feeds / package repos (config/openwrt/sources.txt + input) + diy-part1.sh
#   feeds      scripts/feeds update + install
#   overlay    files/ overlay: config/openwrt/files, inline uci-defaults, OPHUB repo link
#   config     OPHUB compatibility tweaks, compose .config, diy-part2.sh
#   defconfig  make defconfig + verification of the resolved config
#   download   make download
#   collect    copy rootfs.tar.gz / config / manifest into $OUT_DIR
#
# Environment (set by the workflow):
#   OWRT_DIR OWRT_REPO_URL OWRT_REF OWRT_VERSION OWRT_SERIES_BRANCH OWRT_FEEDS_URL
#   OWRT_IP USE_CCACHE EXTRA_PACKAGES EXTRA_SOURCES EXTRA_CONFIG UCI_INLINE STRICT_PACKAGES
#   REPO_SLUG KERNEL_MODE KERNEL_REPO_SLUG OUT_DIR RECIPES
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
RECIPES="${RECIPES:-}"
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

# Expand the selected recipes (config/recipes/*.conf) into R_SOURCES / R_PACKAGES / R_CONFIG.
R_SOURCES=""
R_PACKAGES=""
R_CONFIG=""
expand_recipes() {
    local out="${RUNNER_TEMP:-/tmp}/recipes-openwrt"
    rm -rf "${out}"
    python3 "${SCRIPT_DIR}/recipes.py" expand --kind openwrt --names "${RECIPES}" \
        --dir "${WORKSPACE}/config/recipes" --out "${out}"
    R_SOURCES="$(cat "${out}/sources.txt" 2>/dev/null || true)"
    R_PACKAGES="$(cat "${out}/packages.txt" 2>/dev/null || true)"
    R_CONFIG="$(cat "${out}/config.txt" 2>/dev/null || true)"
}

stage_clone() {
    log "Cloning ${OWRT_REPO_URL} @ ${OWRT_REF}"
    rm -rf "${OWRT_DIR}"
    mkdir -p "$(dirname "${OWRT_DIR}")"
    git clone --depth=1 --branch "${OWRT_REF}" "${OWRT_REPO_URL}" "${OWRT_DIR}"
    local sha
    sha="$(git -C "${OWRT_DIR}" rev-parse HEAD)"
    log "OpenWrt commit: ${sha}"
    [[ -n "${GITHUB_OUTPUT:-}" ]] && echo "commit=${sha}" >>"${GITHUB_OUTPUT}"
    [[ -d "${OWRT_DIR}/target/linux/armsr" ]] ||
        fail "This OpenWrt ref has no target/linux/armsr (needs OpenWrt >= 23.05)."
}

stage_feeds_pre() {
    cd "${OWRT_DIR}"
    expand_recipes
    python3 "${SCRIPT_DIR}/openwrt_config.py" sources --owrt . \
        --file "${CFG}/sources.txt" --spec "${R_SOURCES}"$'\n'"${EXTRA_SOURCES}"
    if [[ -f "${CFG}/diy-part1.sh" ]]; then
        log "Running diy-part1.sh"
        bash "${CFG}/diy-part1.sh"
    fi
}

stage_feeds() {
    cd "${OWRT_DIR}"
    ./scripts/feeds update -a
    ./scripts/feeds install -a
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
    expand_recipes
    local version_arg=()
    [[ "${OWRT_VERSION}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] && version_arg=(--version "${OWRT_VERSION}" --feeds-url "${OWRT_FEEDS_URL}")
    python3 "${SCRIPT_DIR}/openwrt_config.py" compose \
        --seed "${CFG}/seed.config" --packages "${CFG}/packages.txt" \
        --extra-packages "${R_PACKAGES} ${EXTRA_PACKAGES}" --extra-config "${R_CONFIG}"$'\n'"${EXTRA_CONFIG}" \
        "${version_arg[@]}" --ccache "${USE_CCACHE}" --ccache-dir '$(TOPDIR)/.ccache' \
        --out .config --requested-out "${RUNNER_TEMP:-/tmp}/requested-packages.txt"

    if [[ -f "${CFG}/diy-part2.sh" ]]; then
        log "Running diy-part2.sh"
        bash "${CFG}/diy-part2.sh"
    fi
}

stage_defconfig() {
    cd "${OWRT_DIR}"
    make defconfig
    local strict=()
    [[ "${STRICT_PACKAGES}" == "true" ]] && strict=(--strict)
    python3 "${SCRIPT_DIR}/openwrt_config.py" verify --config .config \
        --requested "${RUNNER_TEMP:-/tmp}/requested-packages.txt" "${strict[@]}"
}

stage_download() {
    cd "${OWRT_DIR}"
    make download -j8
    find dl -size -1024c -exec ls -l {} \; -exec rm -f {} \; 2>/dev/null || true
}

stage_collect() {
    cd "${OWRT_DIR}"
    mkdir -p "${OUT_DIR}"
    local rootfs
    rootfs="$(find bin/targets -type f -name '*-generic-rootfs.tar.gz' | head -n 1)"
    [[ -n "${rootfs}" ]] || fail "rootfs.tar.gz was not produced (see build log)."
    cp -f "${rootfs}" "${OUT_DIR}/"
    cp -f .config "${OUT_DIR}/config"
    local manifest
    manifest="$(find bin/targets -type f -name '*.manifest' | head -n 1 || true)"
    [[ -n "${manifest}" ]] && cp -f "${manifest}" "${OUT_DIR}/packages.manifest"
    ls -lh "${OUT_DIR}"
    if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
        echo "rootfs_file=$(basename "${rootfs}")" >>"${GITHUB_OUTPUT}"
    fi
}

case "${1:-}" in
    clone) stage_clone ;;
    feeds-pre) stage_feeds_pre ;;
    feeds) stage_feeds ;;
    overlay) stage_overlay ;;
    config) stage_config ;;
    defconfig) stage_defconfig ;;
    download) stage_download ;;
    collect) stage_collect ;;
    *) fail "Usage: $0 {clone|feeds-pre|feeds|overlay|config|defconfig|download|collect}" ;;
esac
''',
    'scripts/openwrt_config.py': r'''#!/usr/bin/env python3
"""Build a version-agnostic OpenWrt .config from a seed + package list (stdlib only).

Why: the OPHUB `openwrt_main` config is a full snapshot .config. Symbols and package
names drift between snapshot and stable releases, so instead we write a *minimal*
.config (target + rootfs type + selected packages) and let `make defconfig` resolve
every dependency for the chosen OpenWrt version. Unknown packages are dropped by
defconfig and reported by the `verify` sub-command.

Sub-commands
  compose  build .config (before `make defconfig`)
  verify   check the resolved .config (after `make defconfig`)
  sources  add extra feeds / clone extra package repositories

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
    must = ["CONFIG_TARGET_armsr_armv8_DEVICE_generic", "CONFIG_TARGET_ROOTFS_TARGZ"]
    bad = [s for s in must if cfg.get(s) != "y"]
    if bad:
        die("Resolved config lost required symbols: " + ", ".join(bad) +
            ". This OpenWrt ref may not provide target armsr/armv8.")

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
    'scripts/recipes.py': r'''#!/usr/bin/env python3
"""Recipes: reusable bundles in config/recipes/<name>.conf (stdlib only).

A recipe groups everything one feature needs, so one workflow input (`recipes`) can switch
it on. Nothing is hidden: every section uses exactly the same syntax as the matching file
or workflow input, and everything is expanded into the normal channels:

  [info]            free text, first line = title (printed in the log / job summary)
  [modules]         config/kernel/modules.txt syntax           (external kernel modules)
  [module-remove]   config/kernel/modules-remove.txt syntax    (built-in modules to delete)
  [kernel-config]   config/kernel/config.fragment syntax       (kernel .config changes)
  [sources]         config/openwrt/sources.txt syntax          (feed / pkg git sources)
  [packages]        config/openwrt/packages.txt syntax         (packages to add / remove)
  [openwrt-config]  raw OpenWrt .config lines
  [notes]           free text shown in the log (what the recipe assumes, what to verify)

Sub-commands
  expand   --kind kernel|openwrt --names a,b --dir config/recipes --out DIR
  check    --names a,b --dir config/recipes
  has-kernel --names a,b --dir config/recipes     (exit 0 when a recipe touches the kernel)
  list     --dir config/recipes
"""
import argparse
import os
import re
import sys

SECTIONS = ("info", "modules", "module-remove", "kernel-config", "sources", "packages",
            "openwrt-config", "notes")
KERNEL_SECTIONS = ("modules", "module-remove", "kernel-config")
OUTPUTS = {
    "kernel": {"modules": "modules.txt", "module-remove": "modules-remove.txt",
               "kernel-config": "config.fragment"},
    "openwrt": {"sources": "sources.txt", "packages": "packages.txt", "openwrt-config": "config.txt"},
}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
TEXT_SECTIONS = ("info", "notes")


def die(msg):
    print(f"::error::{msg}", file=sys.stderr)
    sys.exit(1)


def split_names(text):
    names = []
    for n in re.split(r"[\s,;]+", text or ""):
        if not n:
            continue
        if not NAME_RE.match(n):
            die(f"Invalid recipe name {n!r} (lowercase letters, digits, . _ -)")
        if n not in names:
            names.append(n)
    return names


def available(directory):
    if not os.path.isdir(directory):
        return []
    return sorted(f[:-5] for f in os.listdir(directory) if f.endswith(".conf"))


def load(directory, name):
    path = os.path.join(directory, name + ".conf")
    if not os.path.isfile(path):
        have = ", ".join(available(directory)) or "(none)"
        die(f"Recipe '{name}' not found in {directory}. Available: {have}")
    secs = {s: [] for s in SECTIONS}
    cur = None
    with open(path, encoding="utf-8") as fh:
        for n, raw in enumerate(fh, 1):
            line = raw.rstrip("\n")
            m = re.match(r"^\[([A-Za-z-]+)\]\s*$", line)
            if m:
                cur = m.group(1).lower()
                if cur not in secs:
                    die(f"{path}:{n}: unknown section [{cur}] (allowed: {', '.join(SECTIONS)})")
                continue
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if cur is None:
                die(f"{path}:{n}: content before the first [section]")
            secs[cur].append(line.strip() if cur in TEXT_SECTIONS else line.rstrip())
    return secs


def has_kernel_parts(secs):
    return any(secs[s] for s in KERNEL_SECTIONS)


def cmd_expand(args):
    names = split_names(args.names)
    os.makedirs(args.out, exist_ok=True)
    chunks = {fn: [] for fn in OUTPUTS[args.kind].values()}
    notes = []
    for name in names:
        secs = load(args.dir, name)
        for sec, fn in OUTPUTS[args.kind].items():
            if secs[sec]:
                chunks[fn].append(f"# --- recipe: {name} [{sec}]")
                chunks[fn].extend(secs[sec])
        title = secs["info"][0] if secs["info"] else name
        notes.append((name, title, secs["info"][1:], secs["notes"], has_kernel_parts(secs)))
    for fn, lines in chunks.items():
        with open(os.path.join(args.out, fn), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + ("\n" if lines else ""))
    if not names:
        print(f"recipes[{args.kind}]: none selected")
        return
    print(f"recipes[{args.kind}]: " + ", ".join(names))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    md = ["### Recipes in use"] if summary else []
    for name, title, extra, nts, _k in notes:
        print(f"  * {name}: {title}")
        for ln in extra + nts:
            print(f"      {ln}")
        if summary:
            md.append(f"- **{name}** - {title}")
            md.extend(f"  - {ln}" for ln in extra + nts)
    if summary and args.kind == "openwrt":  # print once per run: the OpenWrt/rootfs side
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("\n".join(md) + "\n")


def cmd_check(args):
    names = split_names(args.names)
    for n in names:
        load(args.dir, n)
    print("recipes: OK" + (": " + ", ".join(names) if names else " (none selected)"))


def cmd_has_kernel(args):
    for n in split_names(args.names):
        if has_kernel_parts(load(args.dir, n)):
            sys.exit(0)
    sys.exit(1)


def cmd_list(args):
    for n in available(args.dir):
        secs = load(args.dir, n)
        print(f"{n}: {secs['info'][0] if secs['info'] else ''}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("expand")
    e.add_argument("--kind", required=True, choices=sorted(OUTPUTS))
    e.add_argument("--names", default="")
    e.add_argument("--dir", required=True)
    e.add_argument("--out", required=True)
    e.set_defaults(fn=cmd_expand)
    for nm, fn in (("check", cmd_check), ("has-kernel", cmd_has_kernel)):
        c = sub.add_parser(nm)
        c.add_argument("--names", default="")
        c.add_argument("--dir", required=True)
        c.set_defaults(fn=fn)
    l = sub.add_parser("list")
    l.add_argument("--dir", required=True)
    l.set_defaults(fn=cmd_list)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
''',
    'scripts/resolve_openwrt_ref.py': r'''#!/usr/bin/env python3
"""Resolve a OpenWrt release selector into a git ref plus metadata (stdlib only).

Selectors:
  latest-stable | old-stable | vX.Y.Z | openwrt-X.Y | custom (uses --custom)
Any other value is treated as a custom tag/branch name.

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


def stable_tags():
    tags = []
    for ref in ls_remote("refs/tags/v*"):
        name = ref.replace("refs/tags/", "", 1)
        m = TAG_RE.match(name)
        if m:
            tags.append(tuple(int(x) for x in m.groups()))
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
    if sel == "custom":
        sel = (custom or "").strip()
        if not sel:
            die("openwrt_release=custom needs openwrt_custom_ref (tag or branch).")

    if sel in ("latest-stable", "old-stable"):
        tags = stable_tags()
        if not tags:
            die("No stable vX.Y.Z tags found on the OpenWrt repository.")
        series = sorted({(a, b) for a, b, _ in tags}, reverse=True)
        idx = 0 if sel == "latest-stable" else 1
        if idx >= len(series):
            die("There is no older stable series available.")
        want = series[idx]
        best = max(t for t in tags if (t[0], t[1]) == want)
        sel = "v%d.%d.%d" % best

    kind = ref_kind(sel)
    if not kind:
        hint = ""
        m = TAG_RE.match(sel)
        if m:
            wanted = tuple(int(x) for x in m.groups()[:2])
            near = [t for t in stable_tags() if t[:2] == wanted]
            if near:
                hint = " Available in that series: " + ", ".join("v%d.%d.%d" % t for t in near[-5:])
        die(f"Ref '{sel}' was not found as a tag or branch in {REPO}.{hint}")

    out = {"ref": sel, "ref_type": kind, "repo_url": REPO}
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
})
if __name__ == "__main__":
    sys.exit(main())
