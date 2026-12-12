"""Tests for the external kernel module tooling (scripts/kernel_ext.py, scripts/kernel_modules_build.sh).

Run from the repository root:   python3 -m unittest discover -s tests -v

The integration tests use the miniature kbuild in fakekernel.py (needs only bash, make, gcc and ld), so a module
problem such as "rc=0 but 0 .ko produced" (the Realtek rtl8189fs trap) is reproduced and verified in seconds
instead of after a multi-hour kernel compile on GitHub Actions.
"""
import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest

import fakekernel as fk

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")


def load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ke = load_module("kernel_ext", "kernel_ext.py")


class KbuildHintsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hints-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def mod(self, files):
        fk.add_module(self.tmp, "m", files)
        return os.path.join(self.tmp, "src", "m")

    def test_realtek_style_gets_config_symbol(self):
        res = ke.kbuild_hints(self.mod(fk.REALTEK_STYLE), "KCFLAGS=-Wno-error")
        self.assertEqual(res["extra"], ["CONFIG_RTL8189FS=m"])
        self.assertEqual(res["problems"], [])

    def test_plain_obj_m_needs_nothing(self):
        res = ke.kbuild_hints(self.mod(fk.PLAIN_OBJ_M), "")
        self.assertEqual(res["extra"], [])

    def test_symbol_already_in_make_args(self):
        res = ke.kbuild_hints(self.mod(fk.REALTEK_STYLE), "CONFIG_RTL8189FS=m")
        self.assertEqual(res["extra"], [])

    def test_kernel_config_decides_for_known_symbols(self):
        d = self.mod(fk.REALTEK_STYLE)
        res = ke.kbuild_hints(d, "", {"CONFIG_RTL8189FS": "m"})
        self.assertEqual(res["extra"], [])
        res = ke.kbuild_hints(d, "", {"CONFIG_RTL8189FS": "y"})
        self.assertEqual(res["extra"], [])
        self.assertEqual(res["problems"][0][0], "warn")

    def test_native_mode_adds_nothing(self):
        res = ke.kbuild_hints(self.mod(fk.REALTEK_STYLE), "@native")
        self.assertEqual(res["extra"], [])

    def test_wrong_subdir_is_an_error_with_suggestion(self):
        res = ke.kbuild_hints(self.mod(fk.WRONG_SUBDIR), "", root=os.path.join(self.tmp, "src", "m"))
        level, msg = res["problems"][0]
        self.assertEqual(level, "error")
        self.assertIn("src", msg)

    def test_native_style_makefile_without_obj_is_only_a_warning(self):
        res = ke.kbuild_hints(self.mod(fk.INDIRECT_NATIVE_ONLY), "")
        self.assertEqual(res["problems"][0][0], "warn")

    def test_no_makefile_is_an_error(self):
        os.makedirs(os.path.join(self.tmp, "empty"))
        res = ke.kbuild_hints(os.path.join(self.tmp, "empty"), "")
        self.assertEqual(res["problems"][0][0], "error")

    def test_kbuild_file_wins_over_makefile(self):
        d = self.mod({"Kbuild": "obj-$(CONFIG_AMNEZIAWG) := amnez.o\n", "Makefile": "all:\n\t@true\n"})
        self.assertEqual(ke.scan_kbuild(d)["primary"], "Kbuild")
        self.assertEqual(ke.kbuild_hints(d, "")["extra"], ["CONFIG_AMNEZIAWG=m"])


@unittest.skipUnless(all(shutil.which(t) for t in ("make", "gcc", "ld", "bash")),
                     "needs bash, make, gcc and ld")
