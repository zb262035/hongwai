"""Read-only P0 build readiness. Exit 2 means prerequisites incomplete, not test pass."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess

parser=argparse.ArgumentParser()
parser.add_argument('--source',type=Path,default=Path('C:/hongwai-next-rustdesk'))
parser.add_argument('--tools',type=Path,default=Path('C:/hongwai-next-tools'))
parser.add_argument('--output',type=Path)
args=parser.parse_args()
lock=json.loads((Path(__file__).resolve().parents[1]/'docs/p0/rustdesk-lock.json').read_text(encoding='utf-8'))
checks=[]
def record(name,ok,detail):checks.append({'name':name,'ok':bool(ok),'detail':detail})
def run_version(path,expected):
    if not path.exists():return False,'not installed'
    env=os.environ.copy();env.update(CARGO_HOME=str(args.tools/'cargo'),RUSTUP_HOME=str(args.tools/'rustup'))
    try:
        result=subprocess.run([str(path),'--version'],env=env,capture_output=True,text=True,timeout=20)
        output=(result.stdout+result.stderr).strip()
        return result.returncode==0 and expected in output,output
    except (OSError,subprocess.TimeoutExpired) as exc:return False,type(exc).__name__
try:
    head=subprocess.run(['git','-C',str(args.source),'rev-parse','HEAD'],capture_output=True,text=True,check=True).stdout.strip()
    record('source_commit',head==lock['commit'],head)
except subprocess.CalledProcessError:record('source_commit',False,'repository unavailable')
for name,expected in lock['files'].items():
    path=args.source/name
    actual=hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    record('source_file:'+name,actual==expected,actual)
for name,expected in lock['submodules'].items():
    result=subprocess.run(['git','-C',str(args.source/name),'rev-parse','HEAD'],capture_output=True,text=True)
    actual=result.stdout.strip();record('submodule:'+name,result.returncode==0 and actual==expected,actual)
for exe in ['rustc.exe','cargo.exe']:
    ok,detail=run_version(args.tools/'cargo/bin'/exe,'1.75.0');record(exe,ok,detail)
for name,path in [('MSVC',args.tools/'vs2022/VC/Tools/MSVC'),('LLVM',args.tools/'llvm/bin/libclang.dll'),('vcpkg',args.tools/'vcpkg/vcpkg.exe'),('Flutter SDK',args.tools/'flutter/bin/cache/flutter_tools.snapshot')]:
    record(name,path.exists(),str(path))
for name in ['src/bridge_generated.rs','src/bridge_generated.io.rs','flutter/lib/generated_bridge.dart','flutter/lib/generated_bridge.freezed.dart']:
    record('bridge:'+name,(args.source/name).is_file(),str(args.source/name))

# An SDK directory or generated files alone do not prove the pinned CI artifacts.
version_file=args.tools/'flutter/bin/cache/flutter.version.json'
try:
    version=json.loads(version_file.read_text(encoding='utf-8-sig'))
    record('Flutter version',version.get('frameworkRevision')==lock['toolchains']['flutter_commit'],version)
except (OSError,ValueError):record('Flutter version',False,'not bootstrapped')
receipt=args.tools/'downloads/ci-artifact-receipt.json'
try:
    artifact=json.loads(receipt.read_text(encoding='utf-8'))
    record('CI artifact provenance',artifact.get('source_commit')==lock['commit'],artifact.get('source_commit'))
    files=artifact.get('files',{})
    required=['src/bridge_generated.rs','src/bridge_generated.io.rs','flutter/lib/generated_bridge.dart','flutter/lib/generated_bridge.freezed.dart']
    for name in required:
        path=args.source/name
        actual=hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        record('CI artifact hash:'+name,bool(actual) and actual==files.get(name),actual)
    engine=args.tools/'downloads/windows-x64-release.zip'
    actual=hashlib.sha256(engine.read_bytes()).hexdigest() if engine.is_file() else None
    record('custom engine SHA256',bool(actual) and actual==artifact.get('engine_sha256'),actual)
except (OSError,ValueError):record('CI artifact provenance',False,'exact-commit bridge and custom-engine receipts missing')

report={'ready':all(c['ok'] for c in checks),'checks':checks,'note':'Readiness only. Does not prove compilation, single-decode fanout or hardware acceptance.'}
if args.output:
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(report,ensure_ascii=False,indent=2))
raise SystemExit(0 if report['ready'] else 2)
