# Config profile: kustomisasi dari repo Git eksternal

Satu input, `config_profile`, memuat kustomisasi dari **repo Git lain** tanpa mengubah file default di repo ini.
Cocok untuk memegang beberapa varian (mis. satu profil per board atau per teman) dengan repo builder yang sama.
Input `extra_*` dan `kernel_*_extra` tetap inline (untuk tambah/hapus singkat) dan **dijalankan sesudah profil**.

## Format

```text
https://github.com/USER/REPO[@branch_or_tag][:subdir]
```

| Contoh | Artinya |
|---|---|
| `https://github.com/me/profil` | branch bawaan repo, isi di root |
| `https://github.com/me/profil@v2` | tag `v2` |
| `https://github.com/me/profil@dev:s905x3` | branch `dev`, folder `s905x3/` (satu repo, banyak profil) |

Aturan: hanya `https://github.com/...`; repo harus **publik**; branch/tag dan subdir tanpa spasi. Format dicek di awal
run (`scripts/check_inputs.py`), jadi salah ketik gagal dalam hitungan detik. Jangan menyalin URL `.../tree/main/...`
dari browser; tulis `@main` dan `:folder`.

## Isi repo profil

Meniru folder `config/` repo ini. Semua entri **opsional**; yang tidak dikenali diabaikan dengan peringatan.

```text
profile.env                   MODE=append (bawaan) atau MODE=replace
openwrt/
├─ seed.config  packages.txt  sources.txt
├─ diy-part1.sh  diy-part2.sh
└─ files/                     overlay rootfs (etc/uci-defaults/*, dll.)
image-files/                  overlay ke image saat packaging
kernel/                       (hanya berlaku bila kernel dikompilasi)
├─ config.fragment  modules.txt  modules-remove.txt
├─ patches/                   patch source kernel
└─ external/                  source modul lokal
```

Di `modules.txt` profil, sumber lokal ditulis relatif ke root repo builder, mis.
`local:config/kernel/external/driverku` (folder `external/` profil digabung ke `config/kernel/external/`).

## Mode

| | `MODE=append` (bawaan) | `MODE=replace` |
|---|---|---|
| `seed.config`, `packages.txt`, `sources.txt`, `config.fragment`, `modules.txt`, `modules-remove.txt` | isi profil **ditambahkan** di bawah file bawaan (dipisah baris baru). Untuk kunci yang sama, baris yang lebih bawah menang | file bawaan **diganti** |
| `diy-part1.sh`, `diy-part2.sh` | **tidak digabung.** Disimpan sebagai `diy-part1.extra.sh` / `diy-part2.extra.sh` dan dijalankan **setelah** skrip bawaan | skrip bawaan **diganti** |
| `files/`, `image-files/`, `kernel/patches/`, `kernel/external/` | **digabung**; berkas bernama sama ditimpa profil | seluruh folder bawaan **diganti** |

File atau folder yang tidak ada di profil tidak disentuh pada kedua mode. Skrip di `etc/uci-defaults/*` (pada
`openwrt/files/` dan `image-files/`) otomatis dibuat executable.

Skrip bawaan dan skrip profil dijalankan sebagai proses `bash` terpisah, jadi `set -e` atau `exit 0` di salah satunya
tidak memotong yang lain. Skrip profil yang gagal menggagalkan tahap itu.

### Urutan prioritas (yang terakhir menang)

1. `config/` di repo ini (dasar)
2. profil (`append` atau `replace`)
3. input inline (`extra_packages`, `extra_sources`, `extra_config`, `kernel_modules_extra`, `kernel_modules_remove`,
   `kernel_config_extra`, `uci_defaults_inline`)

## Cara kerja dan keamanan terhadap perubahan di tengah build

Build bisa berjalan berjam-jam. Agar commit atau force-push ke repo profil **selama build** tidak membuat job saling
tidak konsisten:

1. Job awal (`prepare` di *Build OpenWrt*, `setup` di *Compile kernel*) meng-**clone repo profil satu kali**,
   mengemas isi yang dikenali menjadi `config-profile.tar.gz`, dan mengunggahnya sebagai artifact `config-profile`
   (retensi 1 hari).
2. Di `prepare`, profil diterapkan **sebelum** sidik jari rootfs dihitung, sehingga cache `rootfs_cache` akurat:
   mengubah `packages.txt` profil memicu rebuild rootfs, mengubah `kernel/` atau `image-files/` tidak.
