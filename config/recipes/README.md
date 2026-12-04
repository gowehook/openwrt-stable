# recipes

Satu recipe = satu berkas `nama.conf` yang menggabungkan SEMUA yang dibutuhkan sebuah fitur
(modul kernel, patch, sumber/paket OpenWrt, config, catatan). Aktifkan lewat input workflow
`recipes` (nama dipisah koma, mis. `oaf,rtl8189fs`). Recipe tidak menyembunyikan apa pun:
setiap bagian memakai sintaks yang SAMA dengan berkas/input biasa, lalu digabung ke jalurnya.

| Bagian | Sintaks sama dengan | Dipakai oleh |
|---|---|---|
| `[info]` | teks bebas (baris pertama = judul) | log / job summary |
| `[modules]` | `config/kernel/modules.txt` | compile kernel |
| `[module-remove]` | `config/kernel/modules-remove.txt` | compile kernel |
| `[kernel-config]` | `config/kernel/config.fragment` | compile kernel |
| `[sources]` | `config/openwrt/sources.txt` | build rootfs OpenWrt |
| `[packages]` | `config/openwrt/packages.txt` | build rootfs OpenWrt |
| `[openwrt-config]` | baris `.config` OpenWrt mentah | build rootfs OpenWrt |
| `[notes]` | teks bebas | log: asumsi & hal yang harus Anda periksa |

Urutan penggabungan: file `config/...` biasa → recipe (urut sesuai input) → input workflow.
Definisi modul bernama sama yang datang belakangan menimpa yang lebih awal.

Recipe dengan bagian kernel (`modules`, `module-remove`, `kernel-config`) hanya berlaku bila
`kernel_mode=compile`; pada mode lain workflow berhenti dengan pesan error (agar tidak sia-sia).

Contoh yang disertakan (SEMUA berstatus contoh/eksperimen, periksa sebelum dipakai):
`rtl8189fs.conf`, `oaf.conf`. Salin salah satunya sebagai titik awal recipe Anda sendiri.
