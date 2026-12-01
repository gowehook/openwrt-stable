# patches

Patch kernel kustom (`*.patch`, format `patch -p1`) yang diterapkan ke source kernel
sebelum kompilasi (mekanisme `kernel_patch` + `auto_patch` milik OPHUB).

```
patches/
  common-kernel-patches/*.patch   -> diterapkan ke SEMUA versi kernel
  linux-6.12.y/*.patch            -> hanya kernel 6.12.y
  linux-6.18.y/*.patch            -> hanya kernel 6.18.y
```

Jika tidak ada file `*.patch`, langkah ini dilewati otomatis. Hapus file `.gitkeep`/README
ini tidak perlu; hanya file berakhiran `.patch` yang dihitung.
