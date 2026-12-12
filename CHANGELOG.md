# Changelog

Format versi mengikuti [Semantic Versioning (SemVer)](https://semver.org/): `MAJOR.MINOR.PATCH`
- **MAJOR** (`X.0.0`): perubahan arsitektur besar atau breaking change pada struktur config/workflow.
- **MINOR** (`1.X.0`): penambahan fitur baru, dukungan workflow baru, atau peningkatan kompatibilitas tanpa mematahkan config lama.
- **PATCH** (`1.0.X`): perbaikan bug, penyesuaian minor skrip/dokumentasi, atau perbaikan kegagalan build.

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
