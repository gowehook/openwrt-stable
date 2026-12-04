#!/usr/bin/env python3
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
