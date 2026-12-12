"""离线便携发送端打包与完整性校验；不运行发送端或 FFmpeg。"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import tempfile
import zipfile

WORKSPACE = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "hongwai-cast-sender-win-x64.zip"
README_NAME = "README-高速投屏发送端说明.txt"
MANIFEST = "SHA256SUMS.txt"
REQUIRED = {"HongwaiCast.exe", "hongwai-hotkey.exe", "ffmpeg.exe", "FFmpeg-LICENSE.txt", README_NAME}
README = r"""高速投屏发送端使用说明

一、完整解压压缩包到一个文件夹，双击 HongwaiCast.exe。
二、填写导播接收机的私网 IPv4 地址，选择机位：
    机位1（产品）、机位2（数据）、机位3（模型）、机位4（智能体）。
    起始端口默认22118，实际端口为起始端口加机位序号减一（默认22118~22121）。
三、选择本机要共享的屏幕、画质与帧率，编码器建议使用自动选择。
四、如果导播台设置了投屏口令，请填写相同口令；留空为局域网免密。
    口令为10至64位安全英文字符，不可包含空白及 & ? # %。
五、点击“开始共享”，并在导播台确认画面；本机编码发送状态不代表接收成功。
六、“测试推流（5秒）”会向当前所选机位发送测试画面，可能替换该机位画面。
    正在共享时不能测试。点击“停止共享”或关闭窗口结束发送。
七、如需切源和翻页，双击 hongwai-hotkey.exe，粘贴现场导播生成的配对信息并验证。
    默认不设键。配对后两种发送端都会自动拉起同一个热键程序，按键由导播台统一配置。
    再次双击热键程序可解除本机配对或退出。只发送指定的导播动作，不传输原始键鼠输入。

