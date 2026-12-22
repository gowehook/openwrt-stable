"""Tests for the OpenWrt side: scripts/openwrt_diag.py, `openwrt_config.py audit-kmod` and the compile/diagnose
stages of scripts/openwrt-build.sh (with a fake `make`).

Run from the repository root:   python3 -m unittest discover -s tests -v
"""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")

# What OpenWrt printed in the real failing run (shortened): the parallel build only says WHICH package failed,
# the `make -j1 V=s` retry shows the compiler error.
PARALLEL_LOG = """\
 make[3] -C feeds/amnezia/kmod-amneziawg compile
 make[3] -C package/network/utils/nftables compile
    ERROR: package/feeds/amnezia/kmod-amneziawg failed to build.
make -r world: build failed. Please re-run make with -j1 V=s or V=sc for a higher verbosity level
make: *** [/builder/openwrt/include/toplevel.mk:233: world] Error 1
"""
RETRY_LOG = """\
make[3]: Entering directory '/builder/openwrt/feeds/amnezia/kmod-amneziawg'
  CC [M]  /builder/openwrt/build_dir/target-aarch64_generic_musl/linux-armsr_armv8/kmod-amneziawg-0.0.1/send.o
../kmod-amneziawg-0.0.1/send.c:22:5: error: no previous prototype for 'wg_get_random_u32_inclusive' [-Werror=missing-prototypes]
   22 | u32 wg_get_random_u32_inclusive(u32 floor, u32 ceil)
cc1: all warnings being treated as errors
make[3]: Leaving directory '/builder/openwrt/feeds/amnezia/kmod-amneziawg'
    ERROR: package/feeds/amnezia/kmod-amneziawg failed to build.
make: *** [/builder/openwrt/include/toplevel.mk:233: world] Error 2
"""


