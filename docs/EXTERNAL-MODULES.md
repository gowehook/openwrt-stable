# Modul kernel eksternal, patch, dan paket pendamping (pengguna lanjut)

Menambah modul kernel eksternal **bukan** sekadar "tambah modul". Selalu ada tiga lapisan yang harus Anda
putuskan sendiri; workflow tidak menebak dan tidak menambah paket secara diam-diam.

| Lapisan | Pertanyaan | Dikendalikan lewat |
|---|---|---|
| 1. Modul kernel (`.ko`) | Sumbernya apa? Perlu patch? Untuk versi kernel mana? | `kernel_modules_extra` / `config/kernel/modules.txt` |
| 2. Kernel itu sendiri | Opsi kernel apa yang harus aktif / mati? Modul bawaan mana yang dihapus? | `kernel_config_extra`, `kernel_modules_remove` / `config.fragment`, `modules-remove.txt` |
| 3. Isi image OpenWrt | Paket userspace apa (daemon, LuCI, wpad, firmware)? Blacklist apa? | `extra_packages`, `extra_sources` / `packages.txt`, `sources.txt`, `config/image-files/` |

Karena `remake` OPHUB **menghapus seluruh `/lib/modules` OpenWrt** (`rm -rf /lib/modules/*`) lalu mengekstrak
`modules-<versi>.tar.gz` dari kernel OPHUB, modul eksternal HARUS dibangun terhadap kernel OPHUB (lapisan 1).
Paket `kmod-*` OpenWrt hanya memenuhi dependensi `apk`; `.ko`-nya dibuang. Itu berarti modul eksternal hanya
bekerja pada `kernel_mode=compile` (atau kernel hasil Release `kernel_<usage>` pada `kernel_mode=release`).

## 1. Cara memasukkan modul

- **Permanen**: tulis di `config/kernel/modules.txt` (satu modul per baris).
- **Sementara / uji coba**: input `kernel_modules_extra` (satu baris, modul dipisah `;`).
- Tidak perlu menyalin source ke repo bila sumbernya ada di Git (cukup URL). Source milik sendiri boleh
  ditaruh di `config/kernel/external/<nama>/` dan ditulis `local:config/kernel/external/<nama>`.

## 2. Format satu modul

Delapan kolom dipisah `|`; kolom di belakang boleh dikosongkan.

```text
nama | sumber | ref | subdir | make_args | autoload | patches | kernel
```

| Kolom | Arti |
|---|---|
| `nama` | nama proyek (huruf, angka, `. _ -`) |
| `sumber` | URL git (`https://`, `git://`, `ssh://`) atau `local:path/di/repo` |
| `ref` | branch / tag / **commit SHA** (boleh disingkat). Kosong = branch bawaan |
| `subdir` | folder yang berisi `Makefile`/`Kbuild` (mis. `src`) |
| `make_args` | argumen make, mis. `KCFLAGS=-Wno-error CONFIG_CHIP=m`. Token khusus: `@native` = jalankan Makefile proyek sendiri (bukan kbuild `M=`); `@ksrc=NAMA` = buat symlink `NAMA` di folder modul menuju pohon source kernel yang sudah dikompilasi |
| `autoload` | `yes` (default): nama `.ko` ditulis ke `/etc/modules.d/80-ext-<nama>`; `no` = tidak |
| `patches` | patch untuk **source modul** (bukan kernel), dipisah spasi; lihat bagian 4 |
| `kernel` | syarat versi kernel: modul hanya dibangun bila cocok, selain itu dilewati |

Singkatan: `nama=URL@ref`.

## 3. Bagaimana sebuah modul dibangun

Builder menjalankan langkah berikut untuk setiap modul, terhadap setiap pohon kernel yang dikompilasi:

```text
1. kbuild   make -C <pohon kernel> M=<folder modul> modules  [+ CONFIG_X=m otomatis]
2. native   hanya jika langkah 1 selesai rc=0 tetapi TIDAK ada .ko:
            Makefile milik proyek dijalankan (KSRC/KDIR/KERNELDIR/KVER mengarah ke pohon kernel)
```

`@native` di `make_args` melewati langkah 1.

### 3.1 Jebakan "rc=0 tetapi 0 .ko" (driver Realtek)

Banyak driver vendor (Realtek rtl8189fs, 8821cu, r8125, ...) menulis Makefile seperti ini:

```make
ifneq ($(KERNELRELEASE),)
obj-$(CONFIG_RTL8189FS) := $(MODULE_NAME).o   # dipakai kbuild
else
export CONFIG_RTL8189FS = m                   # hanya dijalankan bila Anda memanggil `make` dari folder driver
modules:
	$(MAKE) -C $(KSRC) M=$(shell pwd) modules
endif
```

