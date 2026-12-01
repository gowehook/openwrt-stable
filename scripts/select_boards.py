#!/usr/bin/env python3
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
