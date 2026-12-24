#!/usr/bin/env python3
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
