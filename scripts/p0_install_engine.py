"""Install the pinned upstream custom engine into the isolated Flutter SDK only."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import zipfile

root=Path('C:/hongwai-next-tools')
lock=json.loads((Path(__file__).resolve().parents[1]/'docs/p0/rustdesk-lock.json').read_text(encoding='utf-8'))
archive=root/'downloads/windows-x64-release.zip'
actual=hashlib.sha256(archive.read_bytes()).hexdigest()
if actual!=lock['custom_engine']['sha256']:
    raise SystemExit('Engine archive hash differs from the pinned download')
destination=root/'flutter/bin/cache/artifacts/engine/windows-x64-release'
if not (destination/'flutter_windows.dll').is_file():
    raise SystemExit('Stock Flutter Windows release engine has not finished precaching')
backup=root/'downloads/stock-windows-x64-release-a18df97'
if not backup.exists():
    shutil.copytree(destination,backup)
files={}
with zipfile.ZipFile(archive) as z:
    for entry in z.infolist():
        relative=PurePosixPath(entry.filename)
        if relative.is_absolute() or '..' in relative.parts or '\\' in entry.filename:
            raise SystemExit('Unsafe archive path')
        target=destination.joinpath(*relative.parts)
        if entry.is_dir():
            target.mkdir(parents=True,exist_ok=True)
        else:
            target.parent.mkdir(parents=True,exist_ok=True)
            payload=z.read(entry);target.write_bytes(payload)
            files[relative.as_posix()]=hashlib.sha256(payload).hexdigest()
for name,sha in files.items():
    if hashlib.sha256((destination/name).read_bytes()).hexdigest()!=sha:
        raise SystemExit('Installed engine file hash mismatch')
receipt={'archive_sha256':actual,'destination':str(destination),'backup':str(backup),'installed_files':files,'status':'bytes installed and verified; runtime compatibility untested'}
(root/'downloads/engine-install-receipt.json').write_text(json.dumps(receipt,indent=2),encoding='utf-8')
print('Installed and verified custom engine files:',len(files))
