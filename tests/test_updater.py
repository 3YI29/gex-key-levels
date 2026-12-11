from hashlib import sha256
import io
import json
from pathlib import Path
import plistlib
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import tkinter as tk
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import URLError
from zipfile import ZipFile, ZipInfo

from gex import __version__, updater as up
from gex.config import Settings
from gex.ui import Viewer

TAG = "v1.2.0"
SOURCE = {
    "start.bat": b"@echo off\r\n",
    "requirements.txt": b"",
    "config.example.json": b"{}",
    "gex/__init__.py": b"__version__ = '1.2.0'\n",
    "gex/__main__.py": b"pass\n",
    "gex/ui.py": b"# new ui\n",
    "locales/en.json": b"{}",
}


def asset(name, contents=b"zip", tag=TAG):
    return {"name": name, "browser_download_url": f"{up.REPO}/releases/download/{tag}/{name}",
            "digest": f"sha256:{sha256(contents).hexdigest()}", "size": len(contents)}


def make_source(path, entries=None):
    with ZipFile(path, "w") as archive:
        for name, body in (entries if entries is not None else SOURCE).items():
            archive.writestr("gex-key-levels/" + name, body)


class UpdateTests(TestCase):
    def test_numeric_version_and_wrong_platform_matching(self):
        self.assertGreater(up.version_key("v1.10.0"), up.version_key("v1.2.0"))
        self.assertIsNone(up.version_key("v1.2.0-rc.1"))
        self.assertIsNone(up.version_key(123))
        win = asset("gex-key-levels-v1.2.0-windows-source.zip")
        arm = asset("gex-key-levels-v1.2.0-macos-arm64.zip")
        intel = asset("gex-key-levels-v1.2.0-macos-x86_64.zip")
        payload = {"tag_name": TAG, "assets": [intel, arm, win], "body": "notes"}
        for system, cpu, expected in (("Windows", "AMD64", win), ("Darwin", "arm64", arm),
                                        ("Darwin", "x86_64", intel)):
            with self.subTest(system=system, cpu=cpu):
                release = up.parse_release(payload, "1.1.1", system, cpu)
                self.assertEqual(release.asset.url, expected["browser_download_url"])
                self.assertEqual(release.notes, "notes")
        self.assertIsNone(up.parse_release(payload, "1.2.0", "Windows"))
        self.assertIsNone(up.parse_release(payload | {"prerelease": True}, "1.1.1", "Windows"))
        bad = win | {"browser_download_url": "https://other.example/gex.zip"}
        self.assertIsNone(up.select_asset([arm, bad], TAG, "Windows", "AMD64"))
        self.assertIsNone(up.select_asset([win], TAG, "Darwin", "x86_64"))
        generic = asset("gex-key-levels-v1.2.0.zip")
        self.assertEqual(up.select_asset([generic], TAG, "Windows", "AMD64").name, generic["name"])

    @patch("gex.updater.build_opener")
    def test_background_check_timeout_or_invalid_json_is_silent(self, opener):
        opener.return_value.open.side_effect = URLError("timed out")
        self.assertEqual(up.check_latest(), (False, None))
        self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], 6)
        opener.return_value.open.side_effect = None
        opener.return_value.open.return_value = io.BytesIO(b"not json")
        self.assertEqual(up.check_latest(), (False, None))

    def test_skip_saved_and_corrupted_file_ignored(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "prefs" / "updates.json"
            up.skip_release(up.Release(TAG, "", None), path)
            self.assertEqual(up.read_skipped(path), (1, 2, 0))
            path.write_text(json.dumps([]), encoding="utf-8")
            self.assertIsNone(up.read_skipped(path))

    @patch("gex.updater.build_opener")
    def test_download_rejects_unverified_or_tampered_bytes(self, opener):
        item = asset("gex-key-levels-v1.2.0.zip", b"good")
        release = up.parse_release({"tag_name": TAG, "assets": [item]}, "1.1.1", "Windows")
        opener.return_value.open.return_value = io.BytesIO(b"fake")
        with TemporaryDirectory() as temporary, self.assertRaises(up.UpdateError):
            up.download(release, Path(temporary))
        self.assertEqual(opener.return_value.open.call_args.kwargs["timeout"], 6)
        opener.reset_mock()
        release = up.parse_release({"tag_name": TAG, "assets": [item | {"digest": None}]}, "1.1.1", "Windows")
        with TemporaryDirectory() as temporary, self.assertRaises(up.UpdateError):
            up.download(release, Path(temporary))
        opener.assert_not_called()

    def test_zip_rejects_traversal_and_case_alias_through_symlink(self):
        for bad in ("../../config.json", "a\\b.txt", "file.txt:stream", "a/CON.txt"):
            with self.subTest(path=bad), TemporaryDirectory() as temporary:
                path = Path(temporary) / "test.zip"
                with ZipFile(path, "w") as archive:
                    archive.writestr(bad.replace("\\", "/"), "bad")
                if "\\" in bad:
                    # ZipFile normalizes Windows separators when it writes a name.
                    path.write_bytes(path.read_bytes().replace(b"a/b.txt", b"a\\b.txt"))
                with ZipFile(path) as archive, self.assertRaises(up.UpdateError):
                    up.inspect_zip(archive)
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "test.zip"
            symlink = ZipInfo("Link")
            symlink.create_system = 3
            symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
            with ZipFile(path, "w") as zip_:
                zip_.writestr(symlink, "another")
                zip_.writestr("link/child", "file")
            with ZipFile(path) as zip_, self.assertRaises(up.UpdateError):
                up.inspect_zip(zip_)

    def test_windows_source_update_preserves_data_and_keeps_backup(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target, package = root / "installed", root / "source.zip"
            (target / "gex").mkdir(parents=True)
            (target / "cache").mkdir()
            (target / "start.bat").write_bytes(b"old")
            (target / "config.json").write_bytes(b"user-config")
            (target / "cache/snapshot.json").write_bytes(b"cached")
            (target / "gex/ui.py").write_bytes(b"# old ui")
            make_source(package, SOURCE | {"config.json": b"wrong", "cache/snapshot.json": b"wrong"})
            with ZipFile(package) as archive:
                files = up.source_files(up.inspect_zip(archive))
                backup = up.replace_source(archive, files, target, (target / "config.json", target / "cache"))
            self.assertEqual((target / "gex/ui.py").read_bytes(), b"# new ui\n")
            self.assertEqual((target / "config.json").read_bytes(), b"user-config")
            self.assertEqual((target / "cache/snapshot.json").read_bytes(), b"cached")
            self.assertEqual((backup / "gex/ui.py").read_bytes(), b"# old ui")

    def test_source_transaction_rolls_back_mid_update(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target, package = root / "installed", root / "source.zip"
            (target / "gex").mkdir(parents=True)
            (target / "start.bat").write_bytes(b"old launcher")
            (target / "gex/ui.py").write_bytes(b"# old ui")
            make_source(package)
            original_replace = Path.replace

            def fail_incoming(path, destination):
                if path.name == "ui.py" and "new" in path.parts:
                    raise PermissionError("simulated write failure")
                return original_replace(path, destination)

            with ZipFile(package) as archive, patch.object(Path, "replace", fail_incoming):
                files = up.source_files(up.inspect_zip(archive))
                with self.assertRaises(PermissionError):
                    up.replace_source(archive, files, target, ())
            self.assertEqual((target / "start.bat").read_bytes(), b"old launcher")
            self.assertEqual((target / "gex/ui.py").read_bytes(), b"# old ui")
            self.assertFalse((target / "requirements.txt").exists())

    def test_readonly_fallback_retains_verified_download(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "download"
            folder.mkdir()
            package = folder / "source.zip"
            make_source(package)
            release = up.Release(TAG, "", None)
            with patch("gex.updater.tempfile.mkdtemp", return_value=str(folder)), \
                 patch("gex.updater.download", return_value=package), \
                 patch("gex.updater.platform.system", return_value="Windows"), \
                 patch("gex.updater.running_target", return_value=root / "readonly"), \
                 patch("gex.updater.replace_source", side_effect=PermissionError()):
                result = up.install_release(release)
            self.assertEqual(result, up.InstallResult("manual", folder))
            self.assertTrue(package.is_file())

    def test_mac_installs_whole_bundle_and_preserves_old_copy(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            target = root / up.APP_NAME
            target.mkdir()
            (target / "old.txt").write_text("old")
            package = root / "mac.zip"
            relative = Path("distribution") / up.APP_NAME
            if sys.platform == "darwin":
                incoming = root / relative
                executable = incoming / "Contents" / "MacOS" / "GEX"
                executable.parent.mkdir(parents=True)
                shutil.copyfile("/usr/bin/true", executable)
                executable.chmod(0o755)
                (incoming / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
                    "CFBundleIdentifier": up.BUNDLE_ID, "CFBundleExecutable": executable.name,
                    "CFBundlePackageType": "APPL", "CFBundleVersion": "1",
                }))
                subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(incoming)], check=True)
                subprocess.run(["/usr/bin/ditto", "-c", "-k", "--sequesterRsrc", "--keepParent",
                                str(incoming.parent), str(package)], check=True)
                with ZipFile(package) as archive:
                    self.assertEqual(up.app_folder(up.inspect_zip(archive), archive), relative)
                backup = up.replace_app(package, relative, target, ())
                self.assertEqual((backup / "old.txt").read_text(), "old")
                self.assertTrue((target / "Contents" / "MacOS" / "GEX").exists())
                return
            with ZipFile(package, "w") as archive:
                archive.writestr((relative / "Contents" / "Info.plist").as_posix(),
                                 plistlib.dumps({"CFBundleIdentifier": up.BUNDLE_ID}))
            with ZipFile(package) as archive:
                self.assertEqual(up.app_folder(up.inspect_zip(archive), archive), relative)

            def subprocess_command(args, **_):
                if "ditto" in args[0]:
                    with ZipFile(args[-2]) as archive:
                        archive.extractall(args[-1])

            with patch("gex.updater.subprocess.run", side_effect=subprocess_command) as run:
                backup = up.replace_app(package, relative, target, ())
            self.assertEqual((backup / "old.txt").read_text(), "old")
            self.assertTrue((target / "Contents/Info.plist").exists())
            self.assertIn("--verify", run.call_args.args[0])

    def test_mac_archive_rejects_external_link(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "mac.zip"
            base = f"distribution/{up.APP_NAME}/Contents"
            link = ZipInfo(base + "/external")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            with ZipFile(path, "w") as archive:
                archive.writestr(base + "/Info.plist", "test")
                archive.writestr(link, "../../../outside")
            with ZipFile(path) as archive, self.assertRaises(up.UpdateError):
                up.app_folder(up.inspect_zip(archive), archive)

    def test_update_dialog_receives_background_results(self):
        try:
            window = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        window.geometry("+12000+12000")
        future = f"v{up.version_key(__version__)[0] + 1}.0.0"
        item = asset(f"gex-key-levels-{future}.zip", tag=future)
        release = up.parse_release({"tag_name": future, "assets": [item], "body": "A release summary"},
                                   __version__, "Windows")
        with TemporaryDirectory() as temp, patch.object(Viewer, "request"), patch.object(Viewer, "tick"):
            settings = Settings(Path(temp) / "test-config.json")
            settings.values["language"] = "en"
            viewer = Viewer(window, settings, provider="demo", disable_cnn=True)
            try:
                panel = viewer.updates
                self.assertIn(f"v{__version__}", window.title())
                with patch("gex.update_view.check_latest", return_value=(True, release)):
                    panel.button.invoke()
                    received = panel.events.get(timeout=3)
                    panel.events.put(received)
                    panel.tick()
                self.assertTrue(panel.dialog.winfo_exists())
                self.assertIn(future, panel.button.cget("text"))
                with patch("gex.update_view.install_release",
                           return_value=up.InstallResult("installed", Path(temp))):
                    panel.begin_install()
                    received = panel.events.get(timeout=3)
                    panel.events.put(received)
                    panel.tick()
                self.assertTrue(panel.installed)
                self.assertEqual(panel.button.cget("text"), "Restart needed")
            finally:
                viewer.close()
