"""Tests for scripts/config_profile.py (external config profile) and the changes around it:
the single `signature` input, `config_profile` / `openwrt_size` validation, the fingerprint, the run
description and the structure of the workflows.

The profile "repository" is a real local Git repository: `url.<base>.insteadOf` makes
https://github.com/USER/REPO resolve to a directory under a temp folder, so `fetch` runs unmodified.

Run from the repository root:   python3 -m unittest discover -s tests -v
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
sys.path.insert(0, SCRIPTS)
import config_profile  # noqa: E402


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)
    if mode:
        os.chmod(path, mode)


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def script(name, *args, env=None, cwd=None):
    return subprocess.run([sys.executable, os.path.join(SCRIPTS, name), *args], capture_output=True, text=True,
                          env=env or os.environ, cwd=cwd)


class ParseUrlTest(unittest.TestCase):
    def test_accepted_forms(self):
        cases = {
            "https://github.com/me/prof": ("me", "prof", "", ""),
            "https://github.com/me/prof.git": ("me", "prof", "", ""),
            "https://github.com/me/prof/": ("me", "prof", "", ""),
            "https://github.com/me/prof@main": ("me", "prof", "main", ""),
            "https://github.com/me/prof@v1.2.3": ("me", "prof", "v1.2.3", ""),
            "https://github.com/me/prof@feature/x": ("me", "prof", "feature/x", ""),
            "https://github.com/me/prof:profiles/s905x3": ("me", "prof", "", "profiles/s905x3"),
            "https://github.com/me/prof@dev:profiles/a/": ("me", "prof", "dev", "profiles/a"),
            "  https://github.com/me/prof@dev  ": ("me", "prof", "dev", ""),
        }
        for text, (owner, repo, ref, subdir) in cases.items():
            info = config_profile.parse_profile_url(text)
            self.assertEqual((info["owner"], info["repo"], info["ref"], info["subdir"]), (owner, repo, ref, subdir), text)
            self.assertEqual(info["clone_url"], f"https://github.com/{owner}/{repo}")

    def test_rejected_forms(self):
        for text in ("", "http://github.com/me/prof", "https://gitlab.com/me/prof", "https://github.com/me",
                     "https://github.com/me/prof@", "https://github.com/me/prof:", "git@github.com:me/prof.git",
                     "https://github.com/me/prof@-evil", "https://github.com/me/prof@a..b",
                     "https://github.com/me/prof@a b", "https://github.com/me/prof:/abs",
                     "https://github.com/me/prof:../x", "https://github.com/me/prof:a/../b",
                     "https://github.com/me/prof:a b", "https://github.com/me/prof@a:b:c",
                     "https://github.com/-me/prof", "https://github.com/me/.."):
            with self.assertRaises(ValueError, msg=text):
                config_profile.parse_profile_url(text)

    def test_browser_url_gets_a_hint(self):
        with self.assertRaises(ValueError) as ctx:
            config_profile.parse_profile_url("https://github.com/me/prof/tree/main/x")
        self.assertIn("@branch", str(ctx.exception))


class GitCase(unittest.TestCase):
    """Local 'GitHub': repos live in <base>/<owner>/<repo>."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="profile-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.hub = os.path.join(self.tmp, "hub")
        self.env = dict(os.environ, GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.file://{self.hub}/.insteadOf",
                        GIT_CONFIG_VALUE_0="https://github.com/", GIT_TERMINAL_PROMPT="0",
                        GITHUB_OUTPUT=os.path.join(self.tmp, "output.txt"))
        self.env.pop("GITHUB_WORKSPACE", None)

    def git(self, repo, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false",
                               "-C", repo, *args], check=True, capture_output=True, text=True).stdout.strip()

    def make_repo(self, files, name="prof", branch="main"):
        repo = os.path.join(self.hub, "me", name)
        os.makedirs(repo)
        subprocess.run(["git", "init", "-q", "-b", branch, repo], check=True)
        self.commit(repo, files)
        return repo

    def commit(self, repo, files, message="update"):
        for rel, text in files.items():
            write(os.path.join(repo, rel), text)
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", message)
        return self.git(repo, "rev-parse", "HEAD")

    def workspace(self, name="ws"):
        ws = os.path.join(self.tmp, name)
        shutil.rmtree(ws, ignore_errors=True)
        cfg = os.path.join(ws, "config")
        write(os.path.join(cfg, "openwrt", "seed.config"), "CONFIG_A=y\n")
        write(os.path.join(cfg, "openwrt", "packages.txt"), "luci\n")  # no trailing "\n" issue tested separately
        write(os.path.join(cfg, "openwrt", "sources.txt"), "feed base https://example.com/base.git")
        write(os.path.join(cfg, "openwrt", "diy-part1.sh"), "set -e\necho base1\nexit 0\n")
        write(os.path.join(cfg, "openwrt", "diy-part2.sh"), "echo base2\n")
        write(os.path.join(cfg, "openwrt", "files", "etc", "keep.conf"), "keep\n")
        write(os.path.join(cfg, "openwrt", "files", "etc", "uci-defaults", "10-base"), "# base\n", 0o755)
        write(os.path.join(cfg, "image-files", "etc", "banner"), "base\n")
        write(os.path.join(cfg, "kernel", "config.fragment"), "CONFIG_K=y\n")
        write(os.path.join(cfg, "kernel", "modules.txt"), "mod1|https://example.com/m1.git\n")
        write(os.path.join(cfg, "kernel", "modules-remove.txt"), "")
        write(os.path.join(cfg, "kernel", "patches", "README.md"), "base\n")
        write(os.path.join(cfg, "kernel", "external", "README.md"), "base\n")
        return ws

    def fetch(self, url, out=None):
        out = out or os.path.join(self.tmp, "snap.tar.gz")
        return script("config_profile.py", "fetch", "--url", url, "--out", out, env=self.env), out

    def apply(self, archive, ws, kernel_mode="compile"):
        return script("config_profile.py", "apply", "--archive", archive, "--workspace", ws,
                      "--kernel-mode", kernel_mode, env=self.env)

    def run_ok(self, url, ws=None, kernel_mode="compile"):
        proc, out = self.fetch(url)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        ws = ws or self.workspace()
        proc = self.apply(out, ws, kernel_mode)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return ws, proc


