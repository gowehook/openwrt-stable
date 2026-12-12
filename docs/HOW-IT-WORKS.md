# Cara kerja

## Alur workflow image

```text
prepare ──► check-kernel   (hanya check_only + compile)
        ├─► kernel         (matrix per seri, runner ARM; hanya compile)
        ├─► rootfs         (dilewati bila rootfs identik ada di cache)
        └─► package        (matrix per kelompok board) ──► finalize
```

- **prepare**: resolusi versi OpenWrt (+ commit-nya), validasi input, pemilihan board, pencatatan commit OPHUB,
  sidik jari rootfs + pencarian cache, ringkasan rencana, pembuatan Release (kecuali `check_only`).
- **kernel**: kernel OPHUB dikompilasi, lalu kustomisasi (modul eksternal, penghapusan modul, repack).
- **rootfs**: OpenWrt stable dikompilasi dari source memakai `.config` minimal (`seed.config` + `packages.txt`).
- **package**: rantai OPHUB (`remake`) membungkus rootfs + kernel menjadi image `*.img.gz` per board.

Workflow **Compile kernel (custom)** memakai tahap *kernel* yang sama (composite action `kernel-build`) tanpa rootfs
dan image.

## Tiga cara mendapatkan kernel (`kernel_mode`)

| Mode | Kernel berasal dari | Modul eksternal | Kapan dipakai |
|---|---|---|---|
| `compile` | dikompilasi pada run ini (OPHUB + kustomisasi Anda) | ikut dibangun | kernel/modul kustom |
| `release` | Release `kernel_<usage>` di repo ini (hasil `compile` sebelumnya) | ikut (dari Release) | image tanpa compile ulang kernel |
| `ophub` | Release resmi `ophub/kernel` | tidak ada | cepat; board vendor |

## Perjalanan modul kernel eksternal

```text
kernel OPHUB dikompilasi (container Armbian, 2-3 jam tanpa cache)
   └─ preflight sudah memeriksa sumber, patch, subdir, Makefile (sebelum compile)
   └─ kernel_post.sh
        ├─ kernel_modules_build.sh   kbuild (+ CONFIG_X=m otomatis) -> fallback native -> diagnosis
        ├─ kernel_repack.py          .ko -> kernel/extra/<modul>/ di modules-<versi>.tar.gz, depmod
        └─ <versi>.ext-modules.txt   daftar autoload untuk image builder
rootfs OpenWrt + kernel ──► remake OPHUB: hapus /lib/modules/*, ekstrak modul kernel, symlink semua .ko
```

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

## Ketahanan terhadap kegagalan (hemat menit Actions)

Compile kernel dan rootfs masing-masing bisa memakan 2-3 jam. Karena kegagalan sering baru muncul di akhir
(modul eksternal, paket `kmod-*` pihak ketiga), builder dirancang agar kegagalan **murah**:

| Mekanisme | Efek |
|---|---|
| **ccache bergulir** (kernel per seri, OpenWrt per ref) | cache dipulihkan di awal dan **disimpan walau job gagal** (`if: always()`); re-run mengompilasi ulang dari cache |
| **Pemangkasan cache lama** | hanya entri terbaru per seri/ref yang disimpan (kuota cache Actions 10 GB per repo); butuh izin `actions: write` (sudah diset di workflow) |
| **Preflight modul** | sumber, patch, subdir, dan analisis Makefile diperiksa sebelum compile kernel (dalam detik/menit) |
| **Audit `kmod-*` rootfs** | saat `defconfig` (juga pada `check_only`): peringatan untuk `kmod-*` pihak ketiga yang diminta eksplisit tetapi tidak dibutuhkan paket lain |
| **Ringkasan kegagalan** | *Job summary* berisi tabel modul, saran, dan 25 baris log (kernel); paket gagal + error compiler pertama (rootfs) |
| **Artifact log** | log build modul yang gagal diunggah sebagai `ext-module-logs-<seri>` (retensi 7 hari) |

Catatan:

- ccache tidak mempercepat *seluruh* waktu: persiapan runner, unduh source, dan tahap non-compile tetap berjalan.
- Kernel: `kernel_publish`/artifact hanya dibuat bila job sukses. Pada `module_failure=stop` kernel yang gagal
  tidak dipublikasikan; gunakan `module_failure=skip` bila ingin kernel tanpa modul yang bermasalah.
- Cache Actions dihapus GitHub bila tidak diakses 7 hari atau melewati kuota; run berikutnya hanya lebih lambat.

### Mengulang hanya yang gagal

- **Re-run failed jobs** (halaman run): job yang sudah sukses, mis. kernel, tidak dikompilasi ulang; artifact-nya
  (retensi 3 hari pada workflow image, 7 hari pada *Compile kernel*) dipakai job yang diulang. Cocok bila kegagalannya
  sementara (jaringan, runner).
- Re-run memakai **commit yang sama**. Setelah Anda memperbaiki file di repo (mis. `modules.txt`), jalankan workflow
  baru lewat **Run workflow**: ccache run sebelumnya tetap dipulihkan lewat `restore-keys`, jadi compile ulang tetap cepat.

## Mode cek saja (`check_only`)

Berhenti sebelum compile. Yang diperiksa: format & bentrok input, versi OpenWrt, daftar board, keberadaan Release
kernel (mode `release`), sumber modul + patch + subdir + analisis Makefile + config kernel, serta hasil
`make defconfig` (paket yang masuk/gugur) dan audit `kmod-*`. Yang **tidak** dibuktikan: modul benar-benar
terkompilasi, image bisa boot, paket berjalan. Perkiraan waktu: belasan menit (terutama persiapan feed OpenWrt).

## Pengujian dan CI

Skrip yang menjalankan build sungguhan punya tes unit (`tests/`) dan workflow **CI** kecil (±1 menit) yang
berjalan saat `scripts/`, `tests/`, `tools/`, `.github/` atau `config/kernel/modules.txt` berubah:

```bash
python3 -m unittest discover -s tests -v
```

Tes memakai "kbuild mini" (`tests/fakekernel.py`) yang meniru semantik `make -C <kernel> M=<dir> modules`
sehingga masalah seperti `rc=0, 0 .ko produced` dapat direproduksi dan diverifikasi tanpa compile kernel.

## Commit OPHUB

Workflow memakai aksi OPHUB `@main`, sehingga selalu memakai OPHUB terbaru. Commit tiap repo OPHUB dicatat
di ringkasan run dan catatan Release. Bila build tiba-tiba berubah/rusak tanpa perubahan di repo ini, bandingkan
commit OPHUB dengan run sebelumnya. (SHA diambil saat tahap prepare; bisa berbeda tipis bila OPHUB commit di tengah run.)

## Runner

Compile kernel memakai `ubuntu-26.04-arm`. Repo publik: 4 vCPU gratis. Repo privat: 2 vCPU dan memakai menit paket
Anda, jadi build lebih lambat dan compile kernel bisa mendekati batas 6 jam per job.
