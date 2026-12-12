from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tools.windows import desktop_update
from tools.windows.desktop_update import DesktopUpdate, VERSION_FILE, stage_package
from tools.windows.package_release import write_portable_zip


class UpdatePreferencesTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "runtime").mkdir()
        (self.root / "runtime/python.exe").touch()
        (self.root / VERSION_FILE).write_text("0.4.3")

    def test_disabling_automatic_checks_persists_and_manual_check_still_runs(self):
        updater = DesktopUpdate(self.root)
        self.assertTrue(updater.preferences["auto_check"])
        updater.set_preference("auto_check", False)
        restarted = DesktopUpdate(self.root)
        self.assertTrue(restarted.preferences["show_popup"])
        with patch.object(desktop_update, "Thread") as worker:
            self.assertEqual(restarted.check()["status"], "idle")
            worker.assert_not_called()
            self.assertEqual(restarted.check(manual=True)["status"], "checking")
            worker.return_value.start.assert_called_once()

    def test_silent_and_ignored_versions_preserve_manual_download(self):
        updater = DesktopUpdate(self.root)
        updater.set_preference("show_popup", False)
        release = desktop_update.Release("0.4.4", "https://example.invalid", 100, "a" * 64, True)
        with patch.object(desktop_update, "published_releases", return_value={release.version: release}):
            updater.state["status"] = "checking"
            updater._check()
        updater.set_preference("ignored_version", release.version)
        self.assertTrue(updater.snapshot()["downloadable"])
        restarted = DesktopUpdate(self.root)
        self.assertEqual(restarted.preferences, {"auto_check": True, "show_popup": False,
                                                 "ignored_version": release.version})
        restarted.set_preference("ignored_version", None)
        self.assertIsNone(DesktopUpdate(self.root).preferences["ignored_version"])

    def test_invalid_or_failed_save_keeps_previous_settings(self):
        updater = DesktopUpdate(self.root)
        updater.set_preference("auto_check", False)
        for key, value in (("auto_check", "yes"), ("ignored_version", "0.4.8"), ("other", False)):
            with self.assertRaises(ValueError):
                updater.set_preference(key, value)
        with patch.object(Path, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            updater.set_preference("auto_check", True)
        self.assertFalse(updater.preferences["auto_check"])
        self.assertFalse(DesktopUpdate(self.root).preferences["auto_check"])


class PortableUpdateTest(unittest.TestCase):
    def test_portable_package_and_legacy_source_entries(self):
        files = {
            VERSION_FILE: "0.4.2", "FlowHMR.exe": "launcher", "models/README.md": "models",
            "app.py": "app", "runtime/python.exe": "python", "runtime/pythonw.exe": "pythonw",
            "tools/web/index.html": "web", "tools/web/static/js/update.js": "update",
            "tools/windows/desktop_launcher.pyw": "launcher", "tools/windows/desktop_update.py": "updater",
        }
        source_only = {".github/workflows/pr-size.yml": "workflow", "tests/test_example.py": "test"}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / "stage"
            archive = root / "portable.zip"
            for name, contents in (files | source_only).items():
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents)
            write_portable_zip(stage, archive)
            with ZipFile(archive, "a") as bundle:
                self.assertEqual(set(bundle.namelist()), {"FlowHMR/" + name for name in files})
                for name, contents in source_only.items():
                    bundle.writestr("FlowHMR/" + name, contents)
            ready = root / "ready"
            ready.mkdir()
            stage_package(archive, ready, "0.4.2", lambda: None)
            staged = ready / "files"
            self.assertEqual({p.relative_to(staged).as_posix() for p in staged.rglob("*") if p.is_file()},
                             files.keys() - {"FlowHMR.exe", "models/README.md"})
            self.assertEqual((ready / "targets.txt").read_text().splitlines(),
                             ["app.py", "runtime/python.exe", "runtime/pythonw.exe", "tools", VERSION_FILE])

    def test_protected_runtime_is_rejected_during_packaging(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "stage/runtime/environments/cu121/custom.txt"
            path.parent.mkdir(parents=True)
            path.touch()
            with self.assertRaisesRegex(ValueError, "Unexpected program update path"):
                write_portable_zip(root / "stage", root / "portable.zip")
