#!/usr/bin/env python3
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
