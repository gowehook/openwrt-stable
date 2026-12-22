# OpenWrt Stable × OPHUB Builder

Bangun **image OpenWrt versi stable resmi 25.12+ berbasis `apk`** (`latest-stable`, `v25.12.6`, `openwrt-25.12`) — **Builder v2.0.0** untuk STB/board Amlogic · Rockchip · Allwinner dengan rantai build **OPHUB**, **tanpa memodifikasi fork OPHUB**. Repo ini hanya berisi workflow, skrip, dan file konfigurasi; semua kode OPHUB dipanggil langsung:

| Komponen OPHUB | Dipakai sebagai |
|---|---|
| `ophub/amlogic-s9xxx-openwrt@main` | packaging rootfs menjadi image per board (`remake`) |
| `ophub/amlogic-s9xxx-armbian@main` | compile kernel (container Docker Armbian) |
| `ophub/upload-to-releases@main` | upload ke GitHub Releases |
| `ophub/luci-app-amlogic` | menu install / update OpenWrt & kernel di STB |

Repo ini **dihasilkan dan disinkronkan** oleh `tools/sync_ophub.py`. Kustomisasi Anda taruh di `config/`.

## Mulai cepat

1. Buat repo GitHub dan upload isi folder ini (publik disarankan: runner lebih kuat dan gratis).
2. *Settings → Actions → General → Workflow permissions* → **Read and write permissions**.
3. Tab **Actions** → pilih workflow → **Run workflow**. Untuk percobaan pertama centang **`check_only`**
   (validasi tanpa compile), lalu jalankan sungguhan dengan satu board (mis. `openwrt_board=s905x3`).

Hasil: image `*.img.gz` di **Releases** (`OpenWrt_openwrt_<seri>_<YYYY.MM>`); kernel kustom di `kernel_<usage>`;
cache rootfs di `rootfs_cache`.

## Workflow

- **Build OpenWrt stable system image**: rootfs OpenWrt stable (25.12+ / `apk`) + kernel → image per board.
  Tiga sumber kernel (`kernel_mode`): **`compile`** (dibangun pada run ini, bisa dengan modul eksternal),
  **`release`** (kernel dari Release repo ini), **`ophub`** (kernel resmi OPHUB). Rootfs identik dipakai ulang otomatis.
- **Compile kernel (custom)**: hanya compile kernel OPHUB dengan signature, modul eksternal, penghapusan modul,
  dan perubahan config kernel.
- **Delete older Releases and workflow runs**: pembersihan berkala Release/Tag dan riwayat run lama
  (`ophub/delete-releases-workflows`); Release `rootfs_cache` dan `kernel_` dilindungi. Tiap Minggu atau manual.
- **CI (tes dan pemeriksaan statis)**: ±1 menit, berjalan otomatis saat skrip/tes berubah (lihat *Pengujian lokal*).

Setiap input diberi tag kategori `[DASAR] [ROOTFS] [KERNEL] [KUSTOM-KERNEL] [IMAGE] [LANJUT]`; arti, kapan
berlaku, dan aturan bentrok ada di **`docs/INPUTS.md`**.

**Satu signature** (`signature`, tanpa awalan `-`) menamai kernel (`uname -r` = `6.12.x-<signature>`) sekaligus banner
image. **Config profile** (`config_profile`): satu URL repo Git (`https://github.com/USER/REPO[@branch_or_tag][:subdir]`)
berisi kustomisasi yang meniru folder `config/`, tanpa menyentuh file default di repo ini (`docs/CONFIG-PROFILE.md`).
Judul tiap run memuat versi, board, kernel, dan signature; deskripsi lengkap (isi `extra_*`, profil, sidik jari rootfs)
ada di *Job summary* dan anotasi halaman run.

## Dokumentasi

| Berkas | Isi |
|---|---|
| `docs/INPUTS.md` | referensi semua input, aturan bentrok, resep run umum, judul & deskripsi run |
| `docs/CONFIG-PROFILE.md` | `config_profile`: format URL, struktur repo profil, `MODE=append`/`replace`, snapshot artifact, keamanan |
| `docs/EXTERNAL-MODULES.md` | modul kernel eksternal, cara modul dibangun, patch + syarat versi, `module_failure`, pemecahan masalah, katalog contoh (OAF, AmneziaWG, RTL8189FS, r8125, Wi-Fi USB Realtek) |
| `docs/HOW-IT-WORKS.md` | alur job, config profile, Release yang dibuat, pakai ulang rootfs, pembersihan berkala, ketahanan terhadap kegagalan, mode cek saja, pencatatan commit OPHUB |
| `docs/boards.txt` | daftar board dan tag kernelnya (dibuat otomatis) |

## Kustomisasi permanen (`config/`)

```text
config/
├─ openwrt/       seed.config · packages.txt · sources.txt · diy-part1.sh · diy-part2.sh
│                 files/ (uci-defaults, dll.)
├─ image-files/   overlay ke image saat packaging (etc/modules.d, modprobe.d, firmware ...)
└─ kernel/        modules.txt · modules-remove.txt · config.fragment
                  patches/ (patch SOURCE KERNEL) · external/ (source modul lokal)
```

Kustomisasi yang sama bisa datang dari repo lain lewat input `config_profile` (lihat `docs/CONFIG-PROFILE.md`).

Tentang file config OpenWrt: config snapshot OPHUB tidak dipakai. `scripts/openwrt_config.py` menyusun `.config`
minimal (target armsr/armv8, rootfs tar.gz, paket pilihan) lalu `make defconfig` melengkapi dependensinya untuk
versi yang dipilih (dan memverifikasi `CONFIG_USE_APK=y`). Paket yang tidak ada di versi itu dilaporkan sebagai
warning (di ringkasan run).

