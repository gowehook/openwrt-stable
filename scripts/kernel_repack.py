#!/usr/bin/env python3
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
