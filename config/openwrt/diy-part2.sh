#!/bin/bash
# =============================================================================
# diy-part2.sh - dijalankan SETELAH feeds di-install dan .config disusun,
# SEBELUM `make defconfig`. Cocok untuk patch source, ganti default, dsb.
# Variabel: OWRT_DIR (path source), OWRT_VERSION, OWRT_REF
# =============================================================================
set -e
cd "${OWRT_DIR:-.}"

# Contoh: ganti hostname bawaan
# sed -i "s/hostname='OpenWrt'/hostname='MyBox'/" package/base-files/files/bin/config_generate

# Contoh: ubah zona waktu bawaan
# sed -i "s/timezone='UTC'/timezone='WIB-7'/" package/base-files/files/bin/config_generate
