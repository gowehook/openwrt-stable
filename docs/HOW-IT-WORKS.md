# Cara kerja

## Alur workflow image

```
prepare ──► check-kernel (hanya check_only + compile)
        ├─► kernel (matrix per seri, runner ARM; hanya compile)
        ├─► rootfs (dilewati bila rootfs identik ada di cache)
        └─► package (matrix per kelompok board) ──► finalize
```

- **prepare**: resolusi versi OpenWrt (+ commit-nya), validasi input, pemilihan board, pencatatan commit OPHUB,
  sidik jari rootfs + pencarian cache, ringkasan rencana, pembuatan Release (kecuali `check_only`).
- **kernel**: kernel OPHUB dikompilasi, lalu kustomisasi (modul eksternal, penghapusan modul, repack).
- **rootfs**: OpenWrt stable dikompilasi dari source memakai `.config` minimal (`seed.config` + `packages.txt`).
- **package**: rantai OPHUB (`remake`) membungkus rootfs + kernel menjadi image `*.img.gz` per board.

## Release yang dibuat

| Tag | Isi |
|---|---|
| `OpenWrt_openwrt_<seri>_<YYYY.MM>` | image `*.img.gz` + catatan (versi, kernel, commit OPHUB). Mengandung `_openwrt_<seri>_` agar update online luci-app-amlogic cocok |
| `kernel_<usage>` | kernel kustom `<versi>.tar.gz` (+ `deb-...`) untuk update kernel online & `kernel_mode=release` |
| `rootfs_cache` | cache rootfs (`<sidik-jari>-rootfs.tar.gz`, `-config`, `-packages.manifest`); hanya 5 build terbaru disimpan |

## Pakai ulang rootfs

Rootfs punya **sidik jari** dari semua yang memengaruhinya: commit OpenWrt, `seed.config`, `packages.txt`,
`sources.txt`, `diy-part*.sh`, `config/openwrt/files/**`, input `extra_*`/`uci_defaults_inline`/`openwrt_ip`,
commit `luci-app-amlogic` dan tiap sumber pihak ketiga, serta logika build repo ini. Sidik jari sama = rootfs
lama dipakai (hemat 3-5 jam); beda = dibangun ulang otomatis.

- **Tidak** memengaruhi sidik jari (jadi tidak memicu rebuild): `openwrt_board`, `openwrt_kernel`, `kernel_sign`,
  modul kernel, `config/kernel/**`, `config/image-files/**`, `builder_name`, `openwrt_size`.
- Tidak terdeteksi: feed resmi OpenWrt yang berubah sementara ref/commit tetap sama -> pakai `rootfs_reuse=rebuild`.
- Mengganti `kernel_mode` ke/dari `ophub` memicu rebuild (alamat repo kernel ikut tertanam di image).

## Mode cek saja (`check_only`)

Berhenti sebelum compile. Yang diperiksa: format & bentrok input, versi OpenWrt, daftar board, keberadaan Release
kernel (mode `release`), sumber modul + patch + subdir + config kernel, serta hasil `make defconfig` (paket yang
masuk/gugur). Yang **tidak** dibuktikan: modul benar-benar terkompilasi, image bisa boot, paket berjalan.
Perkiraan waktu: belasan menit (terutama persiapan feed OpenWrt).

## Commit OPHUB

Workflow memakai aksi OPHUB `@main`, sehingga selalu memakai OPHUB terbaru. Commit tiap repo OPHUB dicatat
di ringkasan run dan catatan Release. Bila build tiba-tiba berubah/rusak tanpa perubahan di repo ini, bandingkan
commit OPHUB dengan run sebelumnya. (SHA diambil saat tahap prepare; bisa berbeda tipis bila OPHUB commit di tengah run.)

## Runner

Compile kernel memakai `ubuntu-26.04-arm`. Repo publik: 4 vCPU gratis. Repo privat: 2 vCPU dan memakai menit paket
Anda, jadi build lebih lambat dan compile kernel bisa mendekati batas 6 jam per job.
