"""Offline model importer and shared fail-closed package validation (stdlib only)."""
import argparse
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import tempfile
import zipfile

WORKSPACE = Path('C:/hongwai-next')
MAX_TOTAL = 12 * 1024**3
MAX_FILE = 4 * 1024**3


def checked_path(path):
    p = Path(os.path.abspath(path))
    for part in [p, *p.parents]:
        if part.exists() or part.is_symlink():
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError('禁止符号链接/重解析点: ' + str(part))
    return p


def safe_workspace_path(path):
    p = checked_path(path)
    root = WORKSPACE.absolute()
    # A linked checkout under the development root owns only its own builds.
    checkout = Path(__file__).resolve().parents[1]
    if checkout.is_relative_to(root) and (checkout / '.git').is_file():
        root = checkout
    if not p.is_relative_to(root) or p == root:
        raise ValueError('路径必须位于 C:/hongwai-next 内部，禁止操作受保护目录')
    return p


def safe_install_path(path):
    p = checked_path(path)
    protected = ['C:/hongwai', 'C:/hongwai-next-rustdesk',
                 os.environ.get('SystemRoot', 'C:/Windows')]
    if any(p.is_relative_to(Path(x).absolute()) for x in protected):
        raise ValueError('禁止操作受保护目录: ' + str(p))
    roots = [Path(p.anchor), Path('C:/Program Files'), Path('C:/Program Files (x86)'),
             Path(os.environ.get('ProgramData', 'C:/ProgramData'))]
    if any(p == x.absolute() for x in roots):
        raise ValueError('禁止操作系统根目录: ' + str(p))
    return p


# Backward compatible build-only entry point.
safe_path = safe_workspace_path


def member_name(name):
    if not name or '\\' in name or ':' in name or name.startswith('/'):
        raise ValueError('非法归档路径: ' + name)
    parts = name.rstrip('/').split('/')
    if any(x in ('', '.', '..') or x.endswith((' ', '.')) or
           x.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *('COM'+str(i) for i in range(1,10)), *('LPT'+str(i) for i in range(1,10))}
           for x in parts) or PureWindowsPath(name).drive:
        raise ValueError('非法归档路径: ' + name)
    return name.rstrip('/')


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def files(root):
    safe_install_path(root)
    result = {}
    seen = set()
    for p in Path(root).rglob('*'):
        safe_install_path(p)
        if p.is_file():
            name = member_name(p.relative_to(root).as_posix())
            if name.casefold() in seen:
                raise ValueError('重复文件名')
            seen.add(name.casefold())
            result[name] = p
    return result


def write_sums(root, name):
    entries = files(root)
    (Path(root)/name).write_text(''.join(digest(p)+'  '+n+'\n' for n,p in sorted(entries.items()) if n != name), encoding='utf-8')


def verify_tree(root, name):
    entries = files(root)
    if name not in entries:
        raise ValueError('缺少校验清单: ' + name)
    expected = {}
    for line in (Path(root)/name).read_text(encoding='utf-8').splitlines():
        match = re.fullmatch(r'([0-9a-f]{64})  (.+)', line)
        if not match:
            raise ValueError('校验清单格式错误')
        checksum, n = match.groups()
        member_name(n)
        if n in expected or n == name:
            raise ValueError('重复清单条目')
        expected[n] = checksum
    if set(expected) != set(entries) - {name}:
        raise ValueError('清单文件集合不匹配')
    for n, checksum in expected.items():
        if digest(entries[n]) != checksum:
            raise ValueError('SHA-256 校验失败: '+n)
    return expected


def extract_verified(archive, staging, manifest, max_total=MAX_TOTAL, max_file=MAX_FILE):
    safe_install_path(archive)
    safe_install_path(staging)
    with zipfile.ZipFile(archive) as z:
        seen, total = set(), 0
        for info in z.infolist():
            n = member_name(info.filename)
            key = n.casefold()
            mode = info.external_attr >> 16
            if key in seen or stat.S_ISLNK(mode) or (info.external_attr & 0x400) or info.flag_bits & 1:
                raise ValueError('重复、加密或链接归档条目')
            if stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError('不支持的归档条目类型')
            seen.add(key)
            total += info.file_size
            if info.file_size > max_file or total > max_total or info.file_size > max(1, info.compress_size)*1000:
                raise ValueError('解压大小/压缩比超过安全上限')
        for info in z.infolist():
            target = safe_install_path(Path(staging)/member_name(info.filename))
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, target.open('xb') as dst:
                count = 0
                for block in iter(lambda: src.read(1024*1024), b''):
                    count += len(block)
                    if count > info.file_size:
                        raise ValueError('实际解压大小不匹配')
                    dst.write(block)
                if count != info.file_size:
                    raise ValueError('实际解压大小不匹配')
    return verify_tree(staging, manifest)


def import_pack(archive, install_dir, **limits):
    target = safe_install_path(Path(install_dir)/'models')
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.models-stage-', dir=target.parent))
    backup = stage/'previous'
    try:
        extract_verified(archive, stage, 'MODELS_SHA256SUMS.txt', **limits)
        incoming = stage/'models'
        if not incoming.is_dir() or not any(incoming.rglob('*')):
            raise ValueError('模型包没有模型文件')
        if target.exists():
            files(target)
            target.rename(backup)
        try:
            incoming.rename(target)
        except Exception:
            if backup.exists():
                backup.rename(target)
            raise
    finally:
        shutil.rmtree(stage)
    return target


def main():
    parser = argparse.ArgumentParser(description='安全导入离线模型包')
    parser.add_argument('--archive', type=Path, default=Path(__file__).resolve().parents[1]/'HongwaiStudio-Models-win-x64.zip')
    parser.add_argument('--install-dir', type=Path, default=Path(os.environ.get('LOCALAPPDATA', ''))/'Programs/HongwaiStudio')
    args = parser.parse_args()
    try:
        print('模型导入完成:', import_pack(args.archive, args.install_dir))
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        parser.exit(1, '模型导入失败: '+str(exc)+'\n')

if __name__ == '__main__':
    main()