接收机地址、起始端口、机位、画质和编码器自动保存在
%LOCALAPPDATA%\HongwaiCast\settings.json；投屏口令绝不写入偏好文件。
下次双击打开后点击“开始共享”即可；如有口令需重新输入。
仅发送所选屏幕画面，不提供远程键盘鼠标控制，不发送声音。
连接失败时请确认导播台机位已开启、地址正确且防火墙允许对应端口。
口令不匹配时请核对导播台口令。显卡不可用时可选择其他编码器。
请保留同目录 ffmpeg.exe 与 FFmpeg-LICENSE.txt，许可条款见该文件。
SHA256SUMS.txt 列出全部载荷文件的校验值，用于检测损坏，不能代替来源认证。
本包无需安装 .NET，适用于64位 Windows；首次打开可能稍慢。
"""


class PackageError(ValueError):
    """打包输入或包校验失败。"""


def inside(path: Path, root: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise PackageError("路径越出允许的工作目录")
    return resolved


def layout(root: Path, output: Path | None) -> tuple[Path, Path]:
    root = inside(Path(root), WORKSPACE)
    expected = root / "dist" / PACKAGE_NAME
    requested = expected if output is None else Path(output)
    if not requested.is_absolute():
        requested = root / requested
    # Only the designated package file can be replaced. Never delete directories.
    if requested.absolute() != expected.absolute():
        raise PackageError("只允许写入指定的发送端压缩包路径")
    if requested.is_symlink() or (requested.exists() and not requested.is_file()):
        raise PackageError("拒绝覆盖非包文件或目录")
    inside(requested, root)
    return root, requested


def digest_file(path: Path) -> str:
    with path.open("rb") as stream:
        return digest_stream(stream)


def digest_stream(stream) -> str:
    checksum = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        checksum.update(block)
    return checksum.hexdigest()


def allowed_name(name: str) -> bool:
    if "/" in name or "\\" in name or ":" in name or name in {".", ".."}:
        return False
    return name in REQUIRED or (name.lower().endswith(".dll") and name.isascii())


def verify_package(root: Path = WORKSPACE, output: Path | None = None, *, allow_previous=False) -> Path:
    root, output = layout(root, output)
    try:
        with zipfile.ZipFile(output) as archive:
            names = archive.namelist()
            if len(names) != len(set(n.casefold() for n in names)):
                raise PackageError("压缩包存在重复文件")
            required = REQUIRED - {"hongwai-hotkey.exe"} if allow_previous else REQUIRED
            if MANIFEST not in names or not required.issubset(names):
                raise PackageError("压缩包缺少必需文件")
            if any(n != MANIFEST and not allowed_name(n) for n in names):
                raise PackageError("压缩包存在非法路径或非包文件")
            if any(i.is_dir() or i.flag_bits & 1 or (i.external_attr >> 16) & 0o170000 == 0o120000 for i in archive.infolist()):
                raise PackageError("压缩包包含目录、符号链接或加密条目")
            info = archive.getinfo(MANIFEST)
            if info.file_size > 1024 * 1024:
                raise PackageError("哈希清单过大")
            entries: dict[str, str] = {}
            for line in archive.read(MANIFEST).decode("utf-8").splitlines():
                checksum, separator, name = line.partition("  ")
                if not separator or len(checksum) != 64 or any(c not in "0123456789abcdef" for c in checksum) or name in entries or not allowed_name(name):
                    raise PackageError("哈希清单格式无效或重复")
                entries[name] = checksum
            if set(entries) != set(names) - {MANIFEST}:
                raise PackageError("哈希清单与压缩包文件不完全一致")
            for name, expected in entries.items():
                with archive.open(name) as stream:
                    actual = digest_stream(stream)
                if actual != expected:
                    raise PackageError("文件哈希不匹配：" + name)
    except (OSError, zipfile.BadZipFile, UnicodeError, RuntimeError) as error:
        raise PackageError("压缩包无法读取或已损坏") from error
    return output


def build_package(root: Path = WORKSPACE, output: Path | None = None) -> Path:
    root, output = layout(root, output)
    sources = {
        "HongwaiCast.exe": root / "cast-sender/publish/HongwaiCast.exe",
        "hongwai-hotkey.exe": root / "win-hotkey/publish/hongwai-hotkey.exe",
        "ffmpeg.exe": root / "dist/cast-tools/ffmpeg.exe",
        "FFmpeg-LICENSE.txt": root / "dist/cast-tools/FFmpeg-LICENSE.txt",
    }
    publish = inside(root / "cast-sender/publish", root)
    # Multi-file publishes may require DLLs. Debug symbols and unrelated files
    # are deliberately excluded; the current publish is self-contained single-file.
    for path in publish.glob("*.dll"):
        if path.name in sources:
            raise PackageError("发布文件名冲突")
        sources[path.name] = path
    for name, path in sources.items():
        if not allowed_name(name) or not inside(path, root).is_file():
            raise PackageError("缺少必需文件或文件路径不合法：" + name)
    output.parent.mkdir(parents=True, exist_ok=True)
    # An existing unrelated ZIP is never overwritten, even at the target name.
    if output.exists():
        verify_package(root, output, allow_previous=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".cast-package-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            checksums = {}
            for name, path in sorted(sources.items()):
                archive.write(path, name)
                # Hash the exact archived bytes, not a potentially changed source.
                with archive.open(name) as stream:
                    checksums[name] = digest_stream(stream)
            readme = README.encode("utf-8-sig")
            archive.writestr(README_NAME, readme)
            checksums[README_NAME] = hashlib.sha256(readme).hexdigest()
            archive.writestr(MANIFEST, "".join(f"{checksum}  {name}\n" for name, checksum in sorted(checksums.items())))
        temporary.replace(output)
        temporary = None
        verify_package(root, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", action="store_true", help="仅校验现有压缩包")
    parser.add_argument("--output", type=Path, help="仅接受工作目录内的标准包路径")
    args = parser.parse_args()
    try:
        result = (verify_package if args.verify_only else build_package)(output=args.output)
        print("校验通过：", result)
        print("大小：", result.stat().st_size, "字节")
        print("SHA256：", digest_file(result))
        return 0
    except (PackageError, OSError) as error:
        print("打包或校验失败：", error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
