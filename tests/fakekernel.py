"""A miniature "kernel tree" for the unit tests: its top Makefile reproduces the part of kbuild that matters
for out-of-tree modules (`make -C <tree> M=<dir> modules`):

  * KERNELRELEASE is defined, so the `ifneq ($(KERNELRELEASE),)` branch of a module Makefile is taken
  * a Kbuild file wins over Makefile
  * obj-m is evaluated, every object is compiled and linked into <name>.ko
  * when obj-m ends up empty it prints only MODPOST and still succeeds (rc=0, no .ko) -- exactly what the
    real kbuild did for the Realtek rtl8189fs driver in the failing GitHub Actions run.

Nothing here needs kernel sources, only GNU make, gcc and ld.
"""
import os

TAB = "\t"

KBUILD_MAKEFILE = "\n".join([
    "VERSION = 6",
    "PATCHLEVEL = 12",
    "SUBLEVEL = 121",
    "KERNELRELEASE = 6.12.121-test",
    "export KERNELRELEASE",
    "",
    "ifeq ($(M),)",
    "$(error fake kbuild needs M=<dir>)",
    "endif",
    "MODDIR := $(abspath $(M))",
    "src := $(MODDIR)",
    "",
    "# real kbuild: Kbuild wins over Makefile",
    "ifneq ($(wildcard $(MODDIR)/Kbuild),)",
    "include $(MODDIR)/Kbuild",
    "else",
    "include $(MODDIR)/Makefile",
    "endif",
    "",
    "mods := $(filter %.o,$(obj-m))",
    "",
    "define MODRULE",
    "$$(MODDIR)/$(1:.o=.ko): $$(addprefix $$(MODDIR)/,$$(patsubst %.o,%.c,$$(if $$(strip $$($(1:.o=)-y) "
    "$$($(1:.o=)-objs)),$$($(1:.o=)-y) $$($(1:.o=)-objs),$(1))))",
    TAB + "@echo \"  CC [M]  $$(filter %.c,$$^)\"",
    TAB + "@mkdir -p $$(MODDIR)/.o",
    TAB + "@for c in $$(filter %.c,$$^); do $(CC) -c -DMODULE -I$$(MODDIR) $(KCFLAGS) $$(ccflags-y) $(EXTRA_CFLAGS) "
    "$$$$c -o $$(MODDIR)/.o/$$$$(basename $$$$c .c).o || exit 1; done",
    TAB + "@$(LD) -r -o $$@ $$(MODDIR)/.o/*.o",
    TAB + "@rm -rf $$(MODDIR)/.o",
    "endef",
    "$(foreach m,$(mods),$(eval $(call MODRULE,$(m))))",
    "",
    ".PHONY: modules",
    "modules: $(patsubst %.o,$(MODDIR)/%.ko,$(mods))",
    TAB + "@echo \"  MODPOST $(MODDIR)/Module.symvers\"",
    TAB + "@touch $(MODDIR)/Module.symvers",
    "",
])


def write(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def make_kernel(root):
    """Create <root>/kernel/linux-6.12.y and return its path."""
    tree = os.path.join(root, "kernel", "linux-6.12.y")
    write(os.path.join(tree, "Makefile"), KBUILD_MAKEFILE)
    write(os.path.join(tree, ".config"),
          "# Linux/arm64 6.12.121 Kernel Configuration\nCONFIG_ARM64=y\nCONFIG_MODULES=y\nCONFIG_CFG80211=m\n"
          "# CONFIG_NOTHING is not set\n")
    write(os.path.join(tree, "Module.symvers"), "")
    write(os.path.join(tree, "include", "config", "kernel.release"), "6.12.121-test")
    return tree


# ---- module fixtures (relative path -> content) ---------------------------------------------------------
REALTEK_STYLE = {
    "Makefile": "\n".join([
        "EXTRA_CFLAGS += -O1",
        "CONFIG_PLATFORM_I386_PC = y",
        "MODULE_NAME := 8189fs",
        "ifneq ($(KERNELRELEASE),)",
        "8189fs-y := core/a.o core/b.o",
        "obj-$(CONFIG_RTL8189FS) := $(MODULE_NAME).o",
        "else",
        "export CONFIG_RTL8189FS = m",
        "all: modules",
        "modules:",
        TAB + "$(MAKE) ARCH=$(ARCH) CROSS_COMPILE=$(CROSS_COMPILE) -C $(KSRC) M=$(shell pwd) modules",
        "endif", ""]),
    "core/a.c": "int rtw_a(void){return 1;}\n",
    "core/b.c": "int rtw_b(void){return 2;}\n",
}
PLAIN_OBJ_M = {"Makefile": "obj-m += hello.o\n", "hello.c": "int hello_init(void){return 0;}\n"}
INDIRECT_NATIVE_ONLY = {  # kbuild cannot see the symbol (indirect name), only the project's own Makefile works
    "Makefile": "\n".join([
        "CHIP := FOO", "ifneq ($(KERNELRELEASE),)", "obj-$(CONFIG_$(CHIP)) := foo.o", "else",
        "export CONFIG_FOO = m", "modules:", TAB + "$(MAKE) -C $(KSRC) M=$(shell pwd) modules", "endif", ""]),
    "foo.c": "int foo_init(void){return 0;}\n",
}
COMPILE_ERROR = {"Makefile": "obj-m += broken.o\n", "broken.c": "int broken(void){ return undeclared_symbol_xyz; }\n"}
WERROR_MODULE = {  # the module's own ccflags-y turns a warning into an error (comes AFTER KCFLAGS in kbuild)
    "Makefile": "obj-m += w.o\nccflags-y += -Wmissing-prototypes -Werror=missing-prototypes\n",
    "w.c": "int w_init(void){return 0;}\n",
}
WRONG_SUBDIR = {"Makefile": "all:\n" + TAB + "@echo nothing here\n", "src/Makefile": "obj-m += sd.o\n",
                "src/sd.c": "int sd(void){return 0;}\n"}
AMNEZIA_STYLE = {  # Kbuild + native Makefile in src/, used with `@native @ksrc=kernel`
    "src/Makefile": "\n".join(["KERNELDIR ?= $(CURDIR)/kernel", "PWD := $(shell pwd)", "all: module", "module:",
                               TAB + "@$(MAKE) -C $(KERNELDIR) M=$(PWD) modules", ""]),
    "src/Kbuild": "obj-m := amnez.o\namnez-y := a.o\n",
    "src/a.c": "int amnez_a(void){return 7;}\n",
}


def add_module(ext_dir, name, files):
    for rel, text in files.items():
        write(os.path.join(ext_dir, "src", name, rel), text)
