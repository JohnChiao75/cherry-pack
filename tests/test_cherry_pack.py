"""Unit tests for cherry-pack (stdlib unittest only)."""

import importlib.util
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "cherry-pack"
spec = importlib.util.spec_from_loader("cherry_pack", SourceFileLoader("cherry_pack", str(MODULE_PATH)))
cp = importlib.util.module_from_spec(spec)
sys.modules["cherry_pack"] = cp
spec.loader.exec_module(cp)


class Completed:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def make_resolver(installed=("foo", "bar", "baz"), repo=("newpkg",), aur=("aurpkg",), noconfirm=False):
    resolver = cp.PackageResolver(installed, noconfirm)
    resolver._repo = set(repo)

    def aur_exists(pkg):
        return pkg in aur

    resolver._aur_exists = aur_exists
    return resolver


class ParseTests(unittest.TestCase):
    def test_comments_and_blank_lines_ignored(self):
        text = "\n# header\npick foo  # inline\n  drop bar  \n\nupdate baz\n"
        directives = cp.parse_manifest(text)
        self.assertEqual([(d.kind, d.pkg) for d in directives], [
            ("pick", "foo"), ("drop", "bar"), ("update", "baz"),
        ])
        self.assertEqual([d.line for d in directives], ["pick foo", "drop bar", "update baz"])

    def test_required_marker_ignored_and_drop_bang_supported(self):
        directives = cp.parse_manifest("pick glibc *\ndrop! foo\n")
        self.assertEqual([(d.kind, d.pkg, d.line) for d in directives], [
            ("pick", "glibc", "pick glibc"),
            ("drop!", "foo", "drop! foo"),
        ])

    def test_duplicate_identical_directive_is_deduplicated(self):
        directives = cp.parse_manifest("pick foo\npick foo\n")
        self.assertEqual(len(directives), 1)

    def test_conflicting_directives_raise(self):
        with self.assertRaises(cp.CherryPackError):
            cp.parse_manifest("pick foo\ndrop foo\n")

    def test_invalid_directives_raise(self):
        for bad in ("install foo\n", "update\n", "pick\n", "pick foo bar\n", "pick -bad\n"):
            with self.subTest(bad=bad), self.assertRaises(cp.CherryPackError):
                cp.parse_manifest(bad)


