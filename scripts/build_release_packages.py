"""Build separated, checksummed offline Studio packages using only stdlib."""
import argparse
import os
from pathlib import Path
import shutil
import tempfile
import zipfile
try:
    from .import_models_pack import safe_workspace_path as safe_path, files, write_sums, verify_tree, extract_verified
except ImportError:
    from import_models_pack import safe_workspace_path as safe_path, files, write_sums, verify_tree, extract_verified

ROOT = Path(__file__).resolve().parents[1]
APP = 'HongwaiStudio-App-win-x64'
MODELS = 'HongwaiStudio-Models-win-x64'
EXCLUDED = {'models', 'data', '.git', '__pycache__', 'logs', '.env', '.aws', '.codex', '.agents'}
DIRECTOR_ASSETS = ('templates/director.html', 'templates/hotkeys.html', 'static/css/hotkeys.css',
                   'static/js/director-console.js', 'static/js/modules/app-hotkeys.js')


def copy_tree(source, target, exclude=True):
    safe_path(source)
    for name, p in files(source).items():
        parts = Path(name).parts
        if exclude and (any(x.lower() in EXCLUDED for x in parts) or p.suffix.lower() in {'.pyc', '.pyo', '.db', '.sqlite', '.pt', '.pem', '.key'}):
            continue
        dest = safe_path(target/name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dest)


def batch(path, command):
    path.write_bytes(('@echo off\nchcp 65001 >nul\ncd /d "%~dp0"\nset "PY=python"\nif exist "python-env\\python.exe" set "PY=%~dp0python-env\\python.exe"\n"%PY%" '+command+' %*\npause\n').replace('\n', '\r\n').encode('utf-8'))


def archive(root, target):
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
        for name,p in sorted(files(root).items()):
            z.write(p, name)


def verify_hotkey_payload(app_dir):
    """Both bundled senders must ship the same companion, even after repackaging."""
    from hashlib import sha256
    if not (app_dir/'templates/hotkeys.html').is_file():
        return  # Legacy Studio package without the hotkey desk.
    for name in DIRECTOR_ASSETS:
        if (app_dir/name).read_bytes() != (app_dir/'corresponding-source'/name).read_bytes():
            raise ValueError('Director 编译时引用的导播台文件与主包不一致')
    checksums = set()
    for archive_name, member in (('hongwai-sender-win-x64.zip','hongwai-sender-win-x64/hongwai-hotkey.exe'),
                                 ('hongwai-cast-sender-win-x64.zip','hongwai-hotkey.exe')):
        path = app_dir/'dist'/archive_name
        if not path.is_file():
            if archive_name == 'hongwai-cast-sender-win-x64.zip': continue
            raise ValueError('缺少 Windows 发送端')
        with zipfile.ZipFile(path) as inner:
            if inner.namelist().count(member) != 1 or not inner.getinfo(member).file_size:
                raise ValueError('发送端缺少唯一的热键程序')
            h = sha256()
            with inner.open(member) as stream:
                for chunk in iter(lambda: stream.read(1024*1024), b''):
                    h.update(chunk)
            checksums.add(h.digest())
    if len(checksums) != 1:
        raise ValueError('两个发送端的热键程序版本不一致')