3. Job lain (`check-kernel`, `kernel`, `rootfs`, `package`; `check` dan `build` di *Compile kernel*) hanya mengunduh
   artifact itu dan menerapkannya. Repo profil tidak dihubungi lagi.

Pembersihan artifact:

| Kejadian | Artifact `config-profile` |
|---|---|
| Build sukses (`package` sukses / `build` sukses) | dihapus saat itu juga (step di job `finalize` / job penutup `cleanup`) |
| Build gagal | tetap ada paling lama 1 hari, agar **Re-run failed jobs** memakai profil yang sama |
| `check_only` | dibiarkan kedaluwarsa sendiri dalam 1 hari |

Lebih dari 1 hari setelah kegagalan, artifact sudah hilang: gunakan **Re-run all jobs** (profil di-clone ulang) atau
jalankan workflow baru.

## Keamanan

- Skrip profil (`diy-part*.sh`), `kernel/patches`, dan sumber paket berjalan di runner. **Pakai hanya repo profil
  yang Anda percaya.** Workflow hanya bisa dijalankan pemilik repo, tetapi isi profil tetap kode yang dieksekusi.
- Job `rootfs` (tempat skrip diy dijalankan) tidak menerima `GH_TOKEN` dan checkout-nya tidak menyimpan kredensial.
- Repo profil publik: jangan taruh password/token di dalamnya (ikut masuk image bila ada di `files/`).
- Symlink sebagai entri utama profil (`openwrt/seed.config`, dst.) ditolak; symlink di dalam folder overlay disalin
  sebagai symlink, tidak pernah diikuti ke berkas runner.
- Berkas teks dari Windows dinormalkan (BOM dan CRLF dibuang), dan sintaks `diy-part*.sh` dicek (`bash -n`) saat clone.

## Contoh

Profil minimal untuk satu board (satu repo `me/profil`, folder `s905x3/`):

```text
s905x3/
├─ profile.env               MODE=append
├─ openwrt/packages.txt      luci-app-statistics
│                            -luci-app-ttyd
├─ openwrt/files/etc/uci-defaults/50-wifi
└─ kernel/modules.txt        modul eksternal khusus board ini
```

Jalankan *Build OpenWrt stable system image* dengan `config_profile` =
`https://github.com/me/profil@main:s905x3`. Coba dulu dengan `check_only=true`.

Profil yang mengganti total daftar paket dan menjalankan skrip sendiri:

```text
profile.env                  MODE=replace
openwrt/packages.txt         (daftar paket baru, menggantikan bawaan)
openwrt/diy-part2.sh         (menggantikan diy-part2.sh bawaan)
```

## Perlu diketahui

- Image dari profil berbeda pada bulan yang sama masuk ke **Release bulanan yang sama**
  (`OpenWrt_openwrt_<seri>_<YYYY.MM>`). Nama berkas memuat board, kernel, dan tanggal, bukan profil, sehingga dua
  profil di hari yang sama untuk board dan kernel yang sama saling menimpa; update online luci-app-amlogic juga tidak
  membedakan profil. Gunakan `signature` untuk membedakan banner/kernel, dan jalankan profil bergantian.
- Folder `kernel/` diabaikan (dengan peringatan) bila `kernel_mode` bukan `compile`.
- Input `config_profile` juga ada di workflow *Compile kernel (custom)*; di sana hanya folder `kernel/` yang berpengaruh.

## Pemecahan masalah

| Pesan | Penyebab / tindakan |
|---|---|
| `format tidak valid` | gunakan `https://github.com/USER/REPO[@branch_or_tag][:subdir]` |
| `gagal clone ...` | repo bukan publik, nama salah, atau branch/tag tidak ada |
| `tidak ada isi profil yang dikenali` | `subdir` salah atau nama berkas salah ketik (peringatan di atasnya menyebut yang diabaikan) |
| `... memiliki kesalahan sintaks bash` | perbaiki `diy-part*.sh` di repo profil |
| `profile.env: MODE harus append atau replace` | isi `MODE=append` atau `MODE=replace` |
| `Snapshot config-profile tidak bisa diambil` | artifact kedaluwarsa (> 1 hari): **Re-run all jobs** |
