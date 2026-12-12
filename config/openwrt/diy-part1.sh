#!/bin/bash
# =============================================================================
# diy-part1.sh - dijalankan di dalam direktori source OpenWrt SEBELUM
# `scripts/feeds update`. Cocok untuk mengubah feeds.conf.default.
# Variabel: OWRT_DIR (path source), OWRT_VERSION, OWRT_REF
# =============================================================================
set -e
cd "${OWRT_DIR:-.}"

# Contoh: tambah feed lewat shell (alternatif dari sources.txt)
# echo 'src-git mypackages https://github.com/USER/openwrt-packages;main' >> feeds.conf.default