FULL_PROFILE = {
    "profile.env": "# comment\nMODE=append\n",
    "openwrt/seed.config": "CONFIG_B=y",
    "openwrt/packages.txt": "luci-app-x\n-ppp\n",
    "openwrt/sources.txt": "feed extra https://example.com/extra.git\n",
    "openwrt/diy-part1.sh": "echo profile1\nexit 0\n",
    "openwrt/diy-part2.sh": "echo profile2\n",
    "openwrt/files/etc/profile.conf": "p\n",
    "openwrt/files/etc/uci-defaults/20-profile": "# profile\n",
    "image-files/etc/banner": "profile\n",
    "image-files/etc/uci-defaults/30-img": "# img\n",
    "kernel/config.fragment": "CONFIG_P=m\n",
    "kernel/modules.txt": "mod2|https://example.com/m2.git\n",
    "kernel/modules-remove.txt": "oldmod\n",
    "kernel/patches/fix.patch": "--- a\n+++ b\n",
    "kernel/external/drv/Makefile": "obj-m += drv.o\n",
}


class AppendModeTest(GitCase):
    def test_text_files_are_appended_with_a_newline_separator(self):
        self.make_repo(FULL_PROFILE)
        ws, _ = self.run_ok("https://github.com/me/prof")
        cfg = os.path.join(ws, "config")
        packages = read(os.path.join(cfg, "openwrt", "packages.txt"))
        self.assertTrue(packages.startswith("luci\n"))
        self.assertIn("\nluci-app-x\n-ppp\n", packages)
        self.assertTrue(packages.endswith("\n"))
        # the base file had no trailing newline: the last base line must not be glued to the profile
        sources = read(os.path.join(cfg, "openwrt", "sources.txt"))
        self.assertIn("feed base https://example.com/base.git\n", sources)
        self.assertIn("feed extra https://example.com/extra.git\n", sources)
        self.assertEqual(read(os.path.join(cfg, "openwrt", "seed.config")).splitlines()[-1], "CONFIG_B=y")
        self.assertIn("CONFIG_P=m", read(os.path.join(cfg, "kernel", "config.fragment")))
        self.assertIn("CONFIG_K=y", read(os.path.join(cfg, "kernel", "config.fragment")))
        self.assertIn("mod2|", read(os.path.join(cfg, "kernel", "modules.txt")))
        self.assertEqual(read(os.path.join(cfg, "kernel", "modules-remove.txt")), "oldmod\n")

    def test_diy_scripts_are_not_merged_but_kept_separate(self):
        self.make_repo(FULL_PROFILE)
        ws, _ = self.run_ok("https://github.com/me/prof")
        cfg = os.path.join(ws, "config", "openwrt")
        self.assertEqual(read(os.path.join(cfg, "diy-part1.sh")), "set -e\necho base1\nexit 0\n")
        self.assertEqual(read(os.path.join(cfg, "diy-part2.sh")), "echo base2\n")
        self.assertEqual(read(os.path.join(cfg, "diy-part1.extra.sh")), "echo profile1\nexit 0\n")
        self.assertEqual(read(os.path.join(cfg, "diy-part2.extra.sh")), "echo profile2\n")

    def test_directories_are_merged_and_uci_defaults_become_executable(self):
        self.make_repo(FULL_PROFILE)
        ws, _ = self.run_ok("https://github.com/me/prof")
        cfg = os.path.join(ws, "config")
        self.assertEqual(read(os.path.join(cfg, "openwrt", "files", "etc", "keep.conf")), "keep\n")  # base kept
        self.assertEqual(read(os.path.join(cfg, "openwrt", "files", "etc", "profile.conf")), "p\n")
        self.assertEqual(read(os.path.join(cfg, "image-files", "etc", "banner")), "profile\n")  # profile wins
        self.assertTrue(os.path.isfile(os.path.join(cfg, "kernel", "patches", "README.md")))
        self.assertTrue(os.path.isfile(os.path.join(cfg, "kernel", "patches", "fix.patch")))
        self.assertTrue(os.path.isfile(os.path.join(cfg, "kernel", "external", "drv", "Makefile")))
        for rel in ("openwrt/files/etc/uci-defaults/20-profile", "image-files/etc/uci-defaults/30-img"):
            self.assertTrue(os.access(os.path.join(cfg, rel), os.X_OK), rel)

    def test_mode_defaults_to_append_without_profile_env(self):
        files = dict(FULL_PROFILE)
        del files["profile.env"]
        self.make_repo(files)
        proc, out = self.fetch("https://github.com/me/prof")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with tarfile.open(out) as tar:
            meta = json.load(tar.extractfile("profile.json"))
        self.assertEqual(meta["mode"], "append")
        self.assertNotIn("profile.env", meta["items"])

    def test_outputs_for_the_workflow(self):
        repo = self.make_repo(FULL_PROFILE)
        proc, _ = self.fetch("https://github.com/me/prof")
        self.assertEqual(proc.returncode, 0)
        outputs = read(self.env["GITHUB_OUTPUT"])
        self.assertIn("mode=append", outputs)
        self.assertIn(f"commit={self.git(repo, 'rev-parse', 'HEAD')}", outputs)
        self.assertIn("openwrt/packages.txt", outputs)


