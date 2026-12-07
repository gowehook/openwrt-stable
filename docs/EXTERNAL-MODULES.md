# Modul kernel eksternal, patch, dan paket pendamping (pengguna lanjut)

Menambah modul kernel eksternal **bukan** sekadar "tambah modul". Selalu ada tiga lapisan yang
harus Anda putuskan sendiri; workflow tidak menebak dan tidak menambah paket secara diam-diam.

| Lapisan | Pertanyaan | Dikendalikan lewat |
|---|---|---|
| 1. Modul kernel (`.ko`) | Sumbernya apa? Perlu patch? Untuk versi kernel mana? | `kernel_modules_extra` / `config/kernel/modules.txt` |
| 2. Kernel itu sendiri | Opsi kernel apa yang harus aktif / mati? Modul bawaan mana yang dihapus? | `kernel_config_extra`, `kernel_modules_remove` / `config.fragment`, `modules-remove.txt` |
| 3. Isi image OpenWrt | Paket userspace apa (daemon, LuCI, wpad, firmware)? Blacklist apa? | `extra_packages`, `extra_sources` / `packages.txt`, `sources.txt`, `config/image-files/` |

Karena `remake` mengganti seluruh `/lib/modules` OpenWrt dengan modul kernel OPHUB, modul eksternal
HARUS dibangun terhadap kernel OPHUB (lapisan 1). Paket `kmod-*` OpenWrt hanya memenuhi dependensi apk/opkg.
Itu berarti modul eksternal hanya bekerja pada `kernel_mode=compile`.

## 1. Cara memasukkan modul

- **Permanen**: tulis di `config/kernel/modules.txt` (satu modul per baris).
- **Sementara / uji coba**: input `kernel_modules_extra` (satu baris, modul dipisah `;`).
- Tidak perlu menyalin source ke repo bila sumbernya ada di Git (cukup URL). Source milik sendiri boleh
  ditaruh di `config/kernel/external/<nama>/` dan ditulis `local:config/kernel/external/<nama>`.

## 2. Format satu modul (8 kolom dipisah `|`, kolom belakang boleh dikosongkan)

```
nama | sumber | ref | subdir | make_args | autoload | patches | kernel
```

| Kolom | Arti |
|---|---|
| `nama` | nama proyek (huruf, angka, `. _ -`) |
| `sumber` | URL git (`https://`, `git://`, `ssh://`) atau `local:path/di/repo` |
| `ref` | branch / tag / **commit SHA** (boleh disingkat). Kosong = branch bawaan |
| `subdir` | folder berisi `Makefile`/`Kbuild` (mis. `src`) |
| `make_args` | argumen make, mis. `KCFLAGS=-Wno-error`. Token khusus: `@native` = jalankan Makefile proyek sendiri (bukan kbuild `M=`); `@ksrc=NAMA` = buat symlink `NAMA` di folder modul menuju pohon source kernel yang sudah dikompilasi |
| `autoload` | `yes` (default): nama `.ko` ditulis ke `/etc/modules.d/80-ext-<nama>`; `no` = tidak |
| `patches` | patch untuk **source modul** (bukan kernel), dipisah spasi; lihat bagian 3 |
| `kernel` | syarat versi kernel: modul hanya dibangun bila cocok, selain itu dilewati |

Singkatan: `nama=URL@ref`.

## 3. Patch untuk source modul

Bentuk: `[SYARAT:]SUMBER`, SUMBER = `https://...` (URL *raw*) atau `local:path/di/repo.patch`.

- Syarat versi: `>=6.12.101`, `<6.13`, `>=6.1&<6.12` (AND dengan `&`); operator `< <= > >= = == !=`.
  `=6.12` cocok untuk semua `6.12.x`. Tanpa syarat = selalu dipakai.
- Satu daftar modul dipakai untuk banyak kernel: patch API baru diberi `>=...`, patch API lama `<...`.
- Diterapkan dengan `patch -p1` (lalu `-p0`) di akar source modul, berurutan.
- **Kode patch tidak bisa ditempel langsung di input workflow**: kolom input GitHub satu baris dan patch
  sensitif terhadap spasi/tab/baris baru. Pakai URL raw (GitHub *Raw*, Gist) atau commit berkas `.patch`
  ke repo lalu tulis `local:`.
- Jangan taruh patch modul di `config/kernel/patches/`: folder itu untuk **source kernel**, dan OPHUB
  mengabaikan kegagalan patch secara diam-diam.
