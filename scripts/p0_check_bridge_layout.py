from pathlib import Path
import re,subprocess,json
root=Path(r'C:\hongwai-next-tools');src=Path(r'C:\hongwai-next-rustdesk');header=src/'flutter/macos/Runner/bridge_generated.h'
original=header.read_text(encoding='utf-8');probe=root/'downloads/bridge-layout-probe.h';probe.write_text(original.replace('#include <stdlib.h>','#include <stddef.h>'),encoding='utf-8')
names=re.findall(r'typedef struct (\w+)\s*\{',original)
def run(target,file,extra):
 args=[str(root/'llvm/bin/clang.exe'),'--target='+target,'-Xclang','-fdump-record-layouts-complete','-fsyntax-only','-x','c',*extra,str(file)]
 p=subprocess.run(args,capture_output=True,text=True)
 (root/'downloads'/('bridge-layout-'+target+'.log')).write_text(p.stdout+p.stderr,encoding='utf-8')
 if p.returncode:raise RuntimeError(p.stderr[:1000])
 layouts={}
 for block in p.stdout.split('*** Dumping AST Record Layout'):
  match=re.search(r'^\s*0 \| struct (\w+)\s*$',block,re.M)
  if match and match.group(1) in names:
   size=re.search(r'\[sizeof=(\d+), align=(\d+)\]',block)
   fields=[(int(x),y.strip()) for x,y in re.findall(r'^\s*(\d+) \|\s{3}([^\n]+)$',block,re.M)]
   layouts[match.group(1)]={'size':int(size.group(1)),'align':int(size.group(2)),'field_offsets':[x[0] for x in fields]}
 return layouts
msvc=run('x86_64-pc-windows-msvc',probe,[])
gnu=run('x86_64-w64-windows-gnu',header,['-I'+str(root/'mingw-headers-13-r91/mingw64/include')])
passed=bool(names) and set(names)==set(msvc)==set(gnu) and msvc==gnu
result={'passed':passed,'struct_names':names,'msvc':msvc,'gnu':gnu,'scope':'C wire-structure offsets/size/alignment only. MSVC probe replaces unused stdlib include with stddef for standalone declaration analysis; application header is unchanged. Does not prove native runtime or linking.'}
Path(r'C:\hongwai-next\docs\p0\bridge-layout-check.json').write_text(json.dumps(result,indent=2),encoding='utf-8');print(json.dumps(result,indent=2))
if not passed:raise SystemExit(1)
