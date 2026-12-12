"""离线测试：所有输入均为伪造文件，不启动采集、编码或网络连接。"""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import package_cast_sender as package


class PackageCastSenderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cast-package-test-", dir=package.WORKSPACE)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for relative, data in {
            "cast-sender/publish/HongwaiCast.exe": b"fake sender executable",
            "win-hotkey/publish/hongwai-hotkey.exe": b"fake hotkey executable",
            "cast-sender/publish/HongwaiCast.pdb": b"excluded debug symbols",
            "dist/cast-tools/ffmpeg.exe": b"fake ffmpeg executable",
            "dist/cast-tools/FFmpeg-LICENSE.txt": b"fake offline license",
        }.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.output = self.root / "dist" / package.PACKAGE_NAME

    def rewrite(self, transform):
        with zipfile.ZipFile(self.output) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        transform(files)
        with zipfile.ZipFile(self.output, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)

    def test_build_inventory_hashes_readme_and_repeat(self):
        self.assertEqual(package.build_package(self.root), self.output)
        self.assertEqual(package.verify_package(self.root), self.output)
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(set(archive.namelist()), package.REQUIRED | {package.MANIFEST})
            self.assertIn("投屏口令绝不写入", archive.read(package.README_NAME).decode("utf-8-sig"))
            for line in archive.read(package.MANIFEST).decode().splitlines():
                checksum, name = line.split("  ", 1)
                self.assertEqual(checksum, hashlib.sha256(archive.read(name)).hexdigest())
        package.build_package(self.root)  # Valid existing package may be replaced.

    def test_dll_included_pdb_excluded(self):
        (self.root / "cast-sender/publish/dependency.dll").write_bytes(b"required dll")
        package.build_package(self.root)
        package.verify_package(self.root)
        with zipfile.ZipFile(self.output) as archive:
            self.assertIn("dependency.dll", archive.namelist())
            self.assertNotIn("HongwaiCast.pdb", archive.namelist())

    def test_tamper_detected(self):
        package.build_package(self.root)
        self.rewrite(lambda files: files.update({"ffmpeg.exe": b"tampered"}))
        with self.assertRaises(package.PackageError):
            package.verify_package(self.root)
        with self.assertRaises(package.PackageError):
            package.build_package(self.root)  # Preserve suspicious existing output.

    def test_missing_extra_and_duplicate_manifest_entries(self):
        for kind in ("missing", "extra", "duplicate", "bad_hash", "missing_file"):
            with self.subTest(kind=kind):
                self.output.unlink(missing_ok=True)
                package.build_package(self.root)
                def mutate(files):
                    lines = files[package.MANIFEST].decode().splitlines(True)
                    if kind == "missing":
                        lines.pop()
                    elif kind == "extra":
                        lines.append("0" * 64 + "  extra.dll\n")
                    elif kind == "duplicate":
                        lines.append(lines[0])
                    elif kind == "bad_hash":
                        lines[0] = "z" * 64 + "  ffmpeg.exe\n"
                    else:
                        del files["ffmpeg.exe"]
                    files[package.MANIFEST] = "".join(lines).encode()
                self.rewrite(mutate)
                with self.assertRaises(package.PackageError):
                    package.verify_package(self.root)

    def test_illegal_paths_and_unrelated_directory_rejected(self):
        for output in (self.root.parent / "escaped.zip", self.root / "dist/other.zip", self.root / "dist/../outside.zip"):
            with self.subTest(output=output), self.assertRaises(package.PackageError):
                package.build_package(self.root, output)
        with self.assertRaises(package.PackageError):
            package.build_package(package.WORKSPACE.parent)
        self.output.mkdir()
        marker = self.output / "keep.txt"
        marker.write_text("keep")
        with self.assertRaises(package.PackageError):
            package.build_package(self.root)
        self.assertEqual(marker.read_text(), "keep")

    def test_unrelated_existing_file_preserved(self):
        self.output.write_bytes(b"not a sender package")
        with self.assertRaises(package.PackageError):
            package.build_package(self.root)
        self.assertEqual(self.output.read_bytes(), b"not a sender package")

    def test_archive_path_and_duplicate_rejected(self):
        package.build_package(self.root)
        self.rewrite(lambda files: files.update({"../escape.dll": b"escape"}))
        with self.assertRaises(package.PackageError):
            package.verify_package(self.root)
        self.output.unlink()
        package.build_package(self.root)
        with zipfile.ZipFile(self.output, "a") as archive:
            archive.writestr("FFMPEG.EXE", b"duplicate case")
        with self.assertRaises(package.PackageError):
            package.verify_package(self.root)

    def test_input_escape_symlink_rejected(self):
        # Resolve is the security boundary; emulate a junction without requiring
        # Windows symlink creation privileges in the test environment.
        original = Path.resolve
        source = self.root / "dist/cast-tools/ffmpeg.exe"
        def resolved(path, *args, **kwargs):
            if path == source:
                return package.WORKSPACE.parent / "outside.exe"
            return original(path, *args, **kwargs)
        with patch.object(Path, "resolve", resolved), self.assertRaises(package.PackageError):
            package.build_package(self.root)

    def test_missing_input_rejected(self):
        (self.root / "dist/cast-tools/ffmpeg.exe").unlink()
        with self.assertRaises(package.PackageError):
            package.build_package(self.root)
        self.assertFalse(self.output.exists())

    def test_verify_needs_no_source_files(self):
        package.build_package(self.root)
        (self.root / "cast-sender/publish/HongwaiCast.exe").unlink()
        package.verify_package(self.root)


if __name__ == "__main__":
    unittest.main()
