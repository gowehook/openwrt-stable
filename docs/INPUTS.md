# Referensi input workflow

Setiap input diberi tag kategori di awal deskripsinya (urutan di layar GitHub mengikuti urutan penulisan):

| Tag | Arti |
|---|---|
| `[DASAR]` | apa yang dibuat |
| `[ROOTFS]` | isi sistem OpenWrt (paket, sumber, IP, uci-defaults) |
| `[KERNEL]` | dari mana kernelnya |
| `[KUSTOM-KERNEL]` | kustomisasi kernel - **hanya berlaku bila `kernel_mode=compile`** |
| `[IMAGE]` | pembungkusan image per board |
| `[LANJUT]` | pengaturan lanjutan - biarkan default bila ragu |

Prinsip: hal yang **tetap** (daftar paket, modul kernel, config) sebaiknya ditulis di berkas `config/` (tercatat
bersama commit, bisa diulang persis). Input workflow untuk hal yang **berubah tiap run** atau percobaan sementara.

## A. Workflow "Build OpenWrt stable system image"

| Input | Berlaku bila | Keterangan |
|---|---|---|
| `check_only` | selalu | Dry-run: validasi input, versi, board, modul/patch + analisis Makefile modul, hasil `make defconfig` + audit `kmod-*` pihak ketiga; lalu berhenti. Tanpa compile/upload/Release |
| `openwrt_release` | selalu | `latest-stable` (seri >= 25.12), `v25.12.6`, `openwrt-25.12`, atau `custom` |
| `openwrt_custom_ref` | `openwrt_release=custom` | Tag/branch OpenWrt >= 25.12 (`apk`), mis. `v25.12.5`. Terisi tetapi release bukan `custom` = diabaikan (warning) |
| `openwrt_board` | selalu | `all`, `amlogic`/`rockchip`/`allwinner`, `first50`, `range0_30`, atau nama dipisah koma. Daftar: `docs/boards.txt` |
| `signature` | selalu | Satu nama untuk kernel **dan** image, **tanpa** awalan `-`: `nama` -> `uname -r` `6.12.x-nama` + banner image `nama`. Huruf/angka/`.`/`_`/`-`, maks 40, bawaan `custom`. Pada `kernel_mode` selain `compile` hanya banner image yang memakainya |
| `config_profile` | selalu | (Opsional) repo profil eksternal `https://github.com/USER/REPO[@branch_or_tag][:subdir]`. Lihat `CONFIG-PROFILE.md` |
| `extra_packages` | selalu | Tambah/hapus paket: `nama`, `-nama`, `nama:m`. Melengkapi `packages.txt` |
| `extra_sources` | selalu | `feed NAMA URL [branch]` / `pkg NAMA URL [branch]`, dipisah `;`. Melengkapi `sources.txt` |
| `extra_config` | selalu | Baris `.config` OpenWrt mentah, dipisah `;` (lanjut) |
| `uci_defaults_inline` | selalu | Perintah shell sekali jalan saat boot pertama. Skrip panjang: `config/openwrt/files/etc/uci-defaults/` |
| `openwrt_ip` | selalu | IP LAN bawaan (divalidasi) |
| `rootfs_reuse` | selalu | `auto` pakai ulang rootfs identik dari Release `rootfs_cache`; `rebuild` paksa bangun ulang |
| `kernel_mode` | selalu | `compile` bangun kernel sekarang; `release` pakai Release `kernel_<usage>` repo ini; `ophub` kernel resmi |
| `openwrt_kernel` | selalu | Seri kernel (mis. `6.12.y_6.18.y`). Board yang tak mendukung seri itu dilewati |
| `kernel_usage` | selalu | Keluarga tag (`stable`/`flippy`/`beta`) untuk Release kernel |
| `kernel_modules_extra` | `compile` | Modul eksternal (lihat `EXTERNAL-MODULES.md`) |
| `kernel_modules_remove` | `compile` | Modul bawaan yang dihapus |
| `kernel_config_extra` | `compile` | Ubah `.config` kernel |
| `module_failure` | `compile` | `stop` (job gagal; ccache tetap disimpan) / `skip` (modul bermasalah dilewati, kernel tetap jadi) |
| `kernel_publish` | `compile` | Unggah kernel ke Release `kernel_<usage>` |
| `openwrt_size` | selalu | Ukuran partisi MiB: rootfs (>= 1024, mis. `2048`) atau `boot/rootfs` (mis. `512/2048`, boot >= 256). Kosong = default OPHUB |
| `kernel_source`, `kernel_toolchain` | `compile` | Lanjutan; biarkan default |

### Aturan bentrok (dicek otomatis di awal, gagal dalam detik)

