"""Build and verify the portable Windows screen sender (Python 3.10+, stdlib only)."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import stat
import zipfile

ROOT = Path(__file__).resolve().parents[1]
README_NAME = "README-Windows发送端说明.txt"
PAYLOAD = sorted(["hongwai-sender.exe", "start-sender.bat", README_NAME,
                  "LICENSE-AGPL-3.0.txt", "HongwaiSenderTray.exe", "hongwai-hotkey.exe"])
FILES = sorted(PAYLOAD + ["SHA256SUMS.txt"])
TRAY_FILES = sorted(set(FILES) - {"hongwai-hotkey.exe"})
LEGACY_PAYLOAD = sorted(set(PAYLOAD) - {"HongwaiSenderTray.exe", "hongwai-hotkey.exe"})
LEGACY_FILES = sorted(LEGACY_PAYLOAD + ["SHA256SUMS.txt"])
STAMP = (2026, 1, 1, 0, 0, 0)

LAUNCHER = r'''@echo off
chcp 65001 >nul
setlocal DisableDelayedExpansion
cd /d "%~dp0"
if exist "%LOCALAPPDATA%\HongwaiHotkey\pairing.dpapi" if exist "hongwai-hotkey.exe" start "" /b "hongwai-hotkey.exe" --background
powershell.exe -NoLogo -NoProfile -Command "$ErrorActionPreference='Stop'; try { [Console]::OutputEncoding = [Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false); $portText=Read-Host '监听端口 [回车默认 21118]'; if ($portText -eq '') { $portText='21118' }; $port=0; if ($portText -notmatch '^[0-9]+$' -or -not [int]::TryParse($portText,[ref]$port) -or $port -lt 1 -or $port -gt 65535) { throw 'Port must be an integer from 1 to 65535' }; & '.\hongwai-sender.exe' --port $port; exit $LASTEXITCODE } catch { Write-Host 'Sender failed. Check port and executable.'; exit 1 }"
set "SENDER_EXIT=%ERRORLEVEL%"
pause
exit /b %SENDER_EXIT%
'''

GUIDE = '''Windows 发送端部署（4 台电脑）
在每台 Windows 电脑分别解压本包，双击 HongwaiSenderTray.exe。也可用 start-sender.bat 进入命令行模式。
如需手动切屏和翻页，双击 hongwai-hotkey.exe，粘贴现场导播台生成的配对信息并验证。
按键由导播台分配。没有默认组合键。配对后发送端会自动拉起热键程序，两种发送端共用一份。
再次双击热键程序可解除本机配对或退出。热键只请求导播动作，不传输键盘或鼠标输入。
下列说明适用于命令行模式。
端口默认 21118；按回车接受，然后输入本次会话密码（发送端原生控制台无回显输入，至少6位）。
如 21118 被占用，在 PowerShell 交互提示时输入其他 1..65535 整数端口。
直连局域网模式无传输层加密，请仅在受信任的局域网内使用。
Windows 防火墙提示时允许“专用网络”，仅在可信局域网使用。
记录启动窗口显示的 LAN <ip>:<port> 和 remote_display。
在导演控制台 Director Console 的 DPAPI Vault 中输入相同密码，再添加 Source；
分别登记 4 台电脑的地址、端口和 remote_display。远端屏幕编号不是本机电视输出编号。
保持发送窗口开启；退出或错误后按任意键关闭窗口。
密码仅由发送端经控制台标准输入读入内存，不回显、不写入磁盘、不作为命令行参数。
安全边界：仅采集并发送屏幕，不提供键盘鼠标控制、文件传输或其他远程管理功能。
本软件适用 AGPL-3.0，许可证见 LICENSE-AGPL-3.0.txt；再分发时须履行对应源码、
修改和构建说明等许可义务；本便携包不替代对应源码交付。
'''


def inside(value):
    path = Path(value).resolve()
    if path == ROOT or not path.is_relative_to(ROOT):
        raise ValueError("Path must resolve strictly inside C:/hongwai-next")
    return path


def digest(data):
    return hashlib.sha256(data).hexdigest()


def is_link_or_reparse(path):
    return path.is_symlink() or bool(
        getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def validate_contents(contents, payload):
    if b"GNU AFFERO GENERAL PUBLIC LICENSE" not in contents["LICENSE-AGPL-3.0.txt"]:
        raise ValueError("License must contain GNU AFFERO GENERAL PUBLIC LICENSE")
    manifest = "".join(f"{digest(contents[item])}  {item}\n" for item in payload)
    if contents["SHA256SUMS.txt"] != manifest.encode("utf-8"):
        raise ValueError("SHA256SUMS.txt verification failed")


def validate_previous_package(staging):
    message = "Refusing to overwrite existing non-package directory"
    if is_link_or_reparse(staging) or not staging.is_dir():
        raise ValueError(message)
    children = list(staging.iterdir())
    names = sorted(p.name for p in children)
    if (names not in (FILES, TRAY_FILES, LEGACY_FILES)
            or any(is_link_or_reparse(p) or not p.is_file() for p in children)):
        raise ValueError(message)
    try:
        validate_contents({item: (staging / item).read_bytes() for item in names},
                          [item for item in names if item != "SHA256SUMS.txt"])
    except ValueError as error:
        raise ValueError(message) from error


def verify_zip(path, name, allow_legacy=False):
    with zipfile.ZipFile(path) as archive:
        names = sorted(archive.namelist())
        files = FILES
        if allow_legacy:
            for previous in (TRAY_FILES, LEGACY_FILES):
                if names == sorted(name + "/" + item for item in previous):
                    files = previous
        if names != sorted(name + "/" + item for item in files):
            raise ValueError("Zip must contain the exact sender file inventory")
        if any(i.is_dir() or i.flag_bits & 1 or
               ((i.external_attr >> 16) & 0o170000) == 0o120000 for i in archive.infolist()):
            raise ValueError("Zip contains invalid file entries")
        contents = {item: archive.read(name + "/" + item) for item in files}
    validate_contents(contents, [item for item in files if item != "SHA256SUMS.txt"])
    return contents


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    preferred = ROOT / "rustdesk-p0/target/sender-build/release/hongwai-sender.exe"
    parser.add_argument("--sender-exe", type=Path, default=preferred if preferred.is_file()
                        else ROOT / "rustdesk-p0/target/release/hongwai-sender.exe")
    parser.add_argument("--tray-exe", type=Path, default=ROOT / "win-sender-tray/publish/HongwaiSenderTray.exe")
    parser.add_argument("--hotkey-exe", type=Path, default=ROOT / "win-hotkey/publish/hongwai-hotkey.exe")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--package-name", default="hongwai-sender-win-x64")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not ROOT.is_relative_to(Path("C:/hongwai-next").resolve()):
            raise ValueError("Packager must run from C:/hongwai-next")
        name = args.package_name
        if (not name or name in (".", "..") or name.endswith(".") or
                any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-" for c in name)):
            raise ValueError("Unsafe package name")
        sender = inside(args.sender_exe)
        tray = inside(args.tray_exe)
        hotkey = inside(args.hotkey_exe)
        output = inside(args.output_dir)
        protected = ROOT / "rustdesk-p0"
        if output == protected or output.is_relative_to(protected):
            raise ValueError("Cannot write distribution into rustdesk-p0")
        staging_entry = output / name
        zip_entry = output / (name + ".zip")
        if not args.verify_only and (staging_entry.exists() or staging_entry.is_symlink()):
            validate_previous_package(staging_entry)
        if not args.verify_only and (zip_entry.exists() or zip_entry.is_symlink()):
            if is_link_or_reparse(zip_entry) or not zip_entry.is_file():
                raise ValueError("Refusing to overwrite unrelated existing zip")
            try:
                verify_zip(zip_entry, name, allow_legacy=True)
            except (OSError, ValueError, zipfile.BadZipFile):
                raise ValueError("Refusing to overwrite unrelated existing zip") from None
        staging = inside(staging_entry)
        zip_path = inside(zip_entry)
        if staging != output / name or zip_path != output / (name + ".zip"):
            raise ValueError("Package destinations must not be redirected by links")
        if any(source == staging or source.is_relative_to(staging) or source == zip_path for source in (sender, tray, hotkey)):
            raise ValueError("Output would overwrite sender input")
        if not args.verify_only:
            if not sender.is_file():
                raise ValueError("Sender executable must be a regular file")
            with sender.open("rb") as stream:
                if stream.read(2) != b"MZ":
                    raise ValueError("Sender executable is missing MZ PE header")
            if not tray.is_file() or tray.read_bytes()[:2] != b"MZ":
                raise ValueError("Tray executable is missing or missing MZ PE header")
            if not hotkey.is_file() or hotkey.read_bytes()[:2] != b"MZ":
                raise ValueError("Hotkey executable is missing or missing MZ PE header")
            license_source = ROOT / "rustdesk-p0/LICENCE"
            license_path = inside(license_source)
            if license_source.is_symlink() or license_path != license_source.resolve():
                raise ValueError("License must not be redirected by links")
            if not license_path.is_file():
                raise ValueError("Missing rustdesk-p0/LICENCE")
            if "GNU AFFERO GENERAL PUBLIC LICENSE" not in license_path.read_text(encoding="utf-8"):
                raise ValueError("License must contain GNU AFFERO GENERAL PUBLIC LICENSE")
            # Resolve and validate every destination before removing an old staging tree.
            for item in FILES:
                destination = inside(staging / item)
                if destination.parent != staging:
                    raise ValueError("Staging file escapes package directory")
            if staging.exists():
                validate_previous_package(staging)
                shutil.rmtree(staging)
            staging.mkdir(parents=True)
            shutil.copyfile(sender, staging / "hongwai-sender.exe")
            shutil.copyfile(tray, staging / "HongwaiSenderTray.exe")
            shutil.copyfile(hotkey, staging / "hongwai-hotkey.exe")
            shutil.copyfile(license_path, staging / "LICENSE-AGPL-3.0.txt")
            for filename, content in [("start-sender.bat", LAUNCHER), (README_NAME, GUIDE)]:
                (staging / filename).write_bytes(content.replace("\n", "\r\n").encode("utf-8"))
            sums = "".join(f"{digest((staging / item).read_bytes())}  {item}\n" for item in PAYLOAD)
            (staging / "SHA256SUMS.txt").write_bytes(sums.encode("utf-8"))
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for item in FILES:
                    info = zipfile.ZipInfo(name + "/" + item, STAMP)
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.create_system = 0
                    info.external_attr = 0x20
                    archive.writestr(info, (staging / item).read_bytes())
        verify_zip(zip_path, name)
        print(json.dumps({"package_dir": str(staging), "zip_path": str(zip_path),
                          "zip_sha256": digest(zip_path.read_bytes()), "files": FILES}, ensure_ascii=True))
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
