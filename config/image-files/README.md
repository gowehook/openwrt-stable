# image-files

Isi folder ini disalin ke **root filesystem image** pada tahap *packaging* OPHUB
(input `openwrt_files` milik action OPHUB), setelah rootfs OpenWrt diekstrak dan
sebelum kernel diganti. Cocok untuk:

- `etc/modules.d/NN-nama` (autoload modul kernel eksternal secara manual)
- `etc/modprobe.d/*.conf` (blacklist, mis. `blacklist r8169`)
- `lib/firmware/...` firmware tambahan
- `etc/config/*`, `etc/banner`, skrip, dsb.

Beda dengan `config/openwrt/files/` yang masuk saat OpenWrt dikompilasi (rootfs.tar.gz).
Untuk uci-defaults, pakai `config/openwrt/files/etc/uci-defaults/` (lebih lazim).