def build_app(root=ROOT, include_python_env=False, shell_publish_dir='publish'):
    root = safe_path(root/'scripts').parent
    out = safe_path(root/'dist/release')
    out.mkdir(parents=True, exist_ok=True)
    dest = safe_path(out/APP)
    if dest.exists():
        files(dest)
        shutil.rmtree(dest)
    dest.mkdir()
    if shell_publish_dir not in ('publish', 'publish-next'):
        raise ValueError('Invalid shell publish directory')
    copy_tree(root/'desktop-shell'/shell_publish_dir, dest)
    for name in ('app', 'templates', 'static', 'scripts'):
        copy_tree(root/name, dest/name)
    for name in ('director-runtime/target/release/hongwai-director.exe', 'rustdesk-p0/target/release/librustdesk.dll', 'dist/hongwai-sender-win-x64.zip'):
        src = safe_path(root/name)
        dst = dest/name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    cast_tools = ('dist/cast-tools/ffmpeg.exe', 'dist/cast-tools/FFmpeg-LICENSE.txt')
    include_cast_tools = all(safe_path(root/name).is_file() for name in cast_tools)
    optional = list(cast_tools) if include_cast_tools else []
    optional.append('dist/hongwai-cast-sender-win-x64.zip')
    for name in optional:
        src = safe_path(root/name)
        if src.is_file():
            dst = dest/name
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    if not (dest/'HongwaiStudio.exe').is_file():
        raise ValueError('缺少自包含发布 HongwaiStudio.exe')
    for name in ('start-director-voice.bat', 'stop-director.bat'):
        shutil.copy2(safe_path(root/name), dest/name)
    shutil.copy2(safe_path(root/'rustdesk-p0/LICENCE'), dest/'LICENSE-AGPL-3.0.txt')
    compliance = dest/'compliance'
    compliance.mkdir()
    shutil.copy2(root/'docs/p4/compliance-manifest.json', compliance/'compliance-manifest.json')
    # Include actual corresponding source and build documentation, not an empty source offer.
    sources = dest/'corresponding-source'
    # Rust's include_str!/include_bytes! paths are relative to src/transport.rs.
    if (dest/'templates/hotkeys.html').is_file():
        for name in DIRECTOR_ASSETS:
            target = sources/name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest/name, target)
        verify_hotkey_payload(dest)
    for name in ('rustdesk-p0', 'director', 'director-runtime', 'desktop-shell', 'docs',
                 'win-hotkey', 'win-sender-tray', 'cast-sender'):
        src = root/name
        entries = {}
        for directory, dirs, names in os.walk(src, followlinks=False):
            excluded_dirs = EXCLUDED | {'target', 'build', 'publish', 'publish-next', 'obj',
                                         '.dart_tool', 'node_modules', 'ephemeral', '.plugin_symlinks'}
            if Path(directory).name != 'src':
                excluded_dirs.add('bin')
            dirs[:] = [n for n in dirs if n.lower() not in excluded_dirs]
            for n in dirs:
                safe_path(Path(directory)/n)
            for n in names:
                p = safe_path(Path(directory)/n)
                entries[p.relative_to(src).as_posix()] = p
        for relative,p in entries.items():
            if any(x.lower() in EXCLUDED for x in Path(relative).parts):
                continue
            if p.suffix.lower() in {'.pyc', '.dll', '.exe', '.pdb', '.zip'}:
                continue
            dst = sources/name/relative
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst)
    notice = 'AGPL-3.0：动态加载 librustdesk.dll 不免除许可义务。对应源码及修改后的完整文件位于 corresponding-source/（含 rustdesk-p0/libs/hbb_common、director、director-runtime），应用 Python 源码位于 app/、scripts/。修改文件/补丁基线、提交、依赖及合规清单见 compliance/compliance-manifest.json；构建说明及硬件验收边界见 corresponding-source/docs/。完整修改文件可对清单基线生成补丁。分发前须复核源码、版权通知、第三方许可、网络交互源码访问及发送端能力限制；本构建不表示硬件验收或对外发布批准。\n'
    if include_cast_tools:
        notice += 'FFmpeg 许可条款见 dist/cast-tools/FFmpeg-LICENSE.txt。\n'
    (dest/'THIRD_PARTY_NOTICES.txt').write_text(notice, encoding='utf-8')
    if include_python_env:
        # Explicit read-only exception for the requested isolated environment.
        env = Path('C:/hongwai-next-tools/python-env')
        if env.is_symlink() or getattr(env.stat(), 'st_file_attributes', 0) & 0x400:
            raise ValueError('Python 环境不能是重解析点')
        def ignore(directory, names):
            ignored = []
            for name in names:
                p = Path(directory)/name
                if p.is_symlink() or getattr(p.lstat(), 'st_file_attributes', 0) & 0x400:
                    raise ValueError('Python 环境包含重解析点')
                if name in {'__pycache__', '.git'} or name.endswith('.pyc'):
                    ignored.append(name)
            return ignored
        shutil.copytree(env, dest/'python-env', ignore=ignore)
    batch(dest/'安装主程序.bat', '"%~dp0scripts\\install_studio.py"')
    batch(dest/'卸载程序.bat', '"%~dp0scripts\\install_studio.py" --uninstall')
    (dest/'使用说明.txt').write_text('声纹智能导播一体台\n双击 HongwaiStudio.exe 启动；需要 Edge WebView2 Runtime。\n'+('已包含隔离 Python 环境。' if include_python_env else '未包含 Python 环境，需自行准备 Python 及项目运行依赖；可用 --include-python-env 重建零 Python 依赖包。')+'\n离线模型独立提供，运行 导入模型包.bat --archive <模型zip> --install-dir <安装目录>。\n安全隔离模式：所有安装/导入路径须位于 C:/hongwai-next 内；默认 LOCALAPPDATA 路径及桌面/开始菜单在工作区外时拒绝写入。\n卸载默认保留用户数据。使用 --install-dir 显式指定同一安装目录。\n'+notice, encoding='utf-8')
    write_sums(dest, 'SHA256SUMS.txt')
    verify_tree(dest, 'SHA256SUMS.txt')
    archive(dest, out/(APP+'.zip'))
    write_release_sums(out)
    return dest