Builder memanggil `make -C <kernel> M=<modul> modules` (kbuild). Cabang `else` tidak pernah dijalankan, jadi
`CONFIG_RTL8189FS` kosong, `obj-` kosong, dan kbuild **berhasil tanpa membangun apa pun** (hanya mencetak
`MODPOST`). Gejalanya di log:

```text
  MODPOST /opt/kernel/compile-kernel/ext/work/build-6.12.121-xxx/rtl8189fs/Module.symvers
[ ERROR ] rtl8189fs (6.12.121-xxx): build failed (rc=0, 0 .ko produced)
```

Perlindungan berlapis yang sekarang ada (urut dari yang paling awal):

1. **Preflight** (sebelum compile kernel berjam-jam): `kernel_ext.py` membaca Makefile/Kbuild dan melaporkan
   `obj-$(CONFIG_X) ... -> builder menambahkan CONFIG_X=m otomatis`. Folder yang tidak membangun modul sama sekali
   (mis. `subdir` salah) **ditolak dalam detik**, lengkap dengan saran subdir yang benar.
2. **Argumen otomatis**: untuk simbol `CONFIG_X` yang dipakai `obj-$(CONFIG_X)` tetapi tidak dikenal `.config`
   kernel, builder menambahkan `CONFIG_X=m` ke perintah kbuild (baris `+ make ... CONFIG_X=m` terlihat di log).
3. **Fallback native**: bila kbuild tetap tanpa `.ko`, Makefile proyek dijalankan otomatis (peringatan
   `kbuild selesai (rc=0) tanpa menghasilkan .ko -> mencoba Makefile proyek`).
4. **Diagnosis**: bila tetap gagal, log menampilkan saran spesifik (subdir, `CONFIG_X=m`, `@native`, `-Werror`, API kernel,
   simbol modpost), ringkasan job berisi tabel hasil + 25 baris terakhir log, dan log lengkap diunggah sebagai
   artifact `ext-module-logs-<seri>`.

Tetap disarankan menuliskan `CONFIG_X=m` secara eksplisit di `make_args` (lihat 7.3): lebih mudah dibaca dan
tidak bergantung pada deteksi.

## 4. Patch untuk source modul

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

## 5. Gagal satu modul: `module_failure`

- `stop` (default): satu modul gagal (patch tak cocok, build error, vermagic salah) = job gagal. Kernel OPHUB
  yang sudah selesai dikompilasi tidak sia-sia: ccache tetap disimpan, jadi menjalankan ulang setelah
  perbaikan hanya butuh sebagian kecil dari waktu semula.
- `skip`: modul bermasalah dilewati dan dilaporkan di log + ringkasan; kernel dan modul lain tetap jadi.
  Cocok untuk mencoba banyak modul sekali jalan, lalu memperbaiki hanya yang gagal.

## 6. Cara aman mencoba modul baru

1. **Uji lokal (detik)**, tanpa GitHub Actions. Tes memakai kbuild mini sehingga cukup `bash`, `make`, `gcc`, `ld`:

   ```bash
   python3 -m unittest discover -s tests -v
   ```

   Untuk menguji Makefile modul Anda sendiri, tambahkan kasusnya di `tests/fakekernel.py` (lihat `REALTEK_STYLE`).
2. Jalankan workflow dengan **`check_only=true`**: sumber modul, patch, subdir, analisis Makefile (`obj-m` /
   `obj-$(CONFIG_*)`), dan config kernel divalidasi dalam hitungan menit (tidak ada compile). Ini *tidak*
   membuktikan modul akan berhasil dikompilasi terhadap kernel Anda.
3. Jalankan workflow **Compile kernel (custom)** saja, satu seri (mis. `6.12.y`), dengan `module_failure=skip`.
   Baca ringkasan job (tabel *Modul kernel eksternal*) atau log: `plan:`, `hint:`, `[ OK ] <modul>`, `failed.txt`.
4. Bila hasilnya baik, jalankan **Build OpenWrt stable system image** dengan `kernel_mode=release`
   (memakai kernel hasil langkah 3 tanpa compile ulang; file `/etc/modules.d/80-ext-*` otomatis ikut dari
   `<versi>.ext-modules.txt` yang diunggah ke Release).

## 7. Katalog contoh

Setiap contoh juga ada di `config/kernel/modules.txt`. Bagian "Periksa" adalah asumsi yang harus Anda cek
sebelum percaya hasilnya.

### 7.1 OpenAppFilter (OAF): modul + daemon + LuCI

OAF terdiri dari tiga bagian: modul kernel (`oaf`), daemon (`open-app-filter`), antarmuka (`luci-app-oaf`).

`config/openwrt/sources.txt`:

```text
pkg OpenAppFilter https://github.com/destan19/OpenAppFilter.git master
```

`config/openwrt/packages.txt`:

```text
luci-app-oaf
```

`config/kernel/modules.txt`:

```text
oaf | https://github.com/destan19/OpenAppFilter.git | master | oaf/src | KCFLAGS=-Wno-error | yes
```

- Modul dibangun **dua kali**: `kmod-oaf` di rootfs dikompilasi untuk kernel OpenWrt (dibutuhkan karena
  `open-app-filter` bergantung padanya) lalu `/lib/modules`-nya dibuang `remake`; `oaf.ko` yang dipakai berasal
  dari kernel OPHUB (baris modul di atas).
- `KCFLAGS=-Wno-error` diperlukan pada GCC 14/15 agar warning prototype tidak menghentikan build.

### 7.2 AmneziaWG

`config/openwrt/sources.txt`:

```text
feed amnezia https://github.com/amnezia-vpn/amneziawg-openwrt
```

`config/openwrt/packages.txt`:

```text
amneziawg-tools luci-proto-amneziawg
```

`config/kernel/modules.txt`:

```text
amneziawg | https://github.com/amnezia-vpn/amneziawg-linux-kernel-module.git | | src | @native @ksrc=kernel | yes
```

- **Jangan** menambahkan `kmod-amneziawg` ke `packages.txt`. Ia dikompilasi untuk kernel OpenWrt stok yang
  dibuang `remake`, tidak dibutuhkan paket lain (`amneziawg-tools` hanya bergantung pada `libc`), dan versi di
  feed pernah gagal di rootfs (`send.c: no previous prototype ... [-Werror=missing-prototypes]`) setelah
  ±2,5 jam compile. Modul yang dipakai di image dibangun dari baris `amneziawg` di atas.
- Modul ini berbasis WireGuard dan untuk kernel >= 5.6 membutuhkan symlink `kernel` ke pohon source kernel di
  dalam `src/` - itu fungsi `@ksrc=kernel`; `@native` menjalankan Makefile proyek sendiri.
- Periksa kompatibilitas terhadap kernel `6.18.y` (jika API timer berubah dan gagal build, batasi kolom `kernel`
  menjadi `=6.12`). Setelah boot: `lsmod | grep amneziawg`, `awg --version`.

### 7.3 RTL8189FS (Wi-Fi SDIO, HG680P / B860H)

`config/kernel/modules.txt` (satu baris; dipecah di sini agar terbaca):

```text
rtl8189fs | https://github.com/gustiarto/rtl8189fs-armbian.git | 786a5816 | |
  CONFIG_RTL8189FS=m KCFLAGS=-Wno-error | yes |
  >=6.12.101:https://raw.githubusercontent.com/Ag2sap/HG680P-WiFi-Fix-Armbian-ARM64-RTL8189FS-Driver-Kernel-6.12-/refs/heads/main/patches/kernel-6.12/0001-cfg80211-set-monitor-channel-signature.patch
```

`config/openwrt/packages.txt`:

```text
wpad-basic-mbedtls iw kmod-cfg80211 wireless-regdb
```

- **`CONFIG_RTL8189FS=m` penting** (lihat 3.1): tanpanya kbuild tidak membangun apa pun (`rc=0, 0 .ko produced`).
  Builder menambahkannya otomatis, tetapi tuliskan eksplisit.
- Patch = penyesuaian **source driver** ke API cfg80211 baru (`set_monitor_channel` menerima `struct net_device *dev`);
  syarat `>=6.12.101` dari catatan Armbian. Alternatif sumber: `elsangithub/Driver_rtl8189fs_for_HG680P_Wifion`.
- Periksa: commit `786a5816` (dipakai skrip repo Ag2sap), isi patch, dan DTB. Chip aktif bila
  `cat /sys/bus/sdio/devices/*/device` = `0xf179`; bila kosong, modul terpasang tanpa efek.

### 7.4 Realtek r8125 (NIC 2,5 GbE): contoh *mengganti* driver bawaan

`config/kernel/modules.txt`:

```text
r8125 | https://github.com/awesometic/realtek-r8125-dkms.git | master | src | ENABLE_RSS_SUPPORT=y ENABLE_MULTIPLE_TX_QUEUE=y | yes
```

`config/kernel/config.fragment` (hanya bila `r8169` built-in):

```text
CONFIG_R8169=m
```

`config/kernel/modules-remove.txt`:

```text
r8169
```

`config/image-files/etc/modprobe.d/blacklist-r8169.conf`:

```text
blacklist r8169
```

- Periksa: `r8169` built-in atau modul (`zcat /proc/config.gz | grep R8169`); NIC lain yang memakai `r8169`
  ikut mati; opsi build yang tersedia di versi driver; patch API untuk kernel baru.

