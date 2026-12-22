# Changelog

Format versi mengikuti [Semantic Versioning (SemVer)](https://semver.org/): `MAJOR.MINOR.PATCH`
- **MAJOR** (`X.0.0`): perubahan arsitektur besar atau breaking change pada struktur config/workflow.
- **MINOR** (`1.X.0`): penambahan fitur baru, dukungan workflow baru, atau peningkatan kompatibilitas tanpa mematahkan config lama.
- **PATCH** (`1.0.X`): perbaikan bug, penyesuaian minor skrip/dokumentasi, atau perbaikan kegagalan build.

## [2.0.0]
### Perubahan yang mematahkan (breaking)
- **Input `kernel_sign` dan `builder_name` dihapus** dari workflow *Build OpenWrt stable system image*; diganti satu input `signature` (kategori `[DASAR]`, **tanpa awalan `-`**, bawaan `custom`). Nilainya menjadi signature kernel (`-<signature>`, `uname -r` `6.12.x-<signature>`) **dan** nama pembuat pada banner image. Di workflow *Compile kernel (custom)* `kernel_sign` juga diganti `signature`. Pemanggilan `workflow_dispatch` lewat API/CLI yang masih mengirim input lama ditolak GitHub; ganti `kernel_sign=-nama` dengan `signature=nama`. Jumlah input workflow image tetap 23 (batas 25).

### Ditambahkan
- **`config_profile`: profil konfigurasi dari repo Git eksternal** (`https://github.com/USER/REPO[@branch_or_tag][:subdir]`) di *Build OpenWrt* dan *Compile kernel*, tanpa menyentuh `config/` di repo ini. Struktur meniru `config/` (`profile.env`, `openwrt/`, `image-files/`, `kernel/`). `MODE=append` (bawaan): file teks digabung, folder di-merge, `diy-part*.sh` disimpan terpisah sebagai `diy-part*.extra.sh` dan dijalankan setelah skrip bawaan (aman dari `set -e` / `exit 0`); `MODE=replace`: file/folder profil menggantikan pasangannya. Skrip di `etc/uci-defaults/*` otomatis `+x`. Panduan: `docs/CONFIG-PROFILE.md`. Skrip baru `scripts/config_profile.py` (`fetch` / `apply`), format URL divalidasi di `scripts/check_inputs.py`.
- **Snapshot profil berupa artifact `config-profile` (retensi 1 hari)**: repo profil di-clone **sekali** di `prepare` / `setup`; semua job lain hanya mengunduh dan menerapkan artifact lewat composite action baru `apply-profile` (tidak ada `git clone` ulang), sehingga commit/force-push ke repo profil di tengah build tidak membuat job tidak konsisten. Di `prepare` profil diterapkan **sebelum** sidik jari rootfs dihitung; `diy-part*.extra.sh` ikut sidik jari. Artifact dihapus langsung saat build sukses (step di job `finalize` yang sudah ada; job `cleanup` baru di *Compile kernel*); bila gagal tersisa maksimal 1 hari untuk **Re-run failed jobs**.
- **Judul run (`run-name`) informatif** untuk kedua workflow: versi OpenWrt / seri kernel, board, kernel, signature, `[CEK]` untuk `check_only`, `+profil` bila ada profil. Catatan: `run-name` hanya bisa memakai konteks `github`/`inputs` dan dihitung saat run dibuat, jadi sidik jari rootfs tidak bisa masuk judul; ia tampil di nama job `package-*`, anotasi, *Job summary*, dan catatan Release.
- **Deskripsi run** (`scripts/run_summary.py`): *Job summary* + anotasi berisi OpenWrt, board, kernel, signature, sidik jari rootfs (dipakai ulang / dibangun), isi `extra_*`, `uci_defaults_inline`, `kernel_modules_extra`, `kernel_modules_remove`, `kernel_config_extra`, serta commit/mode/isi config profile; input kosong hanya disebut dalam satu baris.
- **Workflow `delete-older-releases-workflows.yml`** (`ophub/delete-releases-workflows@main`): membersihkan Release/Tag lama dan riwayat workflow runs lama (*Build OpenWrt*, *Compile kernel*, *CI*). `releases_keep_keyword` bawaan `rootfs_cache/kernel_` melindungi cache rootfs dan kernel kustom. Berjalan tiap Minggu 03:00 UTC (nilai bawaan) dan manual.
- **Tes baru** (`tests/test_config_profile.py`, tambahan di `tests/test_openwrt_tools.py`): parser URL, `fetch`/`apply` dengan repo Git lokal (append, replace, ref, subdir, force-push setelah snapshot, symlink, CRLF), sidik jari, validasi input, urutan `diy-part*`, struktur workflow, dan regresi untuk setiap perbaikan di bawah.

### Diperbaiki
- **`make -j1` yang berhasil tetap dianggap gagal (`scripts/openwrt-build.sh`, stage `compile`)**: kode keluar build paralel yang gagal tidak di-reset sebelum ulangan `make -j1 V=s`, sehingga ulangan yang **sukses** tetap mengembalikan gagal dan rootfs berjam-jam terbuang. 
- **Nilai berawalan `-` memecahkan argparse**: `extra_packages=-ppp`, `extra_config=-CONFIG_X`, `kernel_config_extra=-CONFIG_X` (cara hapus yang didokumentasikan) berhenti dengan `expected one argument`. Semua pemanggilan memakai bentuk `--opsi="${NILAI}"` (`openwrt-build.sh`, `kernel_prepare.sh`, `kernel_post.sh`, workflow).
- **Upload ke Release menimpa metadata (`allow_updates: true`)**: `ophub/upload-to-releases` mengirim ulang `body` kosong dan `prerelease=false`, sehingga catatan Release terhapus dan `rootfs_cache` berubah dari prerelease menjadi rilis biasa. Sekarang `allow_updates: false` (Release dibuat di `prepare`); `prepare` juga memulihkan catatan + flag prerelease `rootfs_cache` yang sudah terlanjur berubah.
- **`openwrt_size` lolos validasi tetapi gagal berjam-jam kemudian**: `remake` mensyaratkan rootfs >= 1024 MiB dan menerima `boot/rootfs`. `check_inputs.py` kini memvalidasi sama persis (`512` ditolak di detik pertama, `512/2048` diterima).
- **Branch OpenWrt bergeser antara `prepare` dan `rootfs`**: sidik jari memuat commit lama sementara rootfs membangun commit baru. `rootfs` kini checkout commit yang sama dengan sidik jari (`OWRT_SHA`).
- **Sidik jari rootfs gagal pada symlink (`scripts/rootfs_cache.py`)**: `files/` berisi symlink yang targetnya tidak ada di runner (mis. `etc/localtime`) membuat `os.stat` error; target symlink kini ikut di-hash (symlink folder juga).
- **Artifact bentrok saat re-run**: unggahan artifact `kernel-<seri>`, `ext-module-logs-<seri>` memakai `overwrite: true` agar **Re-run failed jobs** tidak gagal karena nama artifact sudah ada.
- **Manifest modul usang di Release `kernel_<usage>`**: build baru tanpa modul eksternal untuk versi yang sama tidak menghapus `<versi>.ext-modules.txt` lama; kini dihapus.
- **`cat artifacts/kernel/*.ext-modules.txt` tanpa berkas** (dengan `nullglob`) membaca stdin; diganti perulangan.
- **Release ditandai "latest" walau tanpa image**: `--latest` hanya bila Release berisi `*.img.gz` (update online luci-app-amlogic mengikuti Release terbaru).
- **`feed` ganda di `sources.txt` / `extra_sources`**: definisi pertama menang sedangkan entri lain (paket, modul, config) definisi terakhir menang. Kini konsisten (terakhir menang) sehingga profil `append` dapat menimpa feed bawaan.

### Diubah
- **Pengerasan**: job `rootfs` (yang menjalankan `diy-part*.sh`, bisa dari profil) tidak lagi menerima `GH_TOKEN` pada level job (hanya pada step yang memanggil `gh`) dan checkout memakai `persist-credentials: false`.
- Nama job `package-*` memuat sidik jari rootfs; step "Build plan" diganti `scripts/run_summary.py`.
- Generator: token `ACTION_*` baru dipakai `apply-profile`; `BUILDER_VERSION` 2.0.0; file generated baru `.github/actions/apply-profile/action.yml`, `.github/workflows/delete-older-releases-workflows.yml`, `scripts/config_profile.py`, `scripts/run_summary.py`, `docs/CONFIG-PROFILE.md`, `tests/test_config_profile.py`.
- Docs: `INPUTS.md` (input baru, aturan bentrok, judul & deskripsi run), `HOW-IT-WORKS.md`, `EXTERNAL-MODULES.md`, `CONFIG-PROFILE.md` (baru), README.

## [1.1.0]
### Diperbaiki
- **Modul Realtek `rtl8189fs`: `build failed (rc=0, 0 .ko produced)` (`scripts/kernel_modules_build.sh`, `config/kernel/modules.txt`)**: Makefile driver hanya mengisi `CONFIG_RTL8189FS` di cabang yang tidak dijalankan kbuild (`make -C <kernel> M=...`), sehingga kbuild "sukses" tanpa membangun apa pun (hanya `MODPOST`). Builder kini mendeteksi `obj-$(CONFIG_X)` dan menambahkan `CONFIG_X=m` otomatis; bila kbuild tetap tanpa `.ko`, Makefile proyek dijalankan (fallback native). Baris `rtl8189fs` di `modules.txt` kini memuat `CONFIG_RTL8189FS=m` eksplisit.
- **Job rootfs gagal setelah ±2,5 jam karena `kmod-amneziawg` (`config/openwrt/packages.txt`)**: paket `kmod-*` di rootfs dikompilasi untuk kernel OpenWrt stok yang dibuang `remake`, dan versi di feed gagal (`send.c: no previous prototype ... [-Werror=missing-prototypes]`). `kmod-amneziawg` dihapus dari `packages.txt` (tidak dibutuhkan paket lain; modul asli dibangun lewat `modules.txt`).
- **Hasil compile hilang saat job gagal (`kernel-build`, `build-openwrt-image.yml`)**: `actions/cache` tidak menyimpan cache bila job gagal, sehingga kegagalan di akhir (modul eksternal / paket rootfs) mengulang 2-3 jam dari nol. ccache kini dipulihkan dan disimpan terpisah dengan `if: always()` (kunci bergulir per run, entri lama dipangkas).
- **Template `config/**` di `tools/sync_ophub.py` rusak**: semua tanda `#` komentar hilang (mis. `CONFIG_TARGET_armsr=y CONFIG_TARGET_armsr_armv8=y` jadi satu baris), sehingga repo baru hasil generator tidak dapat dibangun. Template dipulihkan dari file `config/` yang benar.
- **Dokumentasi rusak**: blok kode tak tertutup di `README.md` (seluruh sisa halaman tampil sebagai kode) dan blok kode/diagram hilang di `docs/*.md`; semuanya ditulis ulang dengan format benar.
- **`scripts/kernel_post.sh`**: kode keluar build modul kini ditangkap (ringkasan kegagalan selalu ditulis sebelum job gagal); pembacaan versi dari `.config` dibuat benar-benar *best effort* (`|| true`) sesuai komentarnya.

### Ditambahkan
- **Analisis statis Makefile modul** (`scripts/kernel_ext.py`: `scan_kbuild`, `kbuild_hints`, subperintah `hints`): preflight menolak dalam detik folder yang tidak membangun modul (mis. `subdir` salah, dengan saran subdir) dan melaporkan `CONFIG_X=m` otomatis, sebelum compile kernel berjam-jam.
- **Diagnosis kegagalan modul**: saran spesifik (subdir, `CONFIG_X=m`, `@native`, `-Werror`, API kernel, modpost), `results.txt`, log + hint per modul, tabel *Modul kernel eksternal* di Job summary, dan artifact `ext-module-logs-<seri>`.
- **Diagnosis kegagalan rootfs** (`scripts/openwrt_diag.py`, stage `compile`/`diagnose` di `scripts/openwrt-build.sh`): paket yang gagal, error compiler pertama, dan saran di Job summary.
- **Audit `kmod-*` pihak ketiga** (`openwrt_config.py audit-kmod`, dijalankan saat `defconfig`, juga pada `check_only`): peringatan dini untuk `kmod-*` yang diminta eksplisit tetapi tidak dibutuhkan paket lain.
- **Tes dan CI**: `tests/` (kbuild mini yang mereproduksi jebakan `rc=0, 0 .ko`, diagnosis log OpenWrt, audit kmod; `python3 -m unittest discover -s tests`) dan workflow `ci.yml`.

### Diubah
- Izin `actions: write` pada job kernel/rootfs (untuk memangkas cache lama); tanpa izin ini langkah pemangkasan hanya memberi peringatan.
- Generator: token baru `ACTION_CACHE_RESTORE` / `ACTION_CACHE_SAVE` (diturunkan dari `actions/cache@vX`), `BUILDER_VERSION` 1.1.0, file generated baru `tests/**`, `scripts/openwrt_diag.py`, `.github/workflows/ci.yml`.
- Docs: `EXTERNAL-MODULES.md` (cara modul dibangun, pemecahan masalah, contoh yang diperbarui), `HOW-IT-WORKS.md` (ketahanan terhadap kegagalan, pengujian), `INPUTS.md`, README.

## [1.0.0]
### Diperbaiki
- **External kernel module (`scripts/kernel_repack.py`)**: memindahkan `.ko` eksternal dari `extra/` ke `kernel/extra/` di dalam arsip `modules-<kname>.tar.gz` agar lolos validasi `remake` OPHUB (`grep "^d" | wc -l == 1`) dan otomatis di-symlink oleh OPHUB ke `/lib/modules/<kname>/`.
- **Build `@native` (`scripts/kernel_modules_build.sh`)**: menjalankan `make` di dalam subshell `cd` agar variabel `$(PWD)` pada Makefile eksternal (mis. `amneziawg`) menunjuk ke direktori modul, bukan direktori kerja container.
- **Pembersihan pra-kompilasi (`scripts/kernel_modules_build.sh`)**: menghapus sisa artefak build bawaan repo driver (`.o`, `.ko`, `.mod`, `.*.cmd`, dll.) sebelum `make` agar seluruh source dikompilasi ulang terhadap kernel saat ini.
- **Toolchain & log modul eksternal**: menambah `/usr/sbin:/sbin` ke `PATH` untuk `modinfo`, deteksi otomatis `ccache` & `clang`/`gcc`, serta menampilkan 35 baris terakhir `build.log` saat modul gagal dikompilasi.
- **Upload Release & autoload `kernel_mode=release`**: mengubah kondisi upload menjadi `success()`, ikut mengunggah `*.ext-modules.txt` ke Release `kernel_<usage>`, dan membangkitkan `/etc/modules.d/80-ext-*` saat packaging mode `release`.
- **Modul `oaf`**: menambah `KCFLAGS=-Wno-error` pada `config/kernel/modules.txt` untuk mencegah error `-Werror=missing-prototypes` pada GCC 14/15.

### Diubah
- **Khusus OpenWrt 25.12+ (`apk`)**: menghapus `old-stable`, `v24.10.x`, `v23.05.x`, dan `opkg`; memvalidasi `CONFIG_USE_APK=y` serta mengganti `luci-app-apk`/`luci-app-opkg` menjadi `luci-app-package-manager`.
- **Menghapus sisa `recipes`**: seluruh modul eksternal dikelola lewat `config/kernel/modules.txt` / `kernel_modules_extra`.
- **Optimasi GitHub Actions Gratis**: mengarahkan folder `artifacts`, `kernel-stage`, dan `image-files` di job `package` ke `/builder` agar partisi `/` tidak kehabisan ruang; meringkas log `make` OpenWrt (`make -jN || make -j1 V=s`) dan menambah `timeout-minutes: 350` pada job kernel.
- **Versioning**: menambah file `VERSION` dan `CHANGELOG.md` mulai dari `1.0.0`.
