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
for name in ['src/bridge_generated.rs','src/bridge_generated.io.rs','flutter/lib/generated_bridge.dart','flutter/lib/generated_bridge.freezed.dart','flutter/macos/Runner/bridge_generated.h','flutter/ios/Runner/bridge_generated.h']:
    record('bridge:'+name,(args.source/name).is_file(),str(args.source/name))

# An SDK directory or generated files alone do not prove the pinned CI artifacts.
version_file=args.tools/'flutter/bin/cache/flutter.version.json'
try:
    version=json.loads(version_file.read_text(encoding='utf-8-sig'))
    record('Flutter version',version.get('frameworkRevision')==lock['toolchains']['flutter_commit'],version)
except (OSError,ValueError):record('Flutter version',False,'not bootstrapped')
engine=args.tools/'downloads/windows-x64-release.zip'
try:
    receipt_data=json.loads((args.tools/'downloads/windows-x64-release.receipt.json').read_text(encoding='utf-8'))
    actual=hashlib.sha256(engine.read_bytes()).hexdigest()
    expected=lock.get('custom_engine',{}).get('sha256')
    record('downloaded custom engine',actual==expected==receipt_data.get('sha256'),actual)
except (OSError,ValueError):record('downloaded custom engine',False,'missing archive or receipt')
try:
    installed=json.loads((args.tools/'downloads/engine-install-receipt.json').read_text(encoding='utf-8'))
    destination=args.tools/'flutter/bin/cache/artifacts/engine/windows-x64-release'
    files=installed.get('installed_files',{})
    valid=bool(files) and installed.get('archive_sha256')==lock.get('custom_engine',{}).get('sha256')
    for name,expected_sha in files.items():
        path=destination/name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=expected_sha:
            valid=False
    record('installed custom engine files',valid,len(files))
except (OSError,ValueError):record('installed custom engine files',False,'receipt missing')
clang=args.tools/'llvm/bin/clang.exe'
ok,detail=run_version(clang,'15.0.6');record('LLVM version',ok,detail)
cl_files=list((args.tools/'vs2022/VC/Tools/MSVC').glob('*/bin/Hostx64/x64/cl.exe'))
record('MSVC compiler executable',bool(cl_files),[str(p) for p in cl_files])
try:
    plugin_data=json.loads((args.source/'flutter/.flutter-plugins-dependencies').read_text(encoding='utf-8'))
    plugins=plugin_data['plugins']['windows']
    link_root=args.source/'flutter/windows/flutter/ephemeral/.plugin_symlinks'
    valid_links=bool(plugins)
    for plugin in plugins:
        link=link_root/plugin['name'];expected=Path(plugin['path'])
        if not link.exists() or link.resolve()!=expected.resolve():valid_links=False
        if not (link.is_symlink() or getattr(link,'is_junction',lambda:False)()):valid_links=False
    record('Windows plugin directory links',valid_links,len(plugins))
except (OSError,ValueError,KeyError):record('Windows plugin directory links',False,'plugin links not prepared')
sdk=Path('C:/Program Files (x86)/Windows Kits/10/Lib')
record('Windows SDK libraries',any(sdk.glob('*/um/x64/kernel32.lib')),str(sdk))
authorization_path=Path(__file__).resolve().parents[1]/'docs/p0/local-bridge-authorization.json'
local_authorized=False
try:
    authorization=json.loads(authorization_path.read_text(encoding='utf-8'))
    local_authorized=authorization.get('source_commit')==lock['commit'] and authorization.get('user_decision')=='授权在隔离目录本地生成'
except (OSError,ValueError):pass
receipt=args.tools/('downloads/local-bridge-receipt.json' if local_authorized else 'downloads/ci-artifact-receipt.json')
try:
    artifact=json.loads(receipt.read_text(encoding='utf-8'))
    valid=artifact.get('source_commit')==lock['commit']
    if local_authorized:
        validation=artifact.get('validation',{})
        valid=valid and artifact.get('generator_version')=='1.80.1' and all(
            validation.get(key)==0 for key in ('dart_analyze_exit','rustfmt_check_exit','header_errors'))
    record('bridge artifact provenance',valid,artifact.get('source_commit'))
    files=artifact.get('files',{})
    required=['src/bridge_generated.rs','src/bridge_generated.io.rs','flutter/lib/generated_bridge.dart','flutter/lib/generated_bridge.freezed.dart','flutter/macos/Runner/bridge_generated.h','flutter/ios/Runner/bridge_generated.h']
    for name in required:
        path=args.source/name
        actual=hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        record('bridge artifact hash:'+name,bool(actual) and actual==files.get(name),actual)
except (OSError,ValueError):
    record('bridge artifact provenance',False,'authorized local generation has not passed validation' if local_authorized else 'exact-commit CI bridge receipt missing')

report={'ready':all(c['ok'] for c in checks),'checks':checks,'note':'Readiness only. Does not prove compilation, single-decode fanout or hardware acceptance.'}
if args.output:
    args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(report,ensure_ascii=False,indent=2))
raise SystemExit(0 if report['ready'] else 2)