class JobDerivationTests(unittest.TestCase):
    def setUp(self):
        self.resolver = make_resolver()

    def test_install_drop_update_and_deletion_in_top_to_bottom_order(self):
        baseline = ["pick foo", "pick bar", "pick baz"]
        edited = cp.parse_manifest(
            "pick foo\npick newpkg\ndrop bar\nupdate baz\nupdate aurpkg\n"
        )
        jobs = cp.derive_jobs(baseline, edited, ["foo", "bar", "baz"], self.resolver, False)
        # Deletions in a diff block precede its additions (unified diff order).
        self.assertEqual([(j.kind, j.pkg) for j in jobs], [
            ("uninstall", "bar"),
            ("update", "baz"),
            ("install", "newpkg"),
            ("update", "aurpkg"),
        ])
        argv_by_pkg = {j.pkg: j.argv for j in jobs}
        self.assertEqual(argv_by_pkg["newpkg"], ("yay", "-S", "--needed", "newpkg"))
        self.assertEqual(argv_by_pkg["bar"], ("yay", "-Rns", "bar"))
        self.assertEqual(argv_by_pkg["baz"], ("yay", "-Syu", "baz"))

    def test_deleting_pick_line_uninstalls(self):
        edited = cp.parse_manifest("pick foo\n")
        jobs = cp.derive_jobs(["pick foo", "pick bar"], edited, ["foo", "bar"], self.resolver, False)
        self.assertEqual([(j.kind, j.pkg) for j in jobs], [("uninstall", "bar")])

    def test_replacing_pick_with_drop_is_single_uninstall(self):
        edited = cp.parse_manifest("drop foo\npick bar\n")
        jobs = cp.derive_jobs(["pick foo", "pick bar"], edited, ["foo", "bar"], self.resolver, False)
        self.assertEqual([(j.kind, j.pkg) for j in jobs], [("uninstall", "foo")])

    def test_deleting_drop_or_update_line_is_noop(self):
        baseline = ["drop foo", "update bar", "pick baz"]
        edited = cp.parse_manifest("pick baz\n")
        jobs = cp.derive_jobs(baseline, edited, ["baz"], self.resolver, False)
        self.assertEqual(jobs, [])

    def test_pick_already_installed_is_noop(self):
        edited = cp.parse_manifest("pick foo\n")
        self.assertEqual(cp.derive_jobs([], edited, ["foo"], self.resolver, False), [])

    def test_missing_package_aborts(self):
        edited = cp.parse_manifest("pick ghost\n")
        with self.assertRaisesRegex(cp.CherryPackError, "包不存在: ghost"):
            cp.derive_jobs([], edited, ["foo"], self.resolver, False)

    def test_drop_not_installed_aborts(self):
        edited = cp.parse_manifest("drop ghost\n")
        with self.assertRaisesRegex(cp.CherryPackError, "包未安装"):
            cp.derive_jobs([], edited, ["foo"], self.resolver, False)

    def test_drop_bang_cascades_and_plain_drop_checks_dependents(self):
        required_by = {"bar": ["foo"]}
        depends_on = {"foo": ["bar"]}
        installed = ["foo", "bar"]
        baseline = ["pick bar", "pick foo"]

        plain = cp.parse_manifest("drop bar\npick foo\n")
        jobs = cp.derive_jobs(baseline, plain, installed, self.resolver, False)
        with self.assertRaisesRegex(cp.CherryPackError, "被 foo 依赖"):
            cp.check_uninstall_dependencies(jobs, required_by, depends_on)

        cascade = cp.parse_manifest("drop! bar\npick foo\n")
        jobs = cp.derive_jobs(baseline, cascade, installed, self.resolver, False)
        cp.check_uninstall_dependencies(jobs, required_by, depends_on)
        self.assertEqual(jobs[0].argv, ("yay", "-Rcns", "bar"))

        # Deleting a pick line for a required package is also a plain uninstall.
        deleted = cp.parse_manifest("pick foo\n")
        jobs = cp.derive_jobs(baseline, deleted, installed, self.resolver, False)
        with self.assertRaisesRegex(cp.CherryPackError, "被 foo 依赖"):
            cp.check_uninstall_dependencies(jobs, required_by, depends_on)

        # A dependent removed earlier by cascade does not block a later plain drop.
        both = cp.parse_manifest("drop! bar\ndrop foo\n")
        jobs = cp.derive_jobs(baseline, both, installed, self.resolver, False)
        cp.check_uninstall_dependencies(jobs, required_by, depends_on)

    def test_generate_manifest_marks_required_packages(self):
        text = cp.generate_manifest(["bar", "foo"], {"bar": ["foo"]})
        self.assertIn("pick bar *\n", text)
        self.assertIn("pick foo\n", text)

    def test_noconfirm_passed_to_package_manager(self):
        edited = cp.parse_manifest("pick newpkg\ndrop bar\nupdate baz\n")
        jobs = cp.derive_jobs(
            ["pick foo", "pick bar", "pick baz"], edited,
            ["foo", "bar", "baz"], self.resolver, True,
        )
        self.assertTrue(all("--noconfirm" in j.argv for j in jobs))


class PendingStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.patcher = mock.patch.object(cp, "runtime_dir", return_value=self.base)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_write_load_and_cleanup(self):
        jobs = [
            cp.build_job("install", "newpkg", True),
            cp.Job("pending", "", "卸载 foo", ("yay", "-Rns", "foo", "--noconfirm")),
        ]
        cp.write_pending(jobs, "pick foo\n", True)
        self.assertTrue(cp.pending_sh().exists())
        self.assertIn("yay -S --needed newpkg --noconfirm", cp.pending_sh().read_text(encoding="utf-8"))
        loaded, manifest, noconfirm = cp.load_pending()
        self.assertEqual([j.argv for j in loaded], [j.argv for j in jobs])
        self.assertEqual([j.description for j in loaded], [j.description for j in jobs])
        self.assertEqual(manifest, "pick foo\n")
        self.assertTrue(noconfirm)
        cp.cleanup_pending()
        self.assertFalse(cp.pending_sh().exists())
        self.assertFalse(cp.pending_json().exists())

    def test_quoted_arguments_roundtrip(self):
        argv = ("yay", "-Rns", "pkg with spaces", "--noconfirm")
        job = cp.Job("pending", "", "desc", argv)
        cp.write_pending([job], "", False)
        loaded, _, _ = cp.load_pending()
        self.assertEqual(loaded[0].argv, argv)


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.patches = [
            mock.patch.object(cp, "state_dir", return_value=self.base / "state"),
            mock.patch.object(cp, "runtime_dir", return_value=self.base / "runtime"),
            mock.patch.object(cp.shutil, "which", side_effect=lambda cmd: "/usr/bin/" + cmd),
            mock.patch("builtins.input", return_value=""),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)

    def make_runner(self, edit_manifest=None, fail_on=None, qi_output=None):
        calls = []
        if qi_output is None:
            qi_output = (
                "Name : foo\nDepends On : None\nRequired by : None\n\n"
                "Name : bar\nDepends On : None\nRequired by : None\n\n"
                "Name : baz\nDepends On : None\nRequired by : None\n\n"
            )

        def fake_run(argv, *args, **kwargs):
            argv = list(argv)
            calls.append(argv)
            if argv[:2] in (["pacman", "-Sy"], ["pacman", "-Q"]):
                if argv[:2] == ["pacman", "-Sy"]:
                    return Completed(0)
                return Completed(0, "foo 1.0-1\nbar 2.0-1\nbaz 3.0-1\n")
            if argv == ["pacman", "-Qi"]:
                return Completed(0, qi_output)
            if argv == ["pacman", "-Slq"]:
                return Completed(0, "newpkg\n")
            if argv[:2] == ["yay", "-Si"]:
                if argv[2] in ("newpkg", "aurpkg"):
                    return Completed(0, "Name            : %s\n" % argv[2])
                return Completed(1)
            if argv[0] in ("vi", "nano", "myeditor"):
                path = Path(argv[-1])
                if edit_manifest is not None:
                    path.write_text(edit_manifest(path.read_text(encoding="utf-8")), encoding="utf-8")
                return Completed(0)
            if argv[0] == "yay":
                return Completed(1 if fail_on and fail_on(argv) else 0)
            raise AssertionError("unexpected command: %r" % argv)

        return fake_run, calls

    def test_success_writes_snapshot_and_cleans_temp(self):
        fake_run, calls = self.make_runner(
            edit_manifest=lambda text: text.replace(
                "pick bar\npick baz", "drop bar\npick newpkg\nupdate baz"
            )
        )
        with mock.patch.object(cp.subprocess, "run", side_effect=fake_run), \
             mock.patch.dict("os.environ", {"EDITOR": "myeditor"}):
            rc = cp.main(["--noconfirm"])
        self.assertEqual(rc, 0)
        self.assertEqual(cp.snapshot_path().read_text(encoding="utf-8"),
                         "drop bar\npick newpkg\nupdate baz\npick foo\n")
        self.assertEqual([c for c in calls if c[0] == "yay"], [
            ["yay", "-Rns", "bar", "--noconfirm"],
            ["yay", "-Syu", "baz", "--noconfirm"],
            ["yay", "-S", "--needed", "newpkg", "--noconfirm"],
        ])
        self.assertEqual(list((self.base / "runtime").iterdir()), [])

    def test_required_marker_and_cascade_uninstall_end_to_end(self):
        qi = (
            "Name : foo\nDepends On : bar\nRequired by : None\n\n"
            "Name : bar\nDepends On : None\nRequired by : foo\n\n"
            "Name : baz\nDepends On : None\nRequired by : None\n\n"
        )
        seen = {}

        def edit(text):
            seen["generated"] = text
            return text.replace("pick bar *", "drop! bar")

        fake_run, calls = self.make_runner(edit_manifest=edit, qi_output=qi)
        with mock.patch.object(cp.subprocess, "run", side_effect=fake_run), \
             mock.patch.dict("os.environ", {"EDITOR": "myeditor"}):
            rc = cp.main([])
        self.assertEqual(rc, 0)
        self.assertIn("pick bar *\n", seen["generated"])
        self.assertEqual([c for c in calls if c[0] == "yay"], [["yay", "-Rcns", "bar"]])
        self.assertIn("drop! bar\n", cp.snapshot_path().read_text(encoding="utf-8"))

    def test_plain_drop_of_required_package_aborts(self):
        qi = (
            "Name : foo\nDepends On : bar\nRequired by : None\n\n"
            "Name : bar\nDepends On : None\nRequired by : foo\n\n"
            "Name : baz\nDepends On : None\nRequired by : None\n\n"
        )
        fake_run, calls = self.make_runner(
            edit_manifest=lambda text: text.replace("pick bar *", "drop bar"),
            qi_output=qi,
        )
        with mock.patch.object(cp.subprocess, "run", side_effect=fake_run), \
             mock.patch.dict("os.environ", {"EDITOR": "myeditor"}):
            rc = cp.main([])
        self.assertEqual(rc, 1)
        self.assertEqual([c for c in calls if c[0] == "yay"], [])
        self.assertFalse(cp.snapshot_path().exists())

    def test_editor_nonzero_does_not_touch_system(self):
        def fake_run(argv, *args, **kwargs):
            if argv[0] == "pacman" and argv[1] == "-Q":
                return Completed(0, "foo 1.0-1\n")
            if argv[0] in ("vi", "nano"):
                return Completed(1)
            return Completed(0)

        with mock.patch.object(cp.subprocess, "run", side_effect=fake_run), \
             mock.patch.dict("os.environ", {"EDITOR": ""}):
            rc = cp.main([])
        self.assertEqual(rc, 1)
        self.assertFalse(cp.snapshot_path().exists())

    def test_conflict_aborts_before_execution(self):
        fake_run, calls = self.make_runner(
            edit_manifest=lambda text: text + "drop foo\n"
        )
        with mock.patch.object(cp.subprocess, "run", side_effect=fake_run), \
             mock.patch.dict("os.environ", {"EDITOR": "myeditor"}):
            rc = cp.main([])
        self.assertEqual(rc, 1)
        self.assertEqual([c for c in calls if c[0] == "yay"], [])
        self.assertFalse(cp.snapshot_path().exists())

    def test_failure_blocks_session_then_continue_and_abort(self):
        fake_run, calls = self.make_runner(
            edit_manifest=lambda text: text.replace(
                "pick bar\npick baz", "pick newpkg\ndrop bar\nupdate baz"
            ),
            fail_on=lambda argv: argv[:3] == ["yay", "-Rns", "bar"],
        )
        with mock.patch.object(cp.subprocess, "run", side_effect=fake_run), \
             mock.patch.dict("os.environ", {"EDITOR": "myeditor"}):
            rc = cp.main(["--noconfirm"])
            self.assertEqual(rc, 1)
            self.assertTrue(cp.pending_sh().exists())
            self.assertFalse(cp.snapshot_path().exists())
            shell = cp.pending_sh().read_text(encoding="utf-8")
            self.assertIn("yay -Rns bar --noconfirm", shell)
            self.assertIn("yay -S --needed newpkg --noconfirm", shell)

            # New normal session is blocked.
            self.assertEqual(cp.main([]), 1)

            # --continue resumes failed + subsequent jobs; this time all succeed.
            fake_run_fail = None
            calls.clear()
            with mock.patch.object(cp.subprocess, "run",
                                   side_effect=self.make_runner(fail_on=None)[0]):
                rc = cp.main(["--continue"])
            self.assertEqual(rc, 0)
            self.assertFalse(cp.pending_sh().exists())
            self.assertEqual(cp.snapshot_path().read_text(encoding="utf-8"),
                             "pick newpkg\ndrop bar\nupdate baz\npick foo\n")

            # --abort clears pending state.
            cp.write_pending([cp.build_job("uninstall", "foo", False)], "pick foo\n", False)
            self.assertEqual(cp.main(["--abort"]), 0)
            self.assertFalse(cp.pending_sh().exists())

    def test_pacman_fallback_when_yay_missing(self):
        calls = []

        def fake_run(argv, *args, **kwargs):
            argv = list(argv)
            calls.append(argv)
            if argv[:2] == ["pacman", "-Sy"]:
                return Completed(0)
            if argv[:2] == ["pacman", "-Q"]:
                return Completed(0, "foo 1.0-1\nbar 2.0-1\n")
            if argv == ["pacman", "-Qi"]:
                return Completed(0, "Name : foo\nDepends On : None\nRequired by : None\n\n"
                                    "Name : bar\nDepends On : None\nRequired by : None\n\n")
            if argv == ["pacman", "-Slq"]:
                return Completed(0, "newpkg\n")
            if argv[0] == "myeditor":
                path = Path(argv[-1])
                path.write_text(
                    path.read_text(encoding="utf-8").replace(
                        "pick bar", "drop bar\npick newpkg"
                    ),
                    encoding="utf-8",
                )
                return Completed(0)
            if argv[0] == "pacman" and len(argv) > 2:
                return Completed(0)
            raise AssertionError("unexpected command: %r" % argv)

        with mock.patch.object(cp.subprocess, "run", side_effect=fake_run), \
             mock.patch.dict("os.environ", {"EDITOR": "myeditor"}), \
             mock.patch.object(cp.shutil, "which",
                               side_effect=lambda cmd: None if cmd == "yay" else "/usr/bin/" + cmd):
            rc = cp.main([])
        self.assertEqual(rc, 0)
        self.assertEqual([c for c in calls if c[0] == "pacman" and len(c) > 2], [
            ["pacman", "-Rns", "bar"],
            ["pacman", "-S", "--needed", "newpkg"],
        ])
        self.assertFalse(any(c[0] == "yay" for c in calls))


if __name__ == "__main__":
    unittest.main()
