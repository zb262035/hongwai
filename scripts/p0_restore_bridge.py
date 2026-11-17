"""Restore only the six recorded generated bridge files, never legacy files."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import zipfile

root=Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser()
parser.add_argument('--destination',type=Path,default=Path('C:/hongwai-next-rustdesk'))
args=parser.parse_args()
destination=args.destination.resolve()
source=Path('C:/hongwai-next-rustdesk').resolve()
verification_root=Path('C:/hongwai-next-tools/downloads').resolve()
if destination!=source and not destination.is_relative_to(verification_root):
    raise SystemExit('Destination must be the isolated checkout or a tools/downloads verification folder')
index=json.loads((root/'docs/p0/bridge-artifact.json').read_text(encoding='utf-8'))
archive=root/index['archive']
if hashlib.sha256(archive.read_bytes()).hexdigest()!=index['sha256']:
    raise SystemExit('Artifact archive checksum mismatch')
if destination==source:
    head=subprocess.check_output(['git','-C',str(source),'rev-parse','HEAD'],text=True).strip()
    if head!=index['source_commit']:raise SystemExit('Checkout commit differs from artifact commit')
allowed={'src/bridge_generated.rs','src/bridge_generated.io.rs','flutter/lib/generated_bridge.dart','flutter/lib/generated_bridge.freezed.dart','flutter/macos/Runner/bridge_generated.h','flutter/ios/Runner/bridge_generated.h'}
with zipfile.ZipFile(archive) as z:
    receipt=json.loads(z.read('GENERATION.json'))
    if set(receipt['files'])!=allowed or receipt['source_commit']!=index['source_commit']:
        raise SystemExit('Artifact file contract mismatch')
    for name,expected in receipt['files'].items():
        data=z.read(name)
        if hashlib.sha256(data).hexdigest()!=expected:raise SystemExit('Artifact file checksum mismatch')
        target=(destination/name).resolve()
        if not target.is_relative_to(destination):raise SystemExit('Unexpected destination path')
        target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(data)
        if hashlib.sha256(target.read_bytes()).hexdigest()!=expected:raise SystemExit('Restored file mismatch')
if destination==source:
    (Path('C:/hongwai-next-tools/downloads')/'local-bridge-receipt.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8')
print('Restored and verified six bridge files:',destination)