class ReplaceModeTest(GitCase):
    def test_present_files_and_directories_replace_their_counterparts(self):
        self.make_repo({
            "profile.env": "MODE=replace\n",
            "openwrt/packages.txt": "only-this\n",
            "openwrt/diy-part1.sh": "echo replaced\n",
            "openwrt/files/etc/new.conf": "new\n",
            "kernel/patches/new.patch": "p\n",
        })
        ws, _ = self.run_ok("https://github.com/me/prof")
        cfg = os.path.join(ws, "config")
        self.assertEqual(read(os.path.join(cfg, "openwrt", "packages.txt")), "only-this\n")
        self.assertEqual(read(os.path.join(cfg, "openwrt", "diy-part1.sh")), "echo replaced\n")
        self.assertFalse(os.path.exists(os.path.join(cfg, "openwrt", "diy-part1.extra.sh")))
        # the whole directory is replaced ...
        self.assertFalse(os.path.exists(os.path.join(cfg, "openwrt", "files", "etc", "keep.conf")))
        self.assertTrue(os.path.isfile(os.path.join(cfg, "openwrt", "files", "etc", "new.conf")))
        self.assertFalse(os.path.exists(os.path.join(cfg, "kernel", "patches", "README.md")))
        # ... and what the profile does not mention is untouched
        self.assertEqual(read(os.path.join(cfg, "openwrt", "seed.config")), "CONFIG_A=y\n")
        self.assertEqual(read(os.path.join(cfg, "openwrt", "diy-part2.sh")), "echo base2\n")
        self.assertTrue(os.path.isfile(os.path.join(cfg, "image-files", "etc", "banner")))
        self.assertTrue(os.path.isfile(os.path.join(cfg, "kernel", "external", "README.md")))

    def test_invalid_mode_is_an_error(self):
        self.make_repo({"profile.env": "MODE=merge\n", "openwrt/packages.txt": "x\n"})
        proc, _ = self.fetch("https://github.com/me/prof")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("MODE", proc.stderr)


