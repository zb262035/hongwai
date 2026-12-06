"""Generate and validate the authorized local bridge in the isolated checkout."""
from pathlib import Path
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile

project=Path(__file__).resolve().parents[1]
source=Path('C:/hongwai-next-rustdesk')
tools=Path('C:/hongwai-next-tools')
lock=json.loads((project/'docs/p0/rustdesk-lock.json').read_text(encoding='utf-8'))
auth=json.loads((project/'docs/p0/local-bridge-authorization.json').read_text(encoding='utf-8'))
head=subprocess.check_output(['git','-C',str(source),'rev-parse','HEAD'],text=True).strip()
if head!=lock['commit'] or auth.get('source_commit')!=head:
    raise SystemExit('Source/authorization commit mismatch')
archive=tools/'downloads/flutter_rust_bridge_codegen-x86_64-pc-windows-msvc-v1.80.1.zip'
if hashlib.sha256(archive.read_bytes()).hexdigest()!=auth['codegen_archive_sha256']:
    raise SystemExit('Generator archive checksum mismatch')
headers=tools/'mingw-headers-13-r91/mingw64/include'
env=os.environ.copy()
env.update(RUST_LOG='info',CARGO_HOME=str(tools/'cargo'),RUSTUP_HOME=str(tools/'rustup'),PUB_CACHE=str(tools/'pub-cache'),CARGO_NET_OFFLINE='true',FLUTTER_SUPPRESS_ANALYTICS='true',LIBCLANG_PATH=str(tools/'llvm/bin'))
env['PATH']=';'.join(str(tools/x) for x in ['cargo/bin','flutter/bin','llvm/bin'])+';'+env['PATH']
def run(label,argv,cwd=source):
    result=subprocess.run([str(x) for x in argv],cwd=cwd,env=env,capture_output=True,text=True,errors='replace')
    output=result.stdout+result.stderr
    (tools/'downloads'/('bridge-'+label+'.log')).write_text(output,encoding='utf-8')
    if result.returncode:
        raise SystemExit(f'{label} failed ({result.returncode}); see downloads/bridge-{label}.log')
    return output
opts=f'--target=x86_64-w64-windows-gnu -resource-dir={tools.as_posix()}/llvm/lib/clang/15.0.6 -I{headers.as_posix()}'
command=[tools/'frb-1.80.1/flutter_rust_bridge_codegen.exe','--rust-input','./src/flutter_ffi.rs','--dart-output','./flutter/lib/generated_bridge.dart','--c-output','./flutter/macos/Runner/bridge_generated.h','--skip-add-mod-to-lib','--llvm-path',tools/'llvm','--llvm-compiler-opts='+opts]
output=run('codegen',command)
if re.search(r'\[SEVERE\]|fatal error:|\[ERROR\]',output):
    raise SystemExit('Codegen emitted header errors despite success exit; artifacts not accepted')
run('rustfmt',[tools/'cargo/bin/rustfmt.exe','--check','src/bridge_generated.rs','src/bridge_generated.io.rs'])
run('dart-analyze',[tools/'flutter/bin/cache/dart-sdk/bin/dart.exe','analyze','flutter/lib/generated_bridge.dart','flutter/lib/generated_bridge.freezed.dart'])
run('header-check',[tools/'llvm/bin/clang.exe','--target=x86_64-w64-windows-gnu','-fsyntax-only','-x','c','-I'+str(headers),'flutter/macos/Runner/bridge_generated.h'])
shutil.copy2(source/'flutter/macos/Runner/bridge_generated.h',source/'flutter/ios/Runner/bridge_generated.h')
names=['src/bridge_generated.rs','src/bridge_generated.io.rs','flutter/lib/generated_bridge.dart','flutter/lib/generated_bridge.freezed.dart','flutter/macos/Runner/bridge_generated.h','flutter/ios/Runner/bridge_generated.h']
files={name:hashlib.sha256((source/name).read_bytes()).hexdigest() for name in names}
receipt={'origin':'authorized-local-codegen','source_commit':head,'generator_version':'1.80.1','generator_archive_sha256':auth['codegen_archive_sha256'],'command':[str(x) for x in command],'environment':{'rust':'1.75.0','Flutter':'3.24.5','Dart':'3.5.4','LLVM':'15.0.6'},'ffi_parser_target':'x86_64-w64-windows-gnu','rust_native_build_target':'x86_64-pc-windows-msvc','files':files,'validation':{'dart_analyze_exit':0,'rustfmt_check_exit':0,'header_errors':0},'scope':'Generated bridge static validation only; native linking/runtime not yet validated.'}
metadata=json.dumps(receipt,ensure_ascii=False,indent=2)
(tools/'downloads/local-bridge-receipt.json').write_text(metadata,encoding='utf-8')
(project/'docs/p0/local-bridge-receipt.json').write_text(metadata,encoding='utf-8')
destination=project/'artifacts/p0/rustdesk-1.5.3-bridge-local.zip'
destination.parent.mkdir(parents=True,exist_ok=True)
with zipfile.ZipFile(destination,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=9) as z:
    payloads={name:(source/name).read_bytes() for name in names}
    payloads['UPSTREAM-LICENCE']=(source/'LICENCE').read_bytes()
    payloads['GENERATION.json']=metadata.encode('utf-8')
    for name,data in sorted(payloads.items()):
        info=zipfile.ZipInfo(name,(2026,11,17,0,0,0));info.compress_type=zipfile.ZIP_DEFLATED;info.external_attr=0o644<<16
        z.writestr(info,data)
print('Bridge validated:',len(files),'files')
print('Archive SHA256:',hashlib.sha256(destination.read_bytes()).hexdigest())
