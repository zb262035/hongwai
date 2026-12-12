"""Offline tests: no sender execution, hardware access, or Rust tree writes."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile

from scripts import package_win_sender as pack


class PackageWinSenderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sender-package-test-", dir=pack.ROOT / "data")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.exe = self.base / "dummy.exe"
        self.exe.write_bytes(b"MZ" + b"\x00" * 128)
        self.tray = self.base / "tray.exe"
        self.tray.write_bytes(b"MZ fake tray")
        self.hotkey = self.base / "hotkey.exe"
        self.hotkey.write_bytes(b"MZ fake hotkey")
        self.output = self.base / "output"
        self.name = "test-sender"
        self.folder = self.output / self.name
        self.zip = self.output / (self.name + ".zip")

    def run_cli(self, *extra):
        return subprocess.run([sys.executable, str(pack.ROOT / "scripts/package_win_sender.py"),
                               "--sender-exe", str(self.exe), "--tray-exe", str(self.tray), "--output-dir", str(self.output),
                               "--hotkey-exe", str(self.hotkey), "--package-name", self.name, *extra],
                              capture_output=True, text=True, encoding="utf-8")

    def build(self):
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_package_manifest_verify_and_determinism(self):
        summary = self.build()
        self.assertEqual(summary["files"], pack.FILES)
        self.assertEqual(summary["package_dir"], str(self.folder))
        self.assertEqual(summary["zip_path"], str(self.zip))
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), pack.FILES)
        original = self.zip.read_bytes()
        self.assertEqual(summary["zip_sha256"], hashlib.sha256(original).hexdigest())
        with zipfile.ZipFile(self.zip) as archive:
            self.assertEqual(sorted(archive.namelist()), [self.name + "/" + f for f in pack.FILES])
            for info in archive.infolist():
                self.assertEqual(info.date_time, pack.STAMP)
                filename = info.filename.split("/", 1)[1]
                self.assertEqual(archive.read(info), (self.folder / filename).read_bytes())
        lines = (self.folder / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 6)
        self.assertEqual(len(pack.FILES), 7)
        self.assertEqual((self.folder / "hongwai-hotkey.exe").read_bytes(),self.hotkey.read_bytes())
        for line, filename in zip(lines, pack.PAYLOAD):
            self.assertEqual(line, hashlib.sha256((self.folder / filename).read_bytes()).hexdigest() + "  " + filename)
        self.assertEqual((self.folder / "LICENSE-AGPL-3.0.txt").read_bytes(),
                         (pack.ROOT / "rustdesk-p0/LICENCE").read_bytes())
        for filename in ["start-sender.bat", pack.README_NAME]:
            raw = (self.folder / filename).read_bytes()
            raw.decode("utf-8")
            self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.folder.iterdir()}
        self.assertEqual(self.run_cli("--verify-only").returncode, 0)
        self.assertEqual(before, {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.folder.iterdir()})
        self.build()
        self.assertEqual(original, self.zip.read_bytes())

    def test_existing_non_package_directory_is_untouched(self):
        for kind in ["user_file", "subdirectory", "regular_file"]:
            with self.subTest(kind=kind):
                self.output.mkdir(exist_ok=True)
                if kind == "regular_file":
                    self.folder.write_bytes(b"keep")
                    before = self.folder.read_bytes()
                else:
                    self.folder.mkdir()
                    (self.folder / "hongwai-sender.exe").write_bytes(b"MZ old")
                    (self.folder / "SHA256SUMS.txt").write_bytes(b"old sums")
                    if kind == "user_file":
                        (self.folder / "keep.txt").write_bytes(b"keep")
                    else:
                        (self.folder / "nested").mkdir()
                        (self.folder / "nested/keep.txt").write_bytes(b"keep")
                    before = {p.relative_to(self.folder): (p.stat().st_mtime_ns,
                              p.read_bytes() if p.is_file() else None)
                              for p in self.folder.rglob("*")}
                result = self.run_cli()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Refusing to overwrite existing non-package directory", result.stderr)
                self.assertFalse(self.zip.exists())
                if kind == "regular_file":
                    self.assertEqual(self.folder.read_bytes(), before)
                    self.folder.unlink()
                else:
                    self.assertEqual(before, {p.relative_to(self.folder): (p.stat().st_mtime_ns,
                                     p.read_bytes() if p.is_file() else None)
                                     for p in self.folder.rglob("*")})
                    for p in sorted(self.folder.rglob("*"), reverse=True):
                        p.unlink() if p.is_file() else p.rmdir()
                    self.folder.rmdir()

    def test_repackage_valid_previous_package(self):
        self.build()
        self.exe.write_bytes(b"MZ updated sender")
        self.build()
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), pack.FILES)
        self.assertEqual((self.folder / "hongwai-sender.exe").read_bytes(), self.exe.read_bytes())
        self.assertEqual(self.run_cli("--verify-only").returncode, 0)

    def test_legacy_upgrade_and_tampered_legacy_refused(self):
        self.build()
        (self.folder / "HongwaiSenderTray.exe").unlink()
        (self.folder / "hongwai-hotkey.exe").unlink()
        manifest = "".join(f"{pack.digest((self.folder / f).read_bytes())}  {f}\n"
                           for f in pack.LEGACY_PAYLOAD).encode()
        (self.folder / "SHA256SUMS.txt").write_bytes(manifest)
        with zipfile.ZipFile(self.zip, "w") as archive:
            for f in pack.LEGACY_FILES:
                archive.writestr(self.name + "/" + f, (self.folder / f).read_bytes())
        legacy_zip = self.zip.read_bytes()
        self.assertNotEqual(self.run_cli("--verify-only").returncode, 0)
        (self.folder / "hongwai-sender.exe").write_bytes(b"tampered")
        self.assertNotEqual(self.run_cli().returncode, 0)
        self.assertEqual(self.zip.read_bytes(), legacy_zip)
        with zipfile.ZipFile(self.zip) as archive:
            (self.folder / "hongwai-sender.exe").write_bytes(archive.read(self.name + "/hongwai-sender.exe"))
        self.build()
        self.assertEqual(self.run_cli("--verify-only").returncode, 0)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), pack.FILES)

    def test_invalid_tray_rejected_before_overwrite(self):
        self.build()
        before = self.zip.read_bytes()
        self.tray.write_bytes(b"invalid")
        self.assertNotEqual(self.run_cli().returncode, 0)
        self.assertEqual(self.zip.read_bytes(), before)

    def test_invalid_hotkey_rejected_before_overwrite(self):
        self.build()
        before = self.zip.read_bytes()
        self.hotkey.write_bytes(b"invalid")
        self.assertNotEqual(self.run_cli().returncode, 0)
        self.assertEqual(self.zip.read_bytes(), before)

    def test_spoofed_two_file_staging_and_unrelated_zip_are_refused(self):
        self.folder.mkdir(parents=True)
        (self.folder / "hongwai-sender.exe").write_bytes(b"unrelated")
        (self.folder / "SHA256SUMS.txt").write_bytes(b"unrelated")
        result = self.run_cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Refusing to overwrite existing non-package directory", result.stderr)
        self.assertEqual((self.folder / "hongwai-sender.exe").read_bytes(), b"unrelated")
        (self.folder / "hongwai-sender.exe").unlink()
        (self.folder / "SHA256SUMS.txt").unlink()
        self.folder.rmdir()
        with zipfile.ZipFile(self.zip, "w") as archive:
            archive.writestr("other/file.txt", b"keep-me")
        before = self.zip.read_bytes()
        result = self.run_cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Refusing to overwrite unrelated existing zip", result.stderr)
        self.assertEqual(self.zip.read_bytes(), before)

    def test_non_agpl_zip_with_valid_manifest_is_rejected(self):
        self.build()
        with zipfile.ZipFile(self.zip) as archive:
            contents = {f: archive.read(self.name + "/" + f) for f in pack.FILES}
        contents["LICENSE-AGPL-3.0.txt"] = b"Unrelated license"
        contents["SHA256SUMS.txt"] = "".join(
            f"{pack.digest(contents[f])}  {f}\n" for f in pack.PAYLOAD).encode("utf-8")
        with zipfile.ZipFile(self.zip, "w") as archive:
            for filename, data in contents.items():
                archive.writestr(self.name + "/" + filename, data)
        result = self.run_cli("--verify-only")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GNU AFFERO GENERAL PUBLIC LICENSE", result.stderr)

    def test_each_tampered_file_is_rejected(self):
        self.build()
        with zipfile.ZipFile(self.zip) as archive:
            contents = {n: archive.read(n) for n in archive.namelist()}
        for filename in pack.FILES:
            with self.subTest(filename=filename):
                with zipfile.ZipFile(self.zip, "w") as archive:
                    for name, data in contents.items():
                        archive.writestr(name, data + b"tampered" if name == self.name + "/" + filename else data)
                self.assertNotEqual(self.run_cli("--verify-only").returncode, 0)

    def test_missing_extra_duplicate_and_invalid_zip_rejected(self):
        self.build()
        with zipfile.ZipFile(self.zip) as archive:
            contents = {n: archive.read(n) for n in archive.namelist()}
        for mode in ["missing", "extra"]:
            with self.subTest(mode=mode):
                with zipfile.ZipFile(self.zip, "w") as archive:
                    for name, data in contents.items():
                        if mode != "missing" or not name.endswith("start-sender.bat"):
                            archive.writestr(name, data)
                    if mode == "extra":
                        archive.writestr("../unexpected", b"extra")
                self.assertNotEqual(self.run_cli("--verify-only").returncode, 0)
        self.zip.write_bytes(b"invalid zip")
        self.assertNotEqual(self.run_cli("--verify-only").returncode, 0)

    def test_non_pe_and_missing_input_rejected(self):
        self.exe.write_bytes(b"not PE")
        self.assertNotEqual(self.run_cli().returncode, 0)
        self.exe.unlink()
        self.assertNotEqual(self.run_cli().returncode, 0)
        self.assertFalse(self.output.exists())

    def test_unsafe_names_and_external_paths_rejected(self):
        for name in ["../escape", "..", ".", "bad/name", "bad\\name", "", "bad:name", "bad."]:
            with self.subTest(name=name):
                self.assertNotEqual(self.run_cli("--package-name", name).returncode, 0)
        for option in ["--sender-exe", "--tray-exe", "--output-dir"]:
            for path in ["C:/hongwai/file", "C:/hongwai-next-rustdesk/file", "C:/external/file", str(pack.ROOT)]:
                with self.subTest(option=option, path=path):
                    self.assertNotEqual(self.run_cli(option, path).returncode, 0)
        self.assertNotEqual(self.run_cli("--output-dir", str(pack.ROOT / "rustdesk-p0/dist")).returncode, 0)
        self.assertFalse(self.output.exists())

    def test_launcher_password_transport(self):
        self.build()
        launcher = (self.folder / "start-sender.bat").read_text(encoding="utf-8")
        for token in ["pause", "21118", "65535", "TryParse",
                      "setlocal DisableDelayedExpansion", "chcp 65001 >nul",
                      'cd /d "%~dp0"', "exit /b %SENDER_EXIT%",
                      "Read-Host '监听端口 [回车默认 21118]'", "$portText -eq ''",
                      "$portText -notmatch '^[0-9]+$'", "$port -lt 1", "$port -gt 65535",
                      "& '.\\hongwai-sender.exe' --port $port; exit $LASTEXITCODE",
                      "[Console]::OutputEncoding = [Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)"]:
            self.assertIn(token, launcher)
        for token in ["--password-stdin", "|", "%~1", "%1", "SENDER_PORT", "set /p",
                      "AsSecureString", "SecureStringToBSTR"]:
            self.assertNotIn(token, launcher)
        command = next(line for line in launcher.splitlines() if line.startswith("powershell.exe"))
        self.assertNotIn("%", command)
        self.assertNotIn("start-sender.bat 21119", pack.GUIDE)
        self.assertIn("直连局域网模式无传输层加密，请仅在受信任的局域网内使用。", pack.GUIDE)
        self.assertIn("无回显输入", pack.GUIDE)
        self.assertNotIn("掩码输入", pack.GUIDE)
        self.assertNotIn("123456", launcher)
        self.assertNotIn("--password ", launcher)
        self.assertNotRegex(launcher.lower(), r"(?:password|secret)\s*=\s*['\"]")
        self.assertNotIn("Set-Content", launcher)
        self.assertNotIn("Out-File", launcher)


if __name__ == "__main__":
    unittest.main()
