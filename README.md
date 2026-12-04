# OpenWrt Stable × OPHUB Builder

Bangun **image OpenWrt versi stable resmi** (mis. `v25.12.6`, old-stable `v24.10.8`, dst.) untuk STB/board
Amlogic · Rockchip · Allwinner memakai rantai build **OPHUB**, **tanpa memodifikasi fork OPHUB**.
Repo ini hanya berisi workflow + skrip + file konfigurasi; semua kode OPHUB dipanggil langsung:

| Komponen OPHUB | Dipakai sebagai |
|---|---|
| `ophub/amlogic-s9xxx-openwrt@main` | packaging rootfs → image per board (`remake`) |
| `ophub/amlogic-s9xxx-armbian@main` | compile kernel (container Docker Armbian) |
| `ophub/upload-to-releases@main` | upload ke GitHub Releases |
| `ophub/luci-app-amlogic` | menu install / update OpenWrt & kernel di STB |

> Repo ini **dihasilkan & disinkronkan** oleh `tools/sync_ophub.py` (lihat bagian *Sinkronisasi*).
> Kustomisasi Anda taruh di folder `config/` — file di sana tidak pernah ditimpa oleh sinkronisasi.

---

## 1. Mulai cepat

1. Buat repo GitHub (publik disarankan — runner ARM & release gratis, dan update online di STB butuh repo publik),
   upload isi folder ini.
2. *Settings → Actions → General → Workflow permissions* → **Read and write permissions**.
3. Tab **Actions** → pilih workflow → **Run workflow** → isi opsi → jalankan.

Hasil: image `*.img.gz` per board di **Releases** (`OpenWrt_openwrt_openwrt-25.12_save_YYYY.MM`),
beserta `rootfs.tar.gz`, `config`, dan `packages.manifest` (daftar paket yang benar-benar masuk).
Kernel kustom (jika `kernel_publish`) di Release `kernel_stable` / `kernel_flippy` / `kernel_beta`.

---

## 2. Dua workflow

### A. `Build OpenWrt stable system image` (`build-openwrt-image.yml`)
`prepare → kernel (opsional) → rootfs → package (per kelompok board) → finalize`

| Input | Fungsi |
|---|---|
| `openwrt_release` | `latest-stable`, `old-stable` (otomatis dicari dari tag resmi), tag tertentu (`v25.12.6`), branch (`openwrt-25.12`), atau `custom` |
| `openwrt_custom_ref` | tag/branch bebas bila `custom` (mis. `v23.05.6`) |
| `openwrt_board` | `all` · `amlogic`/`rockchip`/`allwinner` · `first50` · `range0_30` · atau daftar nama `s905x3,h68k` (lihat `docs/boards.txt`) |
| `kernel_mode` | `compile` = compile kernel kustom sekarang · `release` = pakai kernel dari Release repo ini · `ophub` = kernel resmi `ophub/kernel` |
| `openwrt_kernel` | seri kernel, mis. `6.12.y_6.18.y` |
| `kernel_sign` | **signature/nama kernel**, mis. `-nama` → `uname -r` = `6.12.58-nama` |
| `kernel_usage` | keluarga tag kernel: `stable` / `flippy` / `beta` |
| `kernel_modules_extra` | modul kernel **eksternal**: `nama\|git-url\|ref\|subdir\|make-args\|autoload\|patches\|kernel` dipisah `;` (patch + syarat versi: lihat `docs/EXTERNAL-MODULES.md`) |
| `recipes` | paket fitur dari `config/recipes/*.conf` (modul + patch + paket + sumber), mis. `oaf,rtl8189fs` |
| `kernel_modules_remove` | modul bawaan kernel yang **dihapus** (nama atau glob) |
| `kernel_config_extra` | ubah `.config` kernel: `CONFIG_FOO=m; -CONFIG_BAR` |
| `kernel_publish` | publikasikan kernel ke Release `kernel_<usage>` (untuk update kernel online) |
| `extra_packages` | tambah/hapus paket: `luci-app-statistics collectd -ppp` |
| `extra_sources` | feed/repo pihak ketiga: `feed nama url [branch]` · `pkg nama url [branch]` |
| `extra_config` | baris `.config` OpenWrt mentah, mis. `CONFIG_LUCI_LANG_zh_Hans=y` |
| `uci_defaults_inline` | perintah shell yang dijalankan sekali saat boot pertama |
| `openwrt_ip`, `openwrt_size`, `use_ccache`, `openwrt_storage`, `builder_name` | seperti workflow OPHUB asli |

### B. `Compile kernel (custom)` (`compile-kernel.yml`)
Hanya compile kernel. Semua pilihan versi/toolchain/docker image **diambil dari workflow OPHUB**
(`kernel_source`, `kernel_version`, `kernel_package`, `kernel_toolchain`, `docker_image`, `ccache_clear`…),
ditambah: `kernel_sign`, `kernel_usage`, `kernel_modules_extra`, `kernel_modules_remove`, `kernel_config_extra`,
`config_flavor`, `use_patches`, `upload_release`. Hasil: artifact workflow + Release `kernel_<usage>`.

