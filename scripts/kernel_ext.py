#!/usr/bin/env python3
"""Normalize external kernel module / module removal specs (stdlib only).

External module spec (one per line in config/kernel/modules.txt, or ';' separated in
the `kernel_modules_extra` workflow input):

    name | source | ref | subdir | make_args | autoload

  name       module/project name (letters, digits, . _ -)
  source     git URL (https/git/ssh)  OR  local:<path inside this repo>
  ref        optional branch/tag/commit (git sources only)
  subdir     optional sub directory that contains the Makefile (e.g. src)
  make_args  optional extra make arguments, space separated (KEY=value ...)
             special token  @native  = run the project's own Makefile instead of kbuild
  autoload   yes (default) | no  -> add the built .ko names to /etc/modules.d in the image

Shorthand:  name=URL[@ref]

Removal spec (config/kernel/modules-remove.txt or `kernel_modules_remove`):
  module name (e.g. xt_FULLCONENAT) or a glob matched against the path relative to the
  modules dir (e.g. kernel/drivers/net/wireless/ath/*).
"""
import argparse
import os
import re
import sys

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
REF_RE = re.compile(r"^[A-Za-z0-9._/\-]*$")
SUBDIR_RE = re.compile(r"^[A-Za-z0-9._/\-]*$")
ARGS_RE = re.compile(r"^[A-Za-z0-9_=./:@,+\- ]*$")
PATTERN_RE = re.compile(r"^[A-Za-z0-9_.*?/\[\]\-]+$")
GIT_RE = re.compile(r"^(https://|git://|ssh://|git@)")


def die(msg):
    print(f"::error::{msg}", file=sys.stderr)
    sys.exit(1)


def read_file(path):
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    return ""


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
            die(f"Bad module spec {entry!r}: use name|source|ref|subdir|make_args|autoload or name=URL[@ref]")
        name, src = entry.split("=", 1)
        ref = ""
        m = re.match(r"^(.*?)@([A-Za-z0-9._/\-]+)$", src)
        if m and "://" in m.group(1):
            src, ref = m.group(1), m.group(2)
        fields = [name.strip(), src.strip(), ref, "", "", "yes"]
    else:
        fields = [f.strip() for f in entry.split("|")]
        fields += [""] * (6 - len(fields))
        fields = fields[:6]
        if not fields[5]:
            fields[5] = "yes"
    name, src, ref, subdir, margs, auto = fields
    if not NAME_RE.match(name):
        die(f"Invalid module name {name!r}")
    if src.startswith("local:"):
        kind, path = "local", src[len("local:"):].strip().strip("/")
        if not path or ".." in path.split("/"):
            die(f"Invalid local path for module {name!r}: {src!r}")
        if not re.match(r"^[A-Za-z0-9._/\-]+$", path):
            die(f"Invalid characters in local path for module {name!r}")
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
    return [name, kind, src, ref, subdir.strip("/"), " ".join(margs.split()), auto]


def cmd_modules(args):
    entries = split_entries(read_file(args.file), args.spec)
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
    print(f"modules: {len(mods)} external module(s): " + ", ".join(m[0] for m in mods) if mods
          else "modules: none")


def cmd_remove(args):
    pats = []
    text = (read_file(args.file) + "\n" + (args.spec or ""))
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


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("modules")
    m.add_argument("--file", default="")
    m.add_argument("--spec", default="")
    m.add_argument("--out", required=True)
    m.set_defaults(fn=cmd_modules)
    r = sub.add_parser("remove")
    r.add_argument("--file", default="")
    r.add_argument("--spec", default="")
    r.add_argument("--out", required=True)
    r.set_defaults(fn=cmd_remove)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
