#!/usr/bin/env python3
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
