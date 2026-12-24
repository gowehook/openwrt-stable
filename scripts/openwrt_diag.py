#!/usr/bin/env python3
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