class BuildScriptTest(unittest.TestCase):
    """kernel_modules_build.sh against the miniature kbuild."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix="extbuild-")
        cls.ext = os.path.join(cls.root, "ext")
        fk.make_kernel(cls.root)
        modules = {
            "rtl8189fs": (fk.REALTEK_STYLE, "||"),
            "hello": (fk.PLAIN_OBJ_M, "||KCFLAGS=-Wno-error"),
            "indirect": (fk.INDIRECT_NATIVE_ONLY, "||"),
            "broken": (fk.COMPILE_ERROR, "||"),
            "werror": (fk.WERROR_MODULE, "||KCFLAGS=-Wno-error"),
            "subdirmod": (fk.WRONG_SUBDIR, "||"),
            "amnez": (fk.AMNEZIA_STYLE, "|src|@native @ksrc=kernel"),
        }
        lines = []
        for name, (files, extra) in modules.items():
            fk.add_module(cls.ext, name, files)
            ref_subdir_margs = extra.split("|")  # "", subdir, margs
            subdir = ref_subdir_margs[1] if len(ref_subdir_margs) > 1 else ""
            margs = ref_subdir_margs[2] if len(ref_subdir_margs) > 2 else ""
            lines.append(f"{name}|local|x||{subdir}|{margs}|yes||")
        os.makedirs(cls.ext, exist_ok=True)
        with open(os.path.join(cls.ext, "modules.list"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        shutil.copy(os.path.join(SCRIPTS, "kernel_ext.py"), cls.ext)
        subprocess.run(["python3", os.path.join(SCRIPTS, "kernel_ext.py"), "plan", "--ext", cls.ext,
                        "--trees", os.path.join(cls.root, "kernel")], check=True, capture_output=True)
        env = dict(os.environ, KSRC_ROOT=os.path.join(cls.root, "kernel"), EXT_DIR=cls.ext, SIGN="-test",
                   TOOLCHAIN="gcc", JOBS="2", EXT_ALLOW_FAIL="true", TOOLCHAIN_ROOT=os.path.join(cls.root, "none"))
        cls.proc = subprocess.run(["bash", os.path.join(SCRIPTS, "kernel_modules_build.sh")], env=env,
                                  capture_output=True, text=True)
        results = {}
        with open(os.path.join(cls.ext, "results.txt"), encoding="utf-8") as fh:
            for line in fh:
                st, _kv, name, mode, detail = line.rstrip("\n").split("|", 4)
                results[name] = (st, mode, detail)
        cls.results = results

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def ko(self, name):
        return os.path.join(self.ext, "stage", "6.12.121-test", "extra", name)

    def test_script_survives_failures_when_skip_is_allowed(self):
        self.assertEqual(self.proc.returncode, 0, self.proc.stdout[-2000:] + self.proc.stderr[-2000:])

    def test_rtl8189fs_trap_is_fixed(self):
        """Realtek-style Makefile: obj-$(CONFIG_RTL8189FS) only works with CONFIG_RTL8189FS=m."""
        st, mode, detail = self.results["rtl8189fs"]
        self.assertEqual(st, "ok", self.proc.stdout[-3000:])
        self.assertEqual(detail, "8189fs")
        self.assertTrue(os.path.isfile(os.path.join(self.ko("rtl8189fs"), "8189fs.ko")))
        self.assertIn("CONFIG_RTL8189FS=m", self.proc.stdout)

    def test_plain_module_builds_with_kbuild(self):
        self.assertEqual(self.results["hello"][:2], ("ok", "kbuild"))

    def test_native_fallback_rescues_a_silent_noop(self):
        st, mode, _ = self.results["indirect"]
        self.assertEqual((st, mode), ("ok", "kbuild -> native fallback"))
        self.assertTrue(os.path.isfile(os.path.join(self.ko("indirect"), "foo.ko")))

    def test_native_with_ksrc_symlink(self):
        self.assertEqual(self.results["amnez"][:2], ("ok", "native"))
        # the symlink into the kernel tree must never make the cleanup touch the kernel tree itself
        self.assertTrue(os.path.isfile(os.path.join(self.root, "kernel", "linux-6.12.y", "Module.symvers")))

    def test_real_compile_error_fails_with_advice(self):
        self.assertEqual(self.results["broken"][0], "fail")
        hint = os.path.join(self.ext, "logs", "6.12.121-test-broken.hint")
        self.assertTrue(os.path.isfile(hint))
        self.assertTrue(os.path.isfile(hint[:-5] + ".log"))

    def test_werror_in_module_kbuild_gets_the_right_advice(self):
        """KCFLAGS=-Wno-error does not help when the module's own ccflags-y adds -Werror."""
        self.assertEqual(self.results["werror"][0], "fail")
        with open(os.path.join(self.ext, "logs", "6.12.121-test-werror.hint"), encoding="utf-8") as fh:
            hint = fh.read()
        self.assertIn("KCFLAGS=-Wno-error", hint)
        self.assertIn("ccflags-y", hint)

    def test_wrong_subdir_fails_and_suggests_the_right_one(self):
        self.assertEqual(self.results["subdirmod"][0], "fail")
        with open(os.path.join(self.ext, "logs", "6.12.121-test-subdirmod.hint"), encoding="utf-8") as fh:
            self.assertIn("src", fh.read())

    def test_failed_modules_are_listed_and_not_staged(self):
        with open(os.path.join(self.ext, "failed.txt"), encoding="utf-8") as fh:
            failed = fh.read()
        self.assertIn("broken", failed)
        self.assertIn("subdirmod", failed)
        self.assertFalse(os.path.exists(self.ko("broken")))
        self.assertNotIn("rtl8189fs", failed)

    def test_manifest_lists_only_successful_modules(self):
        with open(os.path.join(self.ext, "stage", "6.12.121-test", "manifest.txt"), encoding="utf-8") as fh:
            names = {ln.split("|")[0] for ln in fh if ln.strip()}
        self.assertEqual(names, {"rtl8189fs", "hello", "indirect", "amnez"})


class PreflightTest(unittest.TestCase):
    def test_preflight_rejects_wrong_subdir_and_accepts_realtek_style(self):
        tmp = tempfile.mkdtemp(prefix="preflight-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        ws, ext = os.path.join(tmp, "ws"), os.path.join(tmp, "ext")
        os.makedirs(ext)
        fk.add_module(os.path.join(ws, "config", "kernel"), "x", {})  # makes the folder tree
        for name, files in (("rtl8189fs", fk.REALTEK_STYLE), ("subdirmod", fk.WRONG_SUBDIR)):
            for rel, text in files.items():
                fk.write(os.path.join(ws, "config", "kernel", "external", name, rel), text)
        with open(os.path.join(ext, "modules.list"), "w", encoding="utf-8") as fh:
            fh.write("rtl8189fs|local|config/kernel/external/rtl8189fs||||yes||\n"
                     "subdirmod|local|config/kernel/external/subdirmod||||yes||\n")
        cmd = ["python3", os.path.join(SCRIPTS, "kernel_ext.py"), "preflight", "--ext", ext, "--series", "6.12.y",
               "--workspace", ws]
        stop = subprocess.run(cmd + ["--on-fail", "stop"], capture_output=True, text=True)
        self.assertNotEqual(stop.returncode, 0)
        self.assertIn("subdirmod", stop.stdout)
        self.assertIn("CONFIG_RTL8189FS=m", stop.stdout)
        skip = subprocess.run(cmd + ["--on-fail", "skip"], capture_output=True, text=True)
        self.assertEqual(skip.returncode, 0)
        with open(os.path.join(ext, "modules.list"), encoding="utf-8") as fh:
            self.assertNotIn("subdirmod", fh.read())


if __name__ == "__main__":
    unittest.main()