---

## 3. Kustomisasi permanen (`config/`)

```
config/
├─ openwrt/
│  ├─ seed.config        config minimal (target armsr/armv8 + rootfs tar.gz)
│  ├─ packages.txt       daftar paket default  (sintaks: pkg · pkg:m · -pkg)
│  ├─ sources.txt        feed / repo paket pihak ketiga
│  ├─ diy-part1.sh       hook sebelum feeds update
│  ├─ diy-part2.sh       hook setelah feeds install, sebelum defconfig
│  └─ files/             overlay ke rootfs OpenWrt (etc/uci-defaults/* dsb.)
├─ image-files/          overlay ke image saat packaging (etc/modules.d, modprobe.d, firmware…)
└─ kernel/
   ├─ modules.txt        modul kernel eksternal (tambah)
   ├─ modules-remove.txt modul bawaan kernel yang dihapus
   ├─ config.fragment    perubahan .config kernel
   ├─ patches/           patch untuk SOURCE KERNEL (*.patch)
   └─ external/          source modul eksternal milik sendiri
config/recipes/          bundel fitur (modul + patch + paket + sumber), aktif via input `recipes`
```

**Paket.** Edit `config/openwrt/packages.txt` atau isi input `extra_packages`. `-paket` menghapus paket
(termasuk paket bawaan OpenWrt), `paket:m` hanya meng-compile. Paket yang tidak ada di versi terpilih dibuang
`make defconfig` dan **dilaporkan sebagai warning** di log; `luci-app-amlogic` wajib ada (build gagal bila hilang).

**uci-defaults.** Taruh skrip di `config/openwrt/files/etc/uci-defaults/` (file `*.sample` tidak ikut),
atau pakai input `uci_defaults_inline`. Dijalankan sekali pada boot pertama.

**Modul kernel eksternal, patch, dan recipe** (untuk pengguna lanjut): baca `docs/EXTERNAL-MODULES.md`.
Ringkasnya: tiap modul punya kolom `patches` (patch untuk source modul, URL raw atau berkas di repo, dengan syarat
versi kernel seperti `>=6.12.101:`) dan kolom `kernel` (modul hanya dibangun untuk kernel yang cocok). Patch diuji
terhadap source modul *sebelum* compile kernel dimulai. Paket userspace TIDAK ditambahkan otomatis: Anda yang
memutuskannya lewat `extra_packages` / `extra_sources` atau sebuah recipe.

**Modul kernel eksternal.** Dibangun *setelah* kernel OPHUB selesai, dengan toolchain & source tree yang sama,
lalu dimasukkan ke `modules-<versi>.tar.gz` (`extra/<nama>/`), `depmod` dijalankan ulang, `sha256sums` dan paket
`.deb` diperbarui. Nama `.ko` otomatis ditulis ke `/etc/modules.d/80-ext-<nama>` di image (kecuali `autoload=no`).
Karena `remake` mengganti seluruh `/lib/modules` OpenWrt dengan modul kernel OPHUB, **inilah satu-satunya jalur**
agar modul tambahan benar-benar ikut. Driver yang bentrok dengan bawaan (mis. NIC r8125 vs r8169) → hapus modul
bawaan lewat `modules-remove.txt` dan/atau blacklist di `config/image-files/etc/modprobe.d/`.

---

## 4. Soal file config (make menuconfig)

Config snapshot OPHUB (`openwrt_main`) adalah `.config` penuh untuk snapshot; simbol & nama paketnya berubah antar
versi. Karena itu repo ini **tidak menyalinnya**. Perubahan minimum yang dibutuhkan ekosistem OPHUB hanyalah:

1. Target **armsr / armv8 / generic**, output `*-generic-rootfs.tar.gz` (EXT4/SquashFS/initramfs dimatikan:
   kernel & modul memang diganti kernel OPHUB saat packaging).
2. Paket yang dibutuhkan skrip OPHUB: `luci-app-amlogic` (+ `bash, blkid, block-mount, curl, dosfstools,
   e2fsprogs, fdisk, jq, losetup, lsblk, parted, perl(+perlbase-*), pv, uuidgen, btrfs-progs, f2fs-tools, xfs-*`).
3. Penyesuaian sumber (sama seperti `diy-part2.sh` OPHUB): IP default, hash password `password`,
   baris `DISTRIB_SOURCEREPO/CODE/BRANCH` di `/etc/openwrt_release`, dan `luci-app-amlogic` di `package/`.

`scripts/openwrt_config.py` menyusun `.config` minimal dari `seed.config` + `packages.txt` + input, lalu
`make defconfig` melengkapi dependensinya untuk versi yang dipilih. Untuk build bertag rilis (`vX.Y.Z`) versi
dan URL feed resmi ikut ditanam (`CONFIG_VERSION_NUMBER`/`VERSION_REPO`) sehingga `apk`/`opkg` mengarah ke
repo paket rilis tersebut.

