# OpenWrt Stable × OPHUB Builder

Bangun **image OpenWrt versi stable resmi** (mis. `v25.12.6`, old-stable `v24.10.8`, dst.) untuk STB/board
Amlogic · Rockchip · Allwinner dengan rantai build **OPHUB**, **tanpa memodifikasi fork OPHUB**. Repo ini hanya
berisi workflow, skrip, dan file konfigurasi; semua kode OPHUB dipanggil langsung:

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

## Dua workflow

- **Build OpenWrt stable system image**: rootfs OpenWrt stable + kernel (kustom / dari Release / resmi OPHUB) →
  image per board. Rootfs identik dipakai ulang otomatis.
- **Compile kernel (custom)**: hanya compile kernel OPHUB dengan signature, modul eksternal, penghapusan modul,
  dan perubahan config kernel.

Setiap input diberi tag kategori `[DASAR] [ROOTFS] [KERNEL] [KUSTOM-KERNEL] [IMAGE] [LANJUT]`; arti, kapan
berlaku, dan aturan bentrok ada di **`docs/INPUTS.md`**.

## Dokumentasi

| Berkas | Isi |
|---|---|
| `docs/INPUTS.md` | referensi semua input, aturan bentrok, resep run umum |
| `docs/EXTERNAL-MODULES.md` | modul kernel eksternal, patch + syarat versi, `module_failure`, katalog contoh (OAF, AmneziaWG, RTL8189FS, r8125, Wi-Fi USB Realtek) |
| `docs/HOW-IT-WORKS.md` | alur job, Release yang dibuat, pakai ulang rootfs, mode cek saja, pencatatan commit OPHUB |
| `docs/boards.txt` | daftar board dan tag kernelnya (dibuat otomatis) |

## Kustomisasi permanen (`config/`)

```
config/
├─ openwrt/   seed.config · packages.txt · sources.txt · diy-part1.sh · diy-part2.sh · files/ (uci-defaults, dll.)
├─ image-files/   overlay ke image saat packaging (etc/modules.d, modprobe.d, firmware ...)
└─ kernel/        modules.txt · modules-remove.txt · config.fragment · patches/ (patch SOURCE KERNEL) · external/
```

Tentang file config OpenWrt: config snapshot OPHUB tidak dipakai. `scripts/openwrt_config.py` menyusun `.config`
minimal (target armsr/armv8, rootfs tar.gz, paket pilihan) lalu `make defconfig` melengkapi dependensinya untuk
versi yang dipilih. Paket yang tidak ada di versi itu dilaporkan sebagai warning (di ringkasan run).

## Sinkronisasi dengan commit OPHUB terbaru

```bash
python3 tools/sync_ophub.py --out .                      # ambil OPHUB terbaru dari GitHub, perbarui file generated
python3 tools/sync_ophub.py --out . --check              # exit 1 bila repo ketinggalan
python3 tools/sync_ophub.py --out . --dry-run            # lihat apa yang akan berubah
python3 tools/sync_ophub.py --out . --refresh-readme     # timpa README.md saja (file config tidak disentuh)
python3 tools/sync_ophub.py --out . --refresh-openwrt-versions   # perbarui dropdown versi OpenWrt
```

Hanya memakai Python 3 standard library dan bersifat idempoten. File **generated** (`.github/**`, `scripts/**`,
`docs/**`, `tools/**`) selalu diperbarui; file **milik Anda** (`config/**`, `README.md`, `.gitignore`) hanya dibuat
bila belum ada. Berkas usang dari versi lama dihapus (yang milik Anda hanya jika belum Anda ubah). Skrip memvalidasi
bahwa input action OPHUB yang dipakai masih ada dan berhenti dengan pesan jelas bila OPHUB berubah tak terduga.

## Batasan penting

- **Kernel kustom hanya untuk board bertag `stable`** (± 156 dari 188 board). Board vendor (`rk3588`, `rk35xx`,
  `s905x4`, ...) dilewati pada `compile`/`release`; gunakan `kernel_mode=ophub` untuk itu.
- Compile kernel butuh runner `ubuntu-26.04-arm`. Repo privat: 2 vCPU dan memakai menit paket; repo publik: 4 vCPU.
- Build OpenWrt dari source ± 1,5–3 jam (repo publik), 4–5 jam atau lebih (repo privat); batas 6 jam per job.
- Modul eksternal dan contoh di dokumentasi **belum diuji** pada kernel nyata; kode pihak ketiga perlu Anda periksa.
- Jangan taruh password/token di `config/`: ikut tersimpan di repo dan image.

## Struktur repo

```
.github/workflows/   build-openwrt-image.yml · compile-kernel.yml
.github/actions/     prepare-runner · kernel-build
scripts/             skrip bantu (validasi input, board, rootfs cache, build, kernel, repack ...) + ophub-upstream.env
config/              kustomisasi Anda
docs/                dokumentasi (+ boards.txt otomatis)
tools/sync_ophub.py  generator / sinkronisasi
```
