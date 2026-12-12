#!/usr/bin/env python3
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