def write(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


class DiagTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="diag-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def run_diag(self, *logs):
        args = ["python3", os.path.join(SCRIPTS, "openwrt_diag.py"), "--summary", os.path.join(self.tmp, "sum.md")]
        for i, text in enumerate(logs):
            path = os.path.join(self.tmp, f"log{i}.txt")
            write(path, text)
            args += ["--log", path]
        proc = subprocess.run(args, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        return proc.stdout

    def test_finds_failed_package_and_compiler_error_from_both_logs(self):
        out = self.run_diag(PARALLEL_LOG, RETRY_LOG)
        self.assertIn("package/feeds/amnezia/kmod-amneziawg", out)
        self.assertIn("send.c:22:5: error: no previous prototype", out)
        self.assertIn("packages.txt", out)  # kmod advice
        self.assertIn("-Werror", out)

    def test_single_combined_log_prefers_the_occurrence_with_the_error(self):
        out = self.run_diag(PARALLEL_LOG + RETRY_LOG)
        self.assertIn("send.c:22:5: error", out)

    def test_github_timestamps_are_ignored(self):
        stamped = "".join("2026-12-08T21:51:03.1234567Z " + ln + "\n" for ln in (PARALLEL_LOG + RETRY_LOG).splitlines())
        self.assertIn("send.c:22:5: error", self.run_diag(stamped))

    def test_no_failure_found_is_reported_gracefully(self):
        out = self.run_diag("all good\n")
        self.assertIn("Tidak ditemukan", out)

    def test_summary_file_is_written(self):
        self.run_diag(PARALLEL_LOG, RETRY_LOG)
        with open(os.path.join(self.tmp, "sum.md"), encoding="utf-8") as fh:
            self.assertIn("Compile OpenWrt gagal", fh.read())


class AuditKmodTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="audit-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        o = self.tmp
        write(f"{o}/feeds/amnezia/kmod-amneziawg/Makefile",
              "define KernelPackage/amneziawg\n  TITLE:=AmneziaWG\nendef\n$(eval $(call KernelPackage,amneziawg))\n")
        write(f"{o}/feeds/amnezia/amneziawg-tools/Makefile", "define Package/amneziawg-tools\n  DEPENDS:=+libc\nendef\n")
        write(f"{o}/package/OpenAppFilter/oaf/Makefile", "define KernelPackage/oaf\n  TITLE:=OAF\nendef\n")
        write(f"{o}/package/OpenAppFilter/open-app-filter/Makefile",
              "define Package/open-app-filter\n  DEPENDS:=+libpthread +kmod-oaf\nendef\n")
        write(f"{o}/.config", "CONFIG_PACKAGE_kmod-amneziawg=y\nCONFIG_PACKAGE_kmod-oaf=y\nCONFIG_PACKAGE_kmod-usb-core=y\n")
        write(f"{o}/requested.txt", "y kmod-amneziawg\ny luci-app-oaf\ny kmod-usb-core\n")
        write(f"{o}/sources.txt", "feed amnezia https://example.invalid/a\npkg OpenAppFilter https://example.invalid/o\n")

    def audit(self):
        env = dict(os.environ, GITHUB_STEP_SUMMARY=os.path.join(self.tmp, "sum.md"))
        return subprocess.run(["python3", os.path.join(SCRIPTS, "openwrt_config.py"), "audit-kmod", "--owrt", self.tmp,
                               "--config", f"{self.tmp}/.config", "--requested", f"{self.tmp}/requested.txt",
                               "--file", f"{self.tmp}/sources.txt"], capture_output=True, text=True, env=env)

    def test_flags_only_the_kmod_nobody_needs(self):
        proc = self.audit()
        self.assertEqual(proc.returncode, 0)
        warnings = [ln for ln in proc.stdout.splitlines() if ln.startswith("::warning::")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("kmod-amneziawg", warnings[0])
        self.assertNotIn("kmod-oaf", warnings[0])  # needed by open-app-filter

    def test_official_kmods_are_not_reported(self):
        self.assertNotIn("kmod-usb-core", self.audit().stdout)

    def test_no_third_party_sources_is_silent_and_safe(self):
        os.remove(f"{self.tmp}/sources.txt")
        proc = subprocess.run(["python3", os.path.join(SCRIPTS, "openwrt_config.py"), "audit-kmod", "--owrt", self.tmp,
                               "--config", f"{self.tmp}/.config"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("no third-party kmod", proc.stdout)


class CompileStageTest(unittest.TestCase):
    """openwrt-build.sh compile / diagnose with a fake `make`."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="compile-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        write(os.path.join(self.tmp, "parallel.txt"), PARALLEL_LOG)
        write(os.path.join(self.tmp, "retry.txt"), RETRY_LOG)
        fake = os.path.join(bindir, "make")
        write(fake, "#!/bin/bash\n"
                    "echo \"[fake make] $*\" >&2\n"
                    "[[ \"${FAKE_MAKE:-ok}\" == ok ]] && { echo build ok; exit 0; }\n"
                    # flaky: the parallel build fails, the verbose -j1 retry succeeds (a typical race)
                    "[[ \"${FAKE_MAKE}\" == flaky ]] && case \"$*\" in *V=s*) echo retry ok; exit 0;; esac\n"
                    f"case \"$*\" in *V=s*) cat {self.tmp}/retry.txt;; *) cat {self.tmp}/parallel.txt;; esac\n"
                    "exit 2\n")
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
        self.owrt = os.path.join(self.tmp, "owrt")
        os.makedirs(self.owrt)
        self.env = dict(os.environ, PATH=bindir + os.pathsep + os.environ["PATH"], OWRT_REF="v25.12.6",
                        OWRT_DIR=self.owrt, WORKSPACE=self.tmp, GITHUB_STEP_SUMMARY=os.path.join(self.tmp, "sum.md"))

    def stage(self, name, **extra):
        env = dict(self.env, **extra)
        return subprocess.run(["bash", os.path.join(SCRIPTS, "openwrt-build.sh"), name], capture_output=True,
                              text=True, env=env)

    def test_successful_build_does_not_retry(self):
        proc = self.stage("compile", FAKE_MAKE="ok")
        self.assertEqual(proc.returncode, 0)
        self.assertNotIn("V=s", proc.stdout + proc.stderr)

    def test_failed_build_retries_verbose_keeps_logs_and_fails(self):
        proc = self.stage("compile", FAKE_MAKE="fail")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("V=s", proc.stdout + proc.stderr)
        logs = os.path.join(self.owrt, ".build-logs")
        self.assertTrue(os.path.isfile(os.path.join(logs, "make.log")))
        self.assertTrue(os.path.isfile(os.path.join(logs, "make-retry.log")))

    def test_retry_that_succeeds_is_a_success(self):
        # regression: rc of the failed parallel build used to survive, so a good retry was still reported as failure
        proc = self.stage("compile", FAKE_MAKE="flaky")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("V=s", proc.stdout + proc.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.owrt, ".build-logs", "make-retry.log")))

    def test_diagnose_after_failure_names_the_package(self):
        self.stage("compile", FAKE_MAKE="fail")
        proc = self.stage("diagnose")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("kmod-amneziawg", proc.stdout)
        self.assertIn("send.c:22:5", proc.stdout)

    def test_diagnose_without_logs_is_harmless(self):
        self.assertEqual(self.stage("diagnose").returncode, 0)


class DiyScriptsTest(unittest.TestCase):
    """feeds-pre runs diy-part1.sh and then diy-part1.extra.sh (from a config_profile) as separate processes."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="diy-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.owrt = os.path.join(self.tmp, "owrt")
        self.cfg = os.path.join(self.tmp, "config", "openwrt")
        os.makedirs(self.owrt)
        write(os.path.join(self.owrt, "feeds.conf.default"), "src-git packages https://example.com/p.git\n")
        write(os.path.join(self.cfg, "sources.txt"), "")

    def feeds_pre(self):
        env = dict(os.environ, OWRT_DIR=self.owrt, WORKSPACE=self.tmp, EXTRA_SOURCES="", OWRT_REF="v25.12.6")
        return subprocess.run(["bash", os.path.join(SCRIPTS, "openwrt-build.sh"), "feeds-pre"], capture_output=True,
                              text=True, env=env)

    def test_extra_script_runs_after_a_builtin_script_that_exits_early(self):
        # `set -e; exit 0` in the built-in script must not cut the profile's script short (why they are not merged)
        write(os.path.join(self.cfg, "diy-part1.sh"), "set -e\necho builtin >> order.txt\nexit 0\n")
        write(os.path.join(self.cfg, "diy-part1.extra.sh"), "echo extra >> order.txt\n")
        proc = self.feeds_pre()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(read(os.path.join(self.owrt, "order.txt")).split(), ["builtin", "extra"])

    def test_extra_script_alone_and_failure_propagates(self):
        write(os.path.join(self.cfg, "diy-part1.extra.sh"), "echo extra >> order.txt\nexit 3\n")
        proc = self.feeds_pre()
        self.assertNotEqual(proc.returncode, 0)  # a failing profile script fails the stage
        self.assertEqual(read(os.path.join(self.owrt, "order.txt")).split(), ["extra"])

    def test_no_diy_scripts_is_fine(self):
        self.assertEqual(self.feeds_pre().returncode, 0)


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


if __name__ == "__main__":
    unittest.main()