- Sebelum compile kernel (berjam-jam), patch diunduh dan **dicoba ke source modul** untuk seri kernel yang
  dipilih (mengasumsikan sub-versi terbaru). Patch tak cocok / subdir salah / URL 404 = berhenti dalam menit.
  GNU `patch` menoleransi sedikit pergeseran konteks (*fuzz*), jadi "berhasil" berarti diterapkan, bukan
  berarti dijamin benar secara fungsi.

## 4. Gagal satu modul: `module_failure`

- `stop` (default): satu modul gagal (patch tak cocok, build error, vermagic salah) = job gagal.
- `skip`: modul bermasalah dilewati dan dilaporkan di log + ringkasan; kernel dan modul lain tetap jadi.
  Cocok untuk mencoba banyak modul sekali jalan, lalu memperbaiki hanya yang gagal.

## 5. Cara aman mencoba modul baru

1. Jalankan workflow dengan **`check_only=true`**: sumber modul, patch, subdir, dan config kernel divalidasi
   dalam hitungan menit (tidak ada compile). Ini *tidak* membuktikan modul akan berhasil dikompilasi.
2. Jalankan workflow **Compile kernel (custom)** saja, satu seri (mis. `6.12.y`), dengan `module_failure=skip`.
   Baca log: `plan:` (modul/patch per kernel), `[ OK ] <modul>`, atau `failed.txt`/ringkasan.
3. Bila hasilnya baik, jalankan **Build OpenWrt stable system image** dengan `kernel_mode=release`
   (memakai kernel hasil langkah 2 tanpa compile ulang).

## 6. Checklist lanjutan (tanggung jawab Anda)

- **API kernel berubah antar versi.** Cari tahu sejak versi berapa (mainline vs backport ke LTS) dan tulis
  syaratnya. Contoh nyata: `set_monitor_channel` cfg80211 (mainline 6.13, di-backport ke 6.12.y - catatan
  Armbian menyebut 6.12.101). Satu modul gagal build = job gagal, kecuali `module_failure=skip`.
- **Dependensi kernel.** Opsi Kconfig yang dibutuhkan -> `kernel_config_extra`. Opsi yang dependensinya tak
  terpenuhi dikembalikan Kconfig dan dilaporkan sebagai warning setelah compile.
- **Paket di image.** Wi-Fi butuh `wpad-*`/`iw`; VPN/filter butuh daemon + LuCI. Tambahkan lewat `extra_packages` /
  `extra_sources`. Perubahan ini memicu build ulang rootfs satu kali (lalu dipakai ulang).
- **Konflik dengan driver bawaan.** Jadikan modul (`CONFIG_X=m`), hapus (`modules-remove.txt`) dan/atau
  blacklist di `config/image-files/etc/modprobe.d/*.conf`.
- **Perangkat keras.** Modul untuk chip yang tidak ada di STB tertentu umumnya terpasang tanpa efek dan tidak
  membuat compile/boot gagal. Wi-Fi SDIO butuh DTB yang menyalakan chipnya.
- **Lisensi dan kepercayaan.** Kode pihak ketiga dijalankan di runner Anda dan masuk ke image; periksa isinya.

## 7. Katalog contoh (SEMUA belum diuji)

Setiap contoh juga ada sebagai baris berkomentar di berkas `config/` (hapus `# ` untuk mengaktifkan).
Kolom "Periksa" adalah asumsi yang harus Anda cek sebelum percaya hasilnya.

### 7.1 OpenAppFilter (OAF): modul + daemon + LuCI
OAF terdiri dari tiga bagian: modul kernel (`oaf`), daemon (`open-app-filter`), antarmuka (`luci-app-oaf`).
```
# config/openwrt/sources.txt
pkg OpenAppFilter https://github.com/destan19/OpenAppFilter.git master
# config/openwrt/packages.txt
luci-app-oaf
# config/kernel/modules.txt
oaf | https://github.com/destan19/OpenAppFilter.git | master | oaf/src | | yes
```
- Modul dibangun **dua kali**: `kmod-oaf` di rootfs dikompilasi untuk kernel OpenWrt lalu `/lib/modules`-nya
  dibuang `remake`; `oaf.ko` yang dipakai berasal dari kernel OPHUB (baris modul di atas).
- Periksa: source modul benar-benar di `oaf/src` dan memakai kbuild; netfilter + conntrack aktif di kernel;
  versi kernel baru mungkin butuh patch API. Lisensi: gratis untuk pribadi, perusahaan perlu izin penulis.