class SnapshotTest(GitCase):
    def test_force_push_after_the_snapshot_changes_nothing(self):
        repo = self.make_repo({"openwrt/packages.txt": "from-first-commit\n"})
        proc, archive = self.fetch("https://github.com/me/prof")
        self.assertEqual(proc.returncode, 0)
        # the owner force-pushes while the build is running
        self.git(repo, "checkout", "-q", "--orphan", "rewritten")
        self.commit(repo, {"openwrt/packages.txt": "from-rewritten-history\n"})
        self.git(repo, "branch", "-q", "-M", "main")
        ws1, ws2 = self.workspace("ws1"), self.workspace("ws2")  # two "jobs", each with a fresh checkout
        self.assertEqual(self.apply(archive, ws1).returncode, 0)
        self.assertEqual(self.apply(archive, ws2).returncode, 0)
        for ws in (ws1, ws2):  # every job sees the same bytes, none contacts the repository
            text = read(os.path.join(ws, "config", "openwrt", "packages.txt"))
            self.assertIn("from-first-commit", text)
            self.assertNotIn("rewritten", text)

    def test_apply_needs_no_network_or_git(self):
        self.make_repo({"openwrt/packages.txt": "x\n"})
        _, archive = self.fetch("https://github.com/me/prof")
        env = dict(self.env, PATH="/nonexistent")  # no git on PATH
        proc = subprocess.run([sys.executable, os.path.join(SCRIPTS, "config_profile.py"), "apply", "--archive", archive,
                               "--workspace", self.workspace()], capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class SourceSelectionTest(GitCase):
    def test_ref_and_subdir(self):
        repo = self.make_repo({"openwrt/packages.txt": "main-pkg\n"})
        self.git(repo, "checkout", "-q", "-b", "dev")
        self.commit(repo, {"openwrt/packages.txt": "dev-pkg\n", "profiles/a/openwrt/packages.txt": "sub-dev\n"})
        self.git(repo, "tag", "v1")
        self.git(repo, "checkout", "-q", "main")
        for url, expect in (("https://github.com/me/prof", "main-pkg"),
                            ("https://github.com/me/prof@dev", "dev-pkg"),
                            ("https://github.com/me/prof@v1", "dev-pkg"),
                            ("https://github.com/me/prof@dev:profiles/a", "sub-dev")):
            ws, _ = self.run_ok(url)
            self.assertIn(expect, read(os.path.join(ws, "config", "openwrt", "packages.txt")), url)

    def test_unknown_ref_and_missing_subdir_are_clear_errors(self):
        self.make_repo({"openwrt/packages.txt": "x\n"})
        proc, _ = self.fetch("https://github.com/me/prof@nope")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("gagal clone", proc.stderr)
        proc, _ = self.fetch("https://github.com/me/prof:missing")
        self.assertIn("subdir", proc.stderr)
        proc, _ = self.fetch("https://github.com/me/absent")
        self.assertNotEqual(proc.returncode, 0)


class ContentChecksTest(GitCase):
    def test_nothing_recognised_is_an_error_and_typos_are_warned(self):
        self.make_repo({"README.md": "hi\n", "openwrt/package.txt": "typo\n"})
        proc, _ = self.fetch("https://github.com/me/prof")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("tidak ada isi profil", proc.stderr)
        self.assertIn("openwrt/package.txt", proc.stdout)  # warned about the misspelt name

    def test_symlinked_entry_points_are_rejected(self):
        repo = self.make_repo({"openwrt/packages.txt": "x\n", "secret.txt": "s\n"})
        os.symlink("../secret.txt", os.path.join(repo, "openwrt", "seed.config"))
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "link")
        proc, _ = self.fetch("https://github.com/me/prof")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("seed.config", proc.stderr)

    def test_symlinks_inside_overlays_are_preserved_not_followed(self):
        repo = self.make_repo({"openwrt/files/etc/real": "r\n"})
        os.symlink("/tmp/localtime", os.path.join(repo, "openwrt", "files", "etc", "localtime"))
        os.symlink("/etc/passwd", os.path.join(repo, "openwrt", "files", "etc", "leak"))
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "links")
        ws, _ = self.run_ok("https://github.com/me/prof")
        etc = os.path.join(ws, "config", "openwrt", "files", "etc")
        self.assertTrue(os.path.islink(os.path.join(etc, "localtime")))
        self.assertEqual(os.readlink(os.path.join(etc, "leak")), "/etc/passwd")  # a link, not the runner's file

    def test_crlf_and_bom_are_normalised(self):
        self.make_repo({"openwrt/packages.txt": "\ufefffoo\r\nbar\r\n", "openwrt/diy-part2.sh": "echo x\r\n",
                        "openwrt/files/etc/uci-defaults/10-win": "# a\r\n"})
        ws, _ = self.run_ok("https://github.com/me/prof")
        cfg = os.path.join(ws, "config", "openwrt")
        with open(os.path.join(cfg, "packages.txt"), "rb") as fh:
            self.assertNotIn(b"\r", fh.read())
        self.assertNotIn("\ufeff", read(os.path.join(cfg, "packages.txt")))
        with open(os.path.join(cfg, "diy-part2.extra.sh"), "rb") as fh:
            self.assertEqual(fh.read(), b"echo x\n")
        with open(os.path.join(cfg, "files", "etc", "uci-defaults", "10-win"), "rb") as fh:
            self.assertEqual(fh.read(), b"# a\n")

    @unittest.skipUnless(shutil.which("bash"), "bash required")
    def test_syntax_error_in_a_diy_script_fails_fast(self):
        self.make_repo({"openwrt/diy-part1.sh": "if then fi (\n"})
        proc, _ = self.fetch("https://github.com/me/prof")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("diy-part1.sh", proc.stderr)

    def test_kernel_folder_is_reported_as_ignored_outside_compile_mode(self):
        self.make_repo({"kernel/modules.txt": "m|https://example.com/m.git\n", "openwrt/packages.txt": "x\n"})
        _, proc = self.run_ok("https://github.com/me/prof", kernel_mode="ophub")
        self.assertIn("kernel_mode=ophub", proc.stdout)

    def test_a_folder_in_the_base_repo_cannot_be_overwritten_by_a_profile_file(self):
        self.make_repo({"openwrt/files/etc/keep.conf/x": "now a directory in the profile\n"})
        proc, archive = self.fetch("https://github.com/me/prof")
        self.assertEqual(proc.returncode, 0)
        ws = self.workspace()  # keep.conf is a FILE here, a directory in the profile: the profile wins cleanly
        self.assertEqual(self.apply(archive, ws).returncode, 0)
        self.assertTrue(os.path.isfile(os.path.join(ws, "config", "openwrt", "files", "etc", "keep.conf", "x")))


