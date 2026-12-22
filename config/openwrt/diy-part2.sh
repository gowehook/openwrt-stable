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

# Set the default password for the 'root' user
sed -i 's/root:$1$V4UetPzk$CYXluq4wUazHjmCDBCqXF.::0:99999:7:::/root:::0:99999:7:::/g' package/base-files/files/etc/shadow

# Vantage
mkdir -p files/etc/apk/keys files/etc/apk/repositories.d
wget -qO files/etc/apk/keys/vantage-signing.pem https://anothadev.github.io/luci-theme-vantage/vantage-signing.pem
echo "c8a6c83eeb49ca2407932fb5e95785776128cef87db75ebaea0fe4171eee2157  files/etc/apk/keys/vantage-signing.pem" | sha256sum -c -
echo 'https://anothadev.github.io/luci-theme-vantage/25.12/packages.adb' >> files/etc/apk/repositories.d/customfeeds.list