---

## 5. Sinkronisasi dengan commit terbaru OPHUB

```bash
# dari root repo ini (otomatis mencari / mengunduh snapshot OPHUB terbaru dari GitHub)
python3 tools/sync_ophub.py --out .

# atau dari snapshot lokal (folder atau .zip)
python3 tools/sync_ophub.py --out . --openwrt ../amlogic-s9xxx-openwrt-main.zip \
                                    --armbian ../amlogic-s9xxx-armbian-main.zip

python3 tools/sync_ophub.py --out . --check      # exit 1 bila repo ketinggalan dari OPHUB
python3 tools/sync_ophub.py --out . --dry-run    # lihat apa yang akan berubah
python3 tools/sync_ophub.py --out . --refresh-openwrt-versions   # perbarui dropdown versi OpenWrt
```

Skrip hanya memakai **Python 3 standard library**, bersifat **idempoten** (tanpa perubahan upstream = tidak ada
file yang ditulis), dan:

- menyalin opsi/versi/toolchain/docker image, label runner, versi action, serta skrip *init* & *virtual disk*
  langsung dari workflow OPHUB;
- membaca konstanta (container, repo config kernel, hash password, URL `luci-app-amlogic`, tag default `stable`,
  daftar board) dan menulis `scripts/ophub-upstream.env` + `docs/boards.txt`;
- **memvalidasi** bahwa input action OPHUB yang dipakai repo ini masih ada; bila OPHUB berubah tak terduga,
  skrip berhenti dengan pesan jelas (bukan menghasilkan workflow rusak);
- mencatat sidik jari upstream di `.ophub-sync.json` dan menampilkan *apa* yang berubah sejak sinkron terakhir.

File **generated** (`.github/**`, `scripts/**`, `docs/**`, `tools/**`) selalu diperbarui; file **milik pengguna**
(`config/**`, `README.md`, `.gitignore`) hanya dibuat jika belum ada (`--force-user-files` untuk menimpa).

---

## 6. Batasan penting

- **Kernel kustom hanya untuk board bertag `stable`** (± 156 dari 188 board). Board dengan kernel vendor
  (`rk3588`, `rk35xx`, `s905x4`, …) otomatis dilewati pada mode `compile`/`release`; gunakan `kernel_mode=ophub`
  untuk board tersebut. Board yang hanya mendukung kernel 6.18 dilewati bila Anda hanya memilih 6.12, dst.
  Ringkasan yang dilewati muncul di *Job summary*.
- Compile kernel butuh runner **`ubuntu-26.04-arm`**. Sejak Januari 2026 runner arm64 standar juga tersedia di repo
  privat, tetapi hanya **2 vCPU** (repo publik: 4 vCPU, gratis tanpa batas) dan memakai kuota menit paket Anda.
- Waktu build OpenWrt dari source (termasuk toolchain) ± 1,5–3 jam di repo publik (4 vCPU); di repo **privat**
  (2 vCPU) bisa 4–5 jam atau lebih. Limit GitHub per job 6 jam: compile kernel di runner 2 vCPU berisiko mendekati
  batas itu, jadi untuk `kernel_mode=compile` repo publik jauh lebih aman (jangan simpan rahasia di `config/`).
- `kernel_sign`, `kernel_modules_*`, `kernel_config_extra` **hanya berlaku** bila `kernel_mode=compile`. Pada mode
  `ophub`/`release` kernel sudah jadi (mis. `6.12.x-ophub`), sehingga workflow berhenti dengan error bila opsi itu terisi.
- OpenWrt 24.10 sudah **EOL** (versi stabil resmi terbaru ada di dropdown `latest-stable`).
- Modul kernel eksternal ikut sumber pihak ketiga: **periksa kode & lisensinya**; kompatibilitas dengan seri kernel
  tertentu (mis. 6.18) tidak dijamin.
- Workflow ini diverifikasi secara statis dan skrip bantunya diuji dengan data tiruan; **belum dijalankan di
  GitHub Actions sungguhan**. Jalankan dulu dengan 1–2 board (`openwrt_board=s905x3`) untuk uji awal.

## 7. Struktur repo

```
.github/workflows/   build-openwrt-image.yml · compile-kernel.yml
.github/actions/     prepare-runner · kernel-build
scripts/             resolve_openwrt_ref.py · select_boards.py · openwrt_config.py · openwrt-build.sh · recipes.py
                     kernel_prepare.sh · kernel_post.sh · kernel_modules_build.sh · kernel_config.py
                     kernel_ext.py · kernel_repack.py · ophub-upstream.env (generated)
config/              kustomisasi Anda
docs/boards.txt      daftar board (generated)
tools/sync_ophub.py  generator / sinkronisasi
```
