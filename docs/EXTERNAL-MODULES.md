# Modul kernel eksternal, patch, dan recipe (untuk pengguna lanjut)

Menambah modul kernel eksternal **bukan** sekadar "tambah modul". Selalu ada tiga lapisan yang
harus Anda putuskan sendiri; workflow tidak menebak dan tidak menambah paket secara diam-diam.

| Lapisan | Pertanyaan | Dikendalikan lewat |
|---|---|---|
| 1. Modul kernel (`.ko`) | Sumbernya apa? Perlu patch? Untuk versi kernel mana? | `kernel_modules_extra` / `config/kernel/modules.txt` |
| 2. Kernel itu sendiri | Opsi kernel apa yang harus aktif / mati? | `kernel_config_extra` / `config.fragment` |
| 3. Isi image OpenWrt | Paket userspace apa yang ikut (daemon, LuCI, wpad, firmware)? Blacklist apa? | `extra_packages`, `extra_sources`, `config/image-files/` |

Karena `remake` mengganti seluruh `/lib/modules` OpenWrt dengan modul kernel OPHUB, modul eksternal
HARUS dibangun terhadap kernel OPHUB (lapisan 1). Paket `kmod-*` OpenWrt hanya memenuhi dependensi apk/opkg.

## 1. Tiga cara memasukkan modul

1. **Input workflow** `kernel_modules_extra` (satu baris, modul dipisah `;`) - paling cepat.
2. **Berkas** `config/kernel/modules.txt` - permanen untuk repo Anda.
3. **Recipe** `config/recipes/<nama>.conf` + input `recipes=<nama>` - modul + paket + sumber + catatan dalam satu paket.

Tidak perlu menyalin source ke repo bila sumbernya ada di Git (URL cukup). Source milik sendiri boleh
ditaruh di `config/kernel/external/<nama>/` dan ditulis `local:config/kernel/external/<nama>`.

## 2. Format satu modul (8 kolom, dipisah `|`, kolom belakang boleh dikosongkan)

```
nama | sumber | ref | subdir | make_args | autoload | patches | kernel
```

| Kolom | Arti |
|---|---|
| `nama` | nama proyek (huruf, angka, `. _ -`) |
| `sumber` | URL git (`https://`, `git://`, `ssh://`) atau `local:path/di/repo` |
| `ref` | branch / tag / **commit SHA** (boleh disingkat) |
| `subdir` | folder berisi `Makefile`/`Kbuild` (mis. `src`) |
| `make_args` | argumen make, mis. `KCFLAGS=-Wno-error`; token `@native` = jalankan Makefile proyek sendiri, bukan kbuild `M=` |
| `autoload` | `yes` (default) menulis nama `.ko` ke `/etc/modules.d/80-ext-<nama>`; `no` = tidak |
| `patches` | daftar patch untuk **source modul**, dipisah spasi (lihat bawah) |
| `kernel` | syarat versi kernel: modul hanya dibangun bila cocok, selain itu dilewati |

Singkatan: `nama=URL@ref`.

## 3. Patch untuk source modul

Patch di sini mengubah **source driver**, bukan kernel (untuk patch kernel pakai `config/kernel/patches/`).
Bentuk: `[SYARAT:]SUMBER` dengan SUMBER = `https://...` (URL *raw*) atau `local:path/di/repo.patch`.

- Syarat versi: `>=6.12.101`, `<6.13`, `>=6.1&<6.12` (AND dengan `&`), operator `< <= > >= = == !=`.
  `=6.12` cocok untuk semua `6.12.x`. Tanpa syarat = selalu dipakai.
- Satu daftar modul bisa dipakai untuk banyak kernel: patch API baru diberi `>=...`, patch API lama `<...`.
- Patch diterapkan dengan `patch -p1` (lalu `-p0` bila gagal) di akar source modul, berurutan.
- **Kode patch tidak bisa ditempel langsung di input workflow**: kolom input GitHub satu baris dan
  patch sensitif terhadap spasi/tab/baris baru. Gunakan URL raw (GitHub *Raw*, Gist) atau commit berkas
  `.patch` ke repo lalu tulis `local:`.
- Sebelum compile kernel (yang berjam-jam), workflow mengunduh patch dan **mencobanya ke source modul**
  untuk seri kernel yang dipilih. Patch tidak cocok / subdir salah / URL 404 = gagal dalam hitungan menit.
  Preflight mengasumsikan sub-versi terbaru dari seri itu.

Contoh (satu baris di input):

```
rtl8189fs|https://github.com/gustiarto/rtl8189fs-armbian.git|786a5816||KCFLAGS=-Wno-error|yes|>=6.12.101:https://raw.githubusercontent.com/USER/REPO/main/0001-fix.patch
```

## 4. Checklist lanjutan (hal yang menjadi tanggung jawab Anda)

- **API kernel berubah antar versi.** Cari tahu sejak versi berapa (mainline vs backport ke LTS) dan tulis
  syaratnya di kolom `patches`/`kernel`. Contoh nyata: `set_monitor_channel` cfg80211 (mainline 6.13,
  di-backport ke 6.12.y - catatan Armbian menyebut 6.12.101). Satu modul gagal build = seluruh job gagal.
- **Dependensi kernel.** Opsi Kconfig yang dibutuhkan (netfilter, conntrack, cfg80211...) -> `kernel_config_extra`.
  Opsi yang dependensinya tak terpenuhi dikembalikan Kconfig dan dilaporkan sebagai warning setelah compile.
- **Paket di image.** Modul Wi-Fi butuh `wpad-*`/`iw`/`wireless-regdb`; modul jaringan/filter biasanya butuh
  daemon + LuCI. Tambahkan lewat `extra_packages` / `extra_sources`.
- **Konflik dengan driver bawaan.** Hapus modul bawaan (`modules-remove.txt`) dan/atau blacklist di
  `config/image-files/etc/modprobe.d/*.conf`.
- **Perangkat keras.** Modul untuk chip yang tidak ada di STB tertentu tetap aman: ia terpasang tanpa efek dan
  tidak membuat compile atau boot gagal. Wi-Fi SDIO butuh DTB yang menyalakan chipnya.
- **Lisensi dan kepercayaan.** Kode pihak ketiga dijalankan di runner Anda dan masuk ke image; periksa isinya.

## 5. Recipe

`config/recipes/<nama>.conf` menggabungkan bagian `[info] [modules] [module-remove] [kernel-config]
[sources] [packages] [openwrt-config] [notes]` (sintaks sama dengan berkas/input biasa). Aktifkan dengan
`recipes=nama1,nama2`. Urutan penggabungan: berkas `config/...` -> recipe -> input workflow.
Recipe dengan bagian kernel hanya berlaku pada `kernel_mode=compile`.

Contoh yang disertakan: `rtl8189fs` dan `oaf` (OpenAppFilter: modul kernel + daemon + LuCI). **Keduanya contoh
yang belum diuji**; baca `[notes]` di dalamnya dan sesuaikan.

## 6. Membaca log

- `plan: kernel X.Y.Z (...)` menunjukkan modul/patch apa yang dipakai untuk tiap kernel (`applied` / `skipped`).
- `preflight: <modul>: OK` = source + patch + subdir valid. Error di sini muncul sebelum compile dimulai.
- `[ OK ] <modul>: N module(s)` = `.ko` terbentuk; `vermagic ... != kernel` = modul tidak dibangun terhadap
  kernel yang sama (periksa `kernel_sign`).
- Hasil akhir ada di `modules-<versi>.tar.gz` -> folder `extra/<modul>/`.