- `kernel_mode` bukan `compile` **dan** salah satu dari `kernel_modules_extra`, `kernel_modules_remove`,
  `kernel_config_extra`, `module_failure=skip`, `kernel_source`/`kernel_toolchain` (bukan default) terisi -> **error**
  (opsi itu tidak akan berlaku). `signature` tidak termasuk: ia tetap dipakai untuk banner image.
- `kernel_mode=release` tetapi Release `kernel_<usage>` belum ada / tidak berisi seri yang diminta -> **error**.
- `openwrt_release=custom` tanpa `openwrt_custom_ref` -> **error**; sebaliknya -> warning. Tag/branch di bawah `25.12` -> **error**.
- `openwrt_ip`, `openwrt_size`, `signature`, `config_profile`, `openwrt_kernel` salah format -> **error**.
- `openwrt_board` berisi board vendor (rk3588, rk35xx, ...) saat `compile`/`release` -> board itu dilewati
  (info di ringkasan); bila tidak ada board tersisa -> **error** (gunakan `kernel_mode=ophub`).
- Ringkasan "input yang dipakai / diabaikan" muncul di halaman run (*Job summary*).

## B. Workflow "Compile kernel (custom)"

| Input | Keterangan |
|---|---|
| `check_only` | Dry-run: validasi input, sumber modul, patch, analisis Makefile modul, config kernel; lalu berhenti |
| `kernel_version` | Seri kernel (`all` = satu job per seri) |
| `kernel_usage` | Tag Release tujuan `kernel_<usage>` |
| `upload_release` | Unggah ke Release repo ini (selain artifact) |
| `signature` | Signature kernel **tanpa** awalan `-` (sama seperti di workflow image) |
| `config_profile` | Profil eksternal; hanya folder `kernel/` yang berpengaruh. Lihat `CONFIG-PROFILE.md` |
| `kernel_modules_extra`, `kernel_modules_remove`, `kernel_config_extra`, `module_failure` | Kustomisasi, sama seperti di atas |
| `kernel_source`, `kernel_toolchain`, `kernel_package`, `config_flavor`, `docker_image`, `kernel_auto`, `delete_source`, `ccache_clear` | `[LANJUT]`, diwarisi dari workflow OPHUB |

`kernel_package=dtbs` tidak membangun modul: modul eksternal/penghapusan diabaikan (warning).

## C. Resep run umum

| Tujuan | Atur |
|---|---|
| Uji tanpa membuang menit | `check_only=true` (semua input lain seperti rencana build sebenarnya) |
| Satu board, kernel resmi | `openwrt_board=s905x3`, `kernel_mode=ophub` |
| Satu board, kernel kustom | `openwrt_board=s905x3`, `kernel_mode=compile`, `openwrt_kernel=6.12.y`, `signature=nama` |
| Varian dari repo profil | `config_profile=https://github.com/me/profil@main:s905x3` (coba dulu dengan `check_only=true`) |
| Ganti board saja (rootfs sama) | ubah `openwrt_board`; rootfs dipakai ulang otomatis |
| Semua board untuk komunitas | `openwrt_board=all` (banyak job; di repo privat cepat menghabiskan menit gratis) |
| Hanya kernel + modul | workflow *Compile kernel (custom)*, lalu image dengan `kernel_mode=release` |
| Mencoba modul baru tanpa risiko | *Compile kernel (custom)*, satu seri, `module_failure=skip`; baca tabel *Modul kernel eksternal* di Job summary |
| Mengulang run yang gagal di akhir | jalankan ulang workflow yang sama; ccache yang tersimpan mempercepat compile |

## D. Judul dan deskripsi run

- **Judul run** (`run-name`) memuat versi OpenWrt, board, kernel, dan signature; `[CEK]` di depan untuk `check_only`,
  `+profil` di belakang bila `config_profile` diisi. Contoh: `OpenWrt latest-stable · s905x3 · compile 6.12.y · -nama · +profil`.
  *Compile kernel*: `Kernel 6.18.y · -nama · kernel_stable`.
  Judul dihitung GitHub **saat tombol Run ditekan** dan hanya bisa membaca input, jadi nilai hasil hitung seperti
  sidik jari rootfs tidak bisa ada di judul.
- **Deskripsi run** ada di halaman run: *Job summary* job `prepare` / `setup` (tabel ringkas + isi `extra_*`,
  `kernel_modules_extra`, `kernel_modules_remove`, `kernel_config_extra`, `uci_defaults_inline`, commit dan isi
  config profile; input yang kosong hanya disebut dalam satu baris) dan anotasi **Rencana run** di bagian atas halaman,
  berisi OpenWrt, jumlah board, signature, dan sidik jari rootfs (dipakai ulang / dibangun). Sidik jari rootfs juga ada di
  nama job `package-*` dan di catatan Release.
