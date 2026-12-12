# external

Taruh source modul kernel eksternal milik sendiri di sini, satu folder per modul, lalu
daftarkan di `../modules.txt`:

```
mylocal | local:config/kernel/external/mylocal
```

Folder harus berisi `Makefile` (atau `Kbuild`) bergaya out-of-tree, mis.
`obj-m += mylocal.o`. Untuk sumber dari git cukup tulis URL-nya di `modules.txt`.