### 7.5 Wi-Fi USB Realtek (mis. RTL8811CU/8821CU)

`config/kernel/modules.txt`:

```text
rtl8821cu | https://github.com/morrownr/8821cu-20210916.git | main | | CONFIG_PLATFORM_I386_PC=n CONFIG_PLATFORM_ARM64_RPI=y | yes
```

`config/openwrt/packages.txt` (bila perangkat muncul sebagai flashdisk dulu):

```text
usb-modeswitch
```

- Periksa: **driver bawaan kernel (rtw88) sering sudah mendukung chip ini**; flag platform ARM64 mengikuti
  Makefile proyek; kompatibilitas dengan 6.12/6.18 (driver "2021" sering butuh patch).
- Driver gaya Realtek biasanya butuh `CONFIG_<CHIP>=m`; builder mendeteksinya, tetapi cek log `hint:`.

## 8. Pemecahan masalah

| Gejala di log | Penyebab | Perbaikan |
|---|---|---|
| `build failed (rc=0, 0 .ko produced)` | Makefile tidak mendeklarasikan modul untuk kbuild (lihat 3.1), atau `subdir` salah | Isi `CONFIG_<CHIP>=m` di `make_args`, atau `subdir=<folder yang memuat obj-m>`, atau `@native`. Ikuti baris `hint[...]` di log |
| `Module X: Makefile tidak memuat obj-m maupun obj-$(CONFIG_*)` (preflight) | Folder bukan folder modul | Isi kolom `subdir` sesuai saran |
| `patch NN does not apply` | Patch tidak cocok dengan `ref` / versi sumber | Pin `ref`, perbaiki patch, atau beri syarat versi (`>=6.12.101:`) |
| `error: implicit declaration`, `has no member named`, `too many arguments` | API kernel berubah; kode modul lebih lama dari kernel | Patch bersyarat, ref yang lebih baru, atau batasi kolom `kernel` (mis. `=6.12`) |
| `[-Werror=...]`, `all warnings being treated as errors` | Peringatan compiler dijadikan error | `KCFLAGS=-Wno-error` di `make_args`. Bila Kbuild modul sendiri memuat `-Werror` (`ccflags-y`), flag itu datang setelah `KCFLAGS` dan menang: hapus lewat patch |
| `modpost: ... undefined!` | Simbol kernel tidak tersedia (opsi kernel mati) | Aktifkan opsi lewat `kernel_config_extra` / `config.fragment` |
| `vermagic '...' != kernel '...'` | Modul tidak dibangun terhadap kernel yang sama | Periksa `kernel_sign` dan jangan memakai `.ko` prebuilt |
| `ERROR: package/feeds/<feed>/kmod-xxx failed to build` (job rootfs) | `kmod-*` pihak ketiga dikompilasi untuk kernel OpenWrt stok (hasilnya dibuang) | Hapus `kmod-xxx` dari `packages.txt` bila tidak dibutuhkan paket lain (audit di log: `audit-kmod`); modul asli lewat `modules.txt` |
| Job gagal setelah berjam-jam | Kegagalan di akhir (modul eksternal / paket rootfs) | Perbaiki lalu jalankan ulang: ccache disimpan walau gagal, jadi re-run jauh lebih cepat |

## 9. Checklist lanjutan (tanggung jawab Anda)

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

## 10. Membaca log

- `plan: kernel X.Y.Z (...)`: modul/patch yang dipakai untuk tiap kernel (`applied` / `skipped`).
- `preflight: <modul>: OK | ...`: source + patch + subdir valid; setelah `|` ada catatan analisis Makefile. Error di
  sini muncul sebelum compile dimulai.
- `hint: ...` / `hint[warn|error]: ...`: hasil analisis Makefile saat modul dibangun (mis. `CONFIG_X=m` otomatis).
- `+ make -C linux-... M=... modules CONFIG_X=m`: perintah kbuild yang sebenarnya dijalankan.
- `[ OK ] <modul>: N module(s) -> nama [kbuild]` = `.ko` terbentuk; mode `native` / `kbuild -> native fallback`
  menunjukkan jalur yang dipakai.
- `== Ringkasan modul eksternal ==`: satu baris per modul (OK / GAGAL); tabel yang sama ada di *Job summary*.
- `vermagic ... != kernel`: modul tidak dibangun terhadap kernel yang sama (periksa `kernel_sign`).
- Hasil akhir: `modules-<versi>.tar.gz` -> folder `kernel/extra/<modul>/` (syarat `remake` OPHUB agar
  `/lib/modules/<kname>/` tetap hanya memiliki 1 direktori tingkat atas `kernel/`, lalu seluruh `.ko` otomatis
  di-symlink oleh `remake`).