def write_release_sums(out):
    from hashlib import sha256
    try:
        from .import_models_pack import digest
    except ImportError:
        from import_models_pack import digest
    (out/'SHA256SUMS.txt').write_text(''.join(digest(p)+'  '+p.name+'\n' for p in sorted(out.glob('*.zip'))), encoding='utf-8')


def build_models(root=ROOT):
    out = safe_path(root/'dist/release')
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.models-build-', dir=out) as temp:
        stage = Path(temp)
        copy_tree(root/'models', stage/'models', exclude=False)
        (stage/'scripts').mkdir()
        shutil.copy2(root/'scripts/import_models_pack.py', stage/'scripts/import_models_pack.py')
        batch(stage/'导入模型包.bat', '"%~dp0scripts\\import_models_pack.py"')
        (stage/'MODELS_LICENSE_NOTICE.txt').write_text('离线模型的许可与用途限制以随模型分发的 LICENSE/README 为准。包括 SenseVoice、ERes2Net/CAM++、WeSpeaker、FSMN-VAD、Vosk、sherpa 模型；主程序 AGPL-3.0 不替代各模型许可证。对外分发前逐项核对来源和再分发授权。', encoding='utf-8')
        write_sums(stage, 'MODELS_SHA256SUMS.txt')
        archive(stage, out/(MODELS+'.zip'))
    write_release_sums(out)
    return out/(MODELS+'.zip')


def verify_release(root=ROOT):
    out = safe_path(root/'dist/release')
    verify_tree(out/APP, 'SHA256SUMS.txt')
    verify_hotkey_payload(out/APP)
    try:
        from .import_models_pack import digest
    except ImportError:
        from import_models_pack import digest
    expected = {}
    for line in (out/'SHA256SUMS.txt').read_text(encoding='utf-8').splitlines():
        checksum, name = line.split('  ', 1)
        if name not in {APP+'.zip', MODELS+'.zip'} or name in expected:
            raise ValueError('非法发布清单')
        expected[name] = checksum
    if set(expected) != {p.name for p in out.glob('*.zip')} or APP+'.zip' not in expected:
        raise ValueError('发布归档集合不匹配')
    for name, checksum in expected.items():
        if digest(out/name) != checksum:
            raise ValueError('发布归档 SHA-256 失败')
        with tempfile.TemporaryDirectory(prefix='.verify-', dir=out) as temp:
            extract_verified(out/name, Path(temp), 'SHA256SUMS.txt' if name == APP+'.zip' else 'MODELS_SHA256SUMS.txt', max_total=64*1024**3 if name == APP+'.zip' else 12*1024**3)
            if name == APP+'.zip':
                verify_hotkey_payload(Path(temp))
    print('主包及已有模型包完整性校验通过')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--app-only', action='store_true')
    parser.add_argument('--include-python-env', action='store_true')
    parser.add_argument('--build-models-pack', action='store_true')
    parser.add_argument('--verify-only', action='store_true')
    parser.add_argument('--verify', action='store_true', help='Verify archives after building')
    parser.add_argument('--shell-publish-dir', choices=('publish', 'publish-next'), default='publish')
    args = parser.parse_args()
    if args.verify_only:
        verify_release()
    else:
        if args.app_only or not args.build_models_pack:
            print(build_app(include_python_env=args.include_python_env, shell_publish_dir=args.shell_publish_dir))
        if args.build_models_pack:
            print(build_models())
        if args.verify:
            verify_release()

if __name__ == '__main__':
    main()
