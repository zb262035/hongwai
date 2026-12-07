"""Verified Studio installer. Protected paths and reparse points are rejected."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
try:
    from .import_models_pack import safe_install_path as safe_path, verify_tree, files, member_name
except ImportError:
    from import_models_pack import safe_install_path as safe_path, verify_tree, files, member_name

MARKER = '.hongwai-studio-install.json'


def webview_ready():
    if os.name != 'nt':
        return False
    import winreg
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(hive, r'SOFTWARE\Microsoft\EdgeUpdate\Clients', 0, winreg.KEY_READ | view) as key:
                    for i in range(winreg.QueryInfoKey(key)[0]):
                        with winreg.OpenKey(key, winreg.EnumKey(key, i)) as child:
                            if 'WebView2' in winreg.QueryValueEx(child, 'name')[0] and winreg.QueryValueEx(child, 'pv')[0] != '0.0.0.0':
                                return True
            except OSError:
                pass
    return False


def create_shortcuts(target):
    target = safe_path(target)
    locations = [Path(os.environ.get('USERPROFILE', ''))/'Desktop',
                 Path(os.environ.get('APPDATA', ''))/'Microsoft/Windows/Start Menu/Programs']
    links = []
    for folder in locations:
        link = safe_path(folder/'HongwaiStudio.lnk')
        link.parent.mkdir(parents=True, exist_ok=True)
        def quote(value):
            return "'"+str(value).replace("'", "''")+"'"
        command = "$s=(New-Object -ComObject WScript.Shell).CreateShortcut("+quote(link)+");$s.TargetPath="+quote(target/'HongwaiStudio.exe')+";$s.WorkingDirectory="+quote(target)+";$s.Save()"
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command], check=True)
        links.append(str(link))
    return links


def install(source, target, shortcuts=True):
    source, target = safe_path(source), safe_path(target)
    installed_files = sorted(verify_tree(source, 'SHA256SUMS.txt')) + ['SHA256SUMS.txt']
    if source == target or source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError('安装源和目标不可重叠')
    if target.exists():
        raise ValueError('目标已存在，请先卸载；不覆盖用户文件')
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.studio-stage-', dir=target.parent))
    try:
        shutil.copytree(source, stage, dirs_exist_ok=True)
        verify_tree(stage, 'SHA256SUMS.txt')
        (stage/MARKER).write_text(json.dumps({'version': 1, 'installed_files': installed_files, 'shortcuts': []}), encoding='utf-8')
        stage.rename(target)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    links = create_shortcuts(target) if shortcuts and os.name == 'nt' else []
    (target/MARKER).write_text(json.dumps({'version': 1, 'installed_files': installed_files, 'shortcuts': links}), encoding='utf-8')
    print('安装完成:', target)
    print('WebView2 Runtime 已就绪' if webview_ready() else '未检测到 Edge WebView2 Runtime，请安装微软 WebView2 Evergreen Runtime。')
    if not (target/'models').is_dir():
        print('models/ 未就绪，请运行 导入模型包.bat，导入约 4.5GB 离线模型包。')
    return target


def uninstall(target, keep_data=True):
    target = safe_path(target)
    files(target)  # Reject every nested reparse point before deleting anything.
    marker = json.loads((target/MARKER).read_text(encoding='utf-8'))
    if marker.get('version') != 1:
        raise ValueError('不是本安装器创建的目录')
    installed = marker.get('installed_files')
    links = marker.get('shortcuts', marker.get('links', []))
    if not isinstance(installed, list) or not all(isinstance(n, str) for n in installed):
        raise ValueError('安装记录缺少程序文件清单，拒绝推测删除范围')
    program = []
    for name in installed:
        member_name(name)
        p = safe_path(target/name)
        if not p.is_relative_to(target) or p == target:
            raise ValueError('非法安装文件记录')
        # Even a manifest must not turn runtime assets into program files.
        if Path(name).parts[0].casefold() not in {'models', 'data', 'logs'}:
            program.append(p)
    for link in links:
        p = safe_path(link)
        if p.name != 'HongwaiStudio.lnk':
            raise ValueError('非法快捷方式记录')
    for link in links:
        Path(link).unlink(missing_ok=True)
    for p in program:
        p.unlink(missing_ok=True)
    (target/MARKER).unlink()
    if not keep_data:
        for name in ('models', 'data', 'logs'):
            p = safe_path(target/name)
            if p.is_dir():
                shutil.rmtree(p)
                print('已清理:', p)
    for p in sorted(target.rglob('*'), key=lambda p: len(p.parts), reverse=True):
        if p.is_dir() and not any(p.iterdir()):
            p.rmdir()
    retained = sorted(str(p.relative_to(target)) for p in target.rglob('*') if p.is_file())
    if not any(target.iterdir()):
        target.rmdir()
    print('卸载完成；保留路径:', ', '.join(retained) or '无')
    print('外部用户数据保持原样（不在本安装文件清单内）。')


def main():
    parser = argparse.ArgumentParser(description='主程序安装/卸载（工作区隔离模式）')
    parser.add_argument('--install-dir', type=Path, default=Path(os.environ.get('LOCALAPPDATA', ''))/'Programs/HongwaiStudio')
    parser.add_argument('--uninstall', action='store_true')
    parser.add_argument('--keep-data', action='store_true', default=True)
    parser.add_argument('--purge-data', action='store_true', help='清理安装目录内 models/data/logs')
    args = parser.parse_args()
    try:
        if args.uninstall:
            uninstall(args.install_dir, keep_data=not args.purge_data)
        else:
            install(Path(__file__).resolve().parents[1], args.install_dir)
    except (ValueError, OSError) as exc:
        parser.exit(1, '安装操作失败: '+str(exc)+'\n')

if __name__ == '__main__':
    main()