## Pemecahan masalah singkat

| Yang terlihat | Artinya | Tindakan |
|---|---|---|
| `build failed (rc=0, 0 .ko produced)` pada modul eksternal | Makefile driver tidak mendeklarasikan modul untuk kbuild (khas driver Realtek) | Builder kini menambah `CONFIG_<CHIP>=m` otomatis dan mencoba Makefile proyek; tulis juga eksplisit di `make_args` (contoh: `config/kernel/modules.txt`) |
| `ERROR: package/feeds/.../kmod-xxx failed to build` pada job rootfs | `kmod-*` pihak ketiga dikompilasi untuk kernel OpenWrt stok yang dibuang `remake` | Hapus `kmod-xxx` dari `config/openwrt/packages.txt` bila tidak dibutuhkan paket lain (peringatan `audit-kmod` muncul lebih awal) |
| Job gagal setelah berjam-jam | Kegagalan di tahap akhir | Perbaiki, jalankan ulang: ccache disimpan walau job gagal, jadi compile ulang jauh lebih cepat. Baca *Job summary* |

Rincian dan tabel gejala lengkap: `docs/EXTERNAL-MODULES.md` bagian 8.

## Pengujian lokal

Skrip build punya tes unit yang berjalan dalam hitungan detik di Linux dengan `bash`, `make`, `gcc`, `ld`
(tanpa kernel dan tanpa GitHub Actions):

```bash
python3 -m unittest discover -s tests -v
```

Tes memakai "kbuild mini" yang meniru `make -C <kernel> M=<dir> modules` sehingga kasus seperti `rc=0, 0 .ko produced`
dapat direproduksi dan diverifikasi sebelum menjalankan build berjam-jam.

## Sinkronisasi dengan commit OPHUB terbaru

```bash
python3 tools/sync_ophub.py --out .                      # ambil OPHUB terbaru dari GitHub, perbarui file generated
python3 tools/sync_ophub.py --out . --check              # exit 1 bila repo ketinggalan
python3 tools/sync_ophub.py --out . --dry-run            # lihat apa yang akan berubah
python3 tools/sync_ophub.py --out . --refresh-readme     # timpa README.md saja (file config tidak disentuh)
python3 tools/sync_ophub.py --out . --refresh-openwrt-versions   # perbarui dropdown versi OpenWrt
```

Hanya memakai Python 3 standard library dan bersifat idempoten. File generated (`.github/**`, `scripts/**`,
`docs/**`, `tools/**`, `tests/**`) selalu diperbarui; file milik Anda (`config/**`, `README.md`, `.gitignore`,
`VERSION`, `CHANGELOG.md`) hanya dibuat bila belum ada. Berkas usang dari versi lama dihapus (yang milik Anda
hanya jika belum Anda ubah). Skrip memvalidasi bahwa input action OPHUB yang dipakai masih ada dan berhenti
dengan pesan jelas bila OPHUB berubah tak terduga.

> Perbaikan pada skrip/workflow harus dibuat di `tools/sync_ophub.py` (template `TEMPLATES`), bukan hanya di
> file hasilnya: sinkronisasi berikutnya menimpa file generated.

## Batasan penting

- Kernel kustom hanya untuk board bertag stable (± 156 dari 254 board). Board vendor (rk3588, rk35xx, s905x4, ...)
  dilewati pada compile/release; gunakan `kernel_mode=ophub` untuk itu.
- Khusus OpenWrt 25.12+ (apk): rilis lama berbasis opkg (24.10 ke bawah) ditolak oleh skrip validasi.
- Compile kernel butuh runner `ubuntu-26.04-arm`. Repo privat: 2 vCPU dan memakai menit paket; repo publik: 4 vCPU.
- Build OpenWrt dari source ± 1,5–3 jam (repo publik), 4–5 jam atau lebih (repo privat); batas 6 jam per job.
- Kuota cache Actions 10 GB per repo (ccache kernel per seri + OpenWrt); entri lama dipangkas otomatis.
- Modul eksternal dan contoh di dokumentasi perlu diuji sesuai seri kernel yang dipilih; kode pihak ketiga perlu
  Anda periksa.
- Jangan taruh password/token di `config/`: ikut tersimpan di repo dan image.

## Versioning (SemVer)

Versi builder dicatat pada file `VERSION` (2.0.0) dan riwayat perubahannya pada `CHANGELOG.md`:

- Naik PATCH (`2.0.x`) untuk perbaikan bug / penyesuaian skrip kecil.
- Naik MINOR (`2.x.0`) untuk penambahan fitur baru atau perubahan workflow yang kompatibel.
- Naik MAJOR (`x.0.0`) untuk perubahan arsitektur / breaking change (termasuk input workflow yang dihapus/diganti).

## Struktur repo

```text
.github/workflows/   build-openwrt-image.yml · compile-kernel.yml · delete-older-releases-workflows.yml · ci.yml
.github/actions/     prepare-runner · kernel-build · apply-profile
scripts/             skrip bantu (validasi input, config profile, board, rootfs cache, build, kernel, modul, diagnosis, repack, ringkasan run ...)
tests/               tes unit (kbuild mini, diagnosis log, audit kmod, config profile, struktur workflow)
config/              kustomisasi Anda
docs/                dokumentasi (+ boards.txt otomatis)
tools/sync_ophub.py  generator / sinkronisasi (sumber kebenaran file generated)
VERSION              versi builder saat ini (SemVer)
CHANGELOG.md         catatan perubahan tiap versi
```