class FingerprintTest(GitCase):
    def fingerprint(self, ws):
        shutil.copytree(SCRIPTS, os.path.join(ws, "scripts"), dirs_exist_ok=True)
        env = dict(os.environ, OWRT_REF="v25.12.6", OWRT_SHA="abc", REPO_SLUG="me/repo", KERNEL_MODE="compile")
        proc = script("rootfs_cache.py", "fingerprint", "--workspace", ws, "--offline", env=env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return re.search(r"rootfs fingerprint: (\w+)", proc.stdout).group(1), proc.stdout

    def test_extra_diy_scripts_change_the_fingerprint(self):
        base = self.workspace()
        fp0, _ = self.fingerprint(base)
        self.make_repo({"openwrt/diy-part2.sh": "echo profile2\n"})
        with_profile, _ = self.run_ok("https://github.com/me/prof")
        fp1, out = self.fingerprint(with_profile)
        self.assertNotEqual(fp0, fp1)
        self.assertIn("diy2_extra", out)
        self.assertNotIn("diy1_extra", out)
        edited = self.commit(os.path.join(self.hub, "me", "prof"), {"openwrt/diy-part2.sh": "echo changed\n"})
        self.assertTrue(edited)
        with_edit, _ = self.run_ok("https://github.com/me/prof")
        self.assertNotEqual(fp1, self.fingerprint(with_edit)[0])

    def test_profile_changes_outside_the_rootfs_do_not_change_it(self):
        repo = self.make_repo({"openwrt/packages.txt": "x\n", "kernel/modules.txt": "m|https://e.com/m.git\n"})
        first, _ = self.run_ok("https://github.com/me/prof")
        fp1 = self.fingerprint(first)[0]
        self.commit(repo, {"kernel/modules.txt": "m|https://e.com/other.git\n", "image-files/etc/x": "1\n"})
        second, _ = self.run_ok("https://github.com/me/prof")
        self.assertEqual(fp1, self.fingerprint(second)[0])

    def test_dangling_and_directory_symlinks_do_not_crash_the_fingerprint(self):
        ws = self.workspace()
        etc = os.path.join(ws, "config", "openwrt", "files", "etc")
        os.symlink("/tmp/does-not-exist-on-the-runner", os.path.join(etc, "localtime"))
        os.symlink("real-dir", os.path.join(etc, "linkdir"))
        fp1, _ = self.fingerprint(ws)
        os.unlink(os.path.join(etc, "localtime"))
        os.symlink("/tmp/another-target", os.path.join(etc, "localtime"))
        self.assertNotEqual(fp1, self.fingerprint(ws)[0])  # the link target is part of the content


class CheckInputsTest(unittest.TestCase):
    def run_check(self, kind="image", **inputs):
        tmp = tempfile.mkdtemp(prefix="check-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("IN_")}
        env.update(GITHUB_OUTPUT=os.path.join(tmp, "out"), GITHUB_STEP_SUMMARY=os.path.join(tmp, "sum"),
                   GITHUB_REPOSITORY="me/repo", SERIES_BRANCH="openwrt-25.12", ALL_KERNEL_VERSIONS="6.12.y 6.18.y")
        env.update({"IN_" + k.upper(): v for k, v in inputs.items()})
        proc = script("check_inputs.py", kind, env=env)
        outputs = {}
        self.summary = read(env["GITHUB_STEP_SUMMARY"]) if os.path.exists(env["GITHUB_STEP_SUMMARY"]) else ""
        if os.path.exists(env["GITHUB_OUTPUT"]):
            for line in read(env["GITHUB_OUTPUT"]).splitlines():
                key, _, value = line.partition("=")
                outputs[key] = value
        return proc, outputs

    BASE = dict(kernel_mode="ophub", openwrt_kernel="6.12.y", openwrt_board="s905x3")

    def test_one_signature_names_kernel_and_image(self):
        for raw, sign, builder in (("", "-custom", "custom"), ("nama", "-nama", "nama"),
                                   ("-nama", "-nama", "nama"), ("my name", "-my-name", "my-name"),
                                   ("rel_1.2", "-rel_1.2", "rel_1.2")):
            proc, out = self.run_check(signature=raw, **self.BASE)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual((out["kernel_sign"], out["builder"]), (sign, builder), raw)

    def test_signature_is_not_a_compile_only_option(self):
        proc, _ = self.run_check(signature="mine", **self.BASE)  # kernel_mode=ophub: used for the image banner only
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_bad_signatures(self):
        for raw in ("a/b", "x" * 41, "na$me", ".hidden", "_x"):
            proc, _ = self.run_check(signature=raw, **self.BASE)
            self.assertEqual(proc.returncode, 1, raw)
            self.assertIn("signature", proc.stdout)

    def test_kernel_workflow_uses_the_same_signature(self):
        proc, out = self.run_check("kernel", signature="nama", kernel_version="6.12.y")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(out["sign"], "-nama")

    def test_config_profile_format(self):
        proc, _ = self.run_check(config_profile="https://github.com/me/prof@v1:sub", signature="x", **self.BASE)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("config_profile", self.summary)
        proc, _ = self.run_check(config_profile="github.com/me/prof", signature="x", **self.BASE)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("config_profile", proc.stdout)
        proc, _ = self.run_check("kernel", config_profile="https://example.com/x", kernel_version="6.12.y")
        self.assertEqual(proc.returncode, 1)

    def test_openwrt_size_matches_what_remake_accepts(self):
        for size, ok in (("", True), ("1024", True), ("2048", True), ("512/2048", True), ("256/1024", True),
                         ("512", False), ("1023", False), ("128/2048", False), ("512/512", False), ("abc", False),
                         ("512/", False)):
            proc, _ = self.run_check(openwrt_size=size, signature="x", **self.BASE)
            self.assertEqual(proc.returncode == 0, ok, size)


class DashArgumentTest(unittest.TestCase):
    """A bare value such as `-ppp` (the documented way to REMOVE something) used to crash argparse."""

    def test_extra_packages_and_config_starting_with_a_dash(self):
        tmp = tempfile.mkdtemp(prefix="dash-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        write(os.path.join(tmp, "seed"), "CONFIG_X=y\n")
        out = os.path.join(tmp, "out")
        proc = script("openwrt_config.py", "compose", "--seed", os.path.join(tmp, "seed"),
                      "--extra-packages=-ppp", "--extra-config=-CONFIG_X", "--out", out)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = read(out)
        self.assertIn("# CONFIG_PACKAGE_ppp is not set", text)
        self.assertIn("# CONFIG_X is not set", text)

    def test_kernel_config_spec_starting_with_a_dash(self):
        tmp = tempfile.mkdtemp(prefix="dash-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        write(os.path.join(tmp, "src", "config-6.12"), "CONFIG_BAR=y\n")
        proc = script("kernel_config.py", "apply", "--src", os.path.join(tmp, "src"), "--dst", os.path.join(tmp, "dst"),
                      "--spec=-CONFIG_BAR")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_no_call_passes_a_user_value_as_a_separate_argument(self):
        pattern = re.compile(r"--(spec|extra-packages|extra-config|custom|kernels|mode)\s+\"")
        offenders = []
        for folder in ("scripts", os.path.join(".github", "workflows"), os.path.join(".github", "actions")):
            for root, _dirs, files in os.walk(os.path.join(ROOT, folder)):
                for name in files:
                    path = os.path.join(root, name)
                    if name.endswith((".sh", ".yml", ".py")) and pattern.search(read(path)):
                        offenders.append(os.path.relpath(path, ROOT))
        self.assertEqual(offenders, [], "use --option=\"${VALUE}\" so a value starting with '-' is not read as an option")


class SourcesOverrideTest(unittest.TestCase):
    def test_a_later_feed_line_replaces_an_earlier_one(self):
        tmp = tempfile.mkdtemp(prefix="sources-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        write(os.path.join(tmp, "owrt", "feeds.conf.default"), "src-git packages https://example.com/packages.git\n")
        write(os.path.join(tmp, "sources.txt"), "feed amnezia https://example.com/old.git\n")
        proc = script("openwrt_config.py", "sources", "--owrt", os.path.join(tmp, "owrt"),
                      "--file", os.path.join(tmp, "sources.txt"),
                      "--spec=feed amnezia https://example.com/new.git main; feed other https://example.com/o.git")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        feeds = read(os.path.join(tmp, "owrt", "feeds.conf.default"))
        self.assertIn("src-git amnezia https://example.com/new.git;main", feeds)
        self.assertNotIn("old.git", feeds)
        self.assertEqual(feeds.count("src-git amnezia"), 1)
        self.assertIn("src-git other", feeds)


class RunSummaryTest(unittest.TestCase):
    def run_summary(self, kind, **env):
        tmp = tempfile.mkdtemp(prefix="summary-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        full = {k: v for k, v in os.environ.items() if not k.startswith(("IN_", "PLAN_", "PROFILE_"))}
        full.update(GITHUB_STEP_SUMMARY=os.path.join(tmp, "sum.md"))
        full.update(env)
        proc = script("run_summary.py", kind, env=full)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return read(os.path.join(tmp, "sum.md")), proc.stdout

    def test_image_summary_lists_only_what_was_filled_in(self):
        text, notice = self.run_summary(
            "image", IN_OPENWRT_RELEASE="latest-stable", IN_OPENWRT_BOARD="s905x3", IN_KERNEL_MODE="compile",
            IN_OPENWRT_KERNEL="6.12.y", IN_KERNEL_USAGE="stable", IN_SIGNATURE="nama", PLAN_SIGNATURE="nama",
            PLAN_REF="v25.12.6", PLAN_SHA="0123456789abcdef", PLAN_FP="aaaabbbbccccdddd", PLAN_CACHED="true",
            PLAN_BOARDS="1", IN_EXTRA_PACKAGES="luci-app-x -ppp pkg:m", IN_KERNEL_MODULES_EXTRA="m|https://e.com/m.git",
            IN_CONFIG_PROFILE="https://github.com/me/prof", PROFILE_MODE="append", PROFILE_COMMIT="f" * 40,
            PROFILE_ITEMS="openwrt/packages.txt kernel/modules.txt")
        for expected in ("aaaabbbbccccdddd", "dipakai ulang", "`-nama`", "**Paket ditambah:** `luci-app-x`",
                         "**Paket dihapus:** `ppp`", "(:m)", "kernel_modules_extra", "https://github.com/me/prof",
                         "MODE=append", "`kernel/modules.txt`", "Tidak diisi:", "`extra_config`"):
            self.assertIn(expected, text)
        self.assertNotIn("**extra_config**", text)  # empty inputs are summarised, not listed
        self.assertIn("::notice", notice)
        self.assertIn("rootfs aaaabbbbccccdddd", notice)

    def test_nothing_filled_in(self):
        text, _ = self.run_summary("image", IN_SIGNATURE="custom", IN_KERNEL_MODE="ophub", PLAN_REF="v25.12.6")
        self.assertIn("tidak dipakai", text)  # no profile
        self.assertNotIn("kernel_modules_extra", text)  # kernel customisation is irrelevant for kernel_mode=ophub

    def test_check_only_banner_and_kernel_report(self):
        text, notice = self.run_summary("kernel", IN_CHECK_ONLY="true", IN_KERNEL_VERSION="6.18.y", IN_SIGNATURE="-x",
                                        IN_KERNEL_USAGE="stable", PLAN_SIGNATURE="-x")
        self.assertIn("MODE CEK SAJA", text)
        self.assertIn("`uname -r` berakhiran `-x`", text)
        self.assertIn("kernel_stable", notice)


class WorkflowShapeTest(unittest.TestCase):
    def workflow(self, name):
        return read(os.path.join(ROOT, ".github", "workflows", name))

    def input_names(self, text):
        block = text.split("  workflow_dispatch:\n    inputs:\n", 1)[1].split("\nenv:\n", 1)[0].split("\npermissions:\n", 1)[0]
        return re.findall(r"^      ([a-z_]+):\n        description:", block, re.M)

    def test_input_counts_and_the_new_inputs(self):
        build = self.input_names(self.workflow("build-openwrt-image.yml"))
        kernel = self.input_names(self.workflow("compile-kernel.yml"))
        self.assertLessEqual(len(build), 25, "GitHub allows at most 25 workflow_dispatch inputs")
        for names in (build, kernel):
            self.assertEqual(names.count("config_profile"), 1)
            self.assertEqual(names.count("signature"), 1)
            self.assertNotIn("kernel_sign", names)
        self.assertNotIn("builder_name", build)

    def test_every_input_used_is_declared_and_every_declared_input_is_used(self):
        for name in ("build-openwrt-image.yml", "compile-kernel.yml", "delete-older-releases-workflows.yml"):
            text = self.workflow(name)
            declared = set(self.input_names(text))
            used = set(re.findall(r"\binputs\.(\w+)", text))
            self.assertEqual(used - declared, set(), f"{name}: inputs used but not declared")
            self.assertEqual(declared - used, set(), f"{name}: inputs declared but never used")

    def test_every_job_output_that_is_referenced_exists(self):
        for name in ("build-openwrt-image.yml", "compile-kernel.yml"):
            text = self.workflow(name)
            jobs = "\n" + text.split("\njobs:\n", 1)[1]
            for job, output in sorted(set(re.findall(r"needs\.([\w-]+)\.outputs\.(\w+)", text))):
                block = jobs.split(f"\n  {job}:\n", 1)[1]
                block = re.split(r"\n  [\w-]+:\n", block, 1)[0]
                outputs = block.split("    outputs:\n", 1)[1].split("    steps:\n", 1)[0]
                self.assertRegex(outputs, rf"(?m)^      {output}: ", f"{name}: needs.{job}.outputs.{output}")

    def test_descriptions_are_in_the_basic_group(self):
        for name in ("build-openwrt-image.yml", "compile-kernel.yml"):
            text = self.workflow(name)
            for key in ("signature", "config_profile"):
                self.assertRegex(text, rf'      {key}:\n        description: "\[DASAR\] ')

    def test_run_names_are_set_and_differ_from_the_workflow_names(self):
        for name in ("build-openwrt-image.yml", "compile-kernel.yml"):
            text = self.workflow(name)
            self.assertRegex(text, r"(?m)^run-name: ")
            self.assertIn("inputs.signature", text.split("run-name:", 1)[1].splitlines()[0])

    def test_release_uploads_never_reset_the_release_metadata(self):
        for name in os.listdir(os.path.join(ROOT, ".github", "workflows")):
            self.assertNotRegex(self.workflow(name), r"allow_updates:\s*true", name)

    def test_profile_snapshot_lifecycle(self):
        build, kernel = self.workflow("build-openwrt-image.yml"), self.workflow("compile-kernel.yml")
        for text in (build, kernel):
            self.assertIn("name: config-profile", text)
            self.assertIn("retention-days: 1", text)
            self.assertEqual(text.count("config_profile.py fetch"), 1)  # cloned exactly once per run
        # build: applied before the fingerprint, cleaned up inside the existing finalize job
        self.assertLess(build.index("Apply config profile"), build.index("Rootfs fingerprint"))
        self.assertNotRegex(build, r"(?m)^  cleanup:")
        finalize = build.split("\n  finalize:\n", 1)[1]
        self.assertIn("inputs.config_profile != '' && needs.package.result == 'success'", finalize)
        # kernel: small closing job
        cleanup = kernel.split("\n  cleanup:\n", 1)[1]
        self.assertIn("needs.build.result == 'success'", cleanup)
        for job in ("check-kernel", "kernel", "rootfs", "package"):
            body = build.split(f"\n  {job}:\n", 1)[1].split("\n  #-----", 1)[0]
            self.assertIn("apply-profile", body, job)
        for job in ("check", "build"):
            body = kernel.split(f"\n  {job}:\n", 1)[1].split("\n  build:\n" if job == "check" else "\n  cleanup:\n", 1)[0]
            self.assertIn("apply-profile", body, job)

    def test_rootfs_job_does_not_hand_the_token_to_profile_scripts(self):
        build = self.workflow("build-openwrt-image.yml")
        body = build.split("\n  rootfs:\n", 1)[1].split("\n  #-----", 1)[0]
        job_env = body.split("    steps:\n", 1)[0]
        code = "\n".join(line for line in job_env.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("GH_TOKEN", code)
        self.assertIn("persist-credentials: false", body)

    def test_cleanup_workflow_protects_the_caches(self):
        text = self.workflow("delete-older-releases-workflows.yml")
        self.assertIn("uses: ophub/delete-releases-workflows@main", text)
        self.assertIn('default: "rootfs_cache/kernel_"', text)
        self.assertIn("'rootfs_cache/kernel_'", text)  # the scheduled run has no inputs
        for real_input in re.findall(r"^          ([a-z_]+): ", text.split("with:\n", 1)[1], re.M):
            self.assertIn(real_input, ("gh_token", "delete_releases", "releases_keep_latest", "releases_keep_keyword",
                                       "delete_tags", "delete_workflows", "workflows_keep_day", "workflows_keep_keyword"))


if __name__ == "__main__":
    unittest.main()