### 7.2 AmneziaWG
```
# config/openwrt/sources.txt
feed amnezia https://github.com/amnezia-vpn/amneziawg-openwrt
# config/openwrt/packages.txt
amneziawg-tools luci-proto-amneziawg kmod-amneziawg
# config/kernel/modules.txt
amneziawg | https://github.com/amnezia-vpn/amneziawg-linux-kernel-module.git | | src | @native @ksrc=kernel | yes
```
- Modul ini berbasis WireGuard dan untuk kernel >= 5.6 membutuhkan symlink `kernel` ke pohon source kernel di
  dalam `src/` - itu fungsi `@ksrc=kernel`; `@native` menjalankan Makefile proyek sendiri.
- Periksa: URL feed, nama cabang, opsi kernel yang dibutuhkan (UDP tunnel, crypto), dan kompatibilitas dengan
  kernel 6.18. Setelah boot: `lsmod | grep amneziawg`, `awg --version`.

### 7.3 RTL8189FS (Wi-Fi SDIO, HG680P / B860H)
```
# config/kernel/modules.txt
rtl8189fs | https://github.com/gustiarto/rtl8189fs-armbian.git | 786a5816 | | KCFLAGS=-Wno-error | yes | >=6.12.101:https://raw.githubusercontent.com/Ag2sap/HG680P-WiFi-Fix-Armbian-ARM64-RTL8189FS-Driver-Kernel-6.12-/refs/heads/main/patches/kernel-6.12/0001-cfg80211-set-monitor-channel-signature.patch
# config/openwrt/packages.txt
wpad-basic-mbedtls iw kmod-cfg80211 wireless-regdb
```
- Patch = penyesuaian **source driver** ke API cfg80211 baru (`set_monitor_channel` menerima `struct net_device *dev`);
  syarat `>=6.12.101` dari catatan Armbian. Alternatif sumber: `elsangithub/Driver_rtl8189fs_for_HG680P_Wifion`.
- Periksa: commit `786a5816` (dipakai skrip repo Ag2sap), isi patch, dan DTB. Chip aktif bila
  `cat /sys/bus/sdio/devices/*/device` = `0xf179`; bila kosong, modul terpasang tanpa efek.

### 7.4 Realtek r8125 (NIC 2,5 GbE) - contoh *mengganti* driver bawaan
```
# config/kernel/modules.txt
r8125 | https://github.com/awesometic/realtek-r8125-dkms.git | master | src | ENABLE_RSS_SUPPORT=y ENABLE_MULTIPLE_TX_QUEUE=y | yes
# config/kernel/config.fragment      (hanya bila r8169 built-in)
CONFIG_R8169=m
# config/kernel/modules-remove.txt
r8169
# config/image-files/etc/modprobe.d/blacklist-r8169.conf
blacklist r8169
```
- Periksa: `r8169` built-in atau modul (`zcat /proc/config.gz | grep R8169`); NIC lain yang memakai `r8169`
  ikut mati; opsi build yang tersedia di versi driver; patch API untuk kernel baru.

### 7.5 Wi-Fi USB Realtek (mis. RTL8811CU/8821CU)
```
# config/kernel/modules.txt
rtl8821cu | https://github.com/morrownr/8821cu-20210916.git | main | | CONFIG_PLATFORM_I386_PC=n CONFIG_PLATFORM_ARM64_RPI=y | yes
# config/openwrt/packages.txt   (bila perangkat muncul sebagai flashdisk dulu)
usb-modeswitch
```
- Periksa: **driver bawaan kernel (rtw88) sering sudah mendukung chip ini**; flag platform ARM64 mengikuti
  Makefile proyek; kompatibilitas dengan 6.12/6.18 (driver "2021" sering butuh patch).

## 8. Membaca log

- `plan: kernel X.Y.Z (...)`: modul/patch yang dipakai untuk tiap kernel (`applied` / `skipped`).
- `preflight: <modul>: OK` = source + patch + subdir valid. Error di sini muncul sebelum compile dimulai.
- `[ OK ] <modul>: N module(s)` = `.ko` terbentuk; `vermagic ... != kernel` = modul tidak dibangun terhadap
  kernel yang sama (periksa `kernel_sign`).
- Hasil akhir: `modules-<versi>.tar.gz` -> folder `extra/<modul>/`.
