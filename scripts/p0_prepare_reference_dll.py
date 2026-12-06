"""Extract one pinned upstream DLL for read-only bridge probing; never install MSI."""
from pathlib import Path
import hashlib
import json
import shutil
import subprocess
import urllib.request

tools=Path('C:/hongwai-next-tools')
msi=tools/'downloads/rustdesk-1.5.3-x86_64.msi'
url='https://github.com/rustdesk/rustdesk/releases/download/1.5.3/rustdesk-1.5.3-x86_64.msi'
msi_hash='27f6bfb48a93d524860dd7f4a79e349be14b6dc71295746cf132a060ba4869c8'
dll_hash='05b647cf443bbb2851059d0d0d19fb450fd8096ab453df84c464bf5a9c99e563'
def sha(path):
    with path.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()
if not msi.exists() or sha(msi)!=msi_hash:
    urllib.request.urlretrieve(url,msi)
if sha(msi)!=msi_hash:raise SystemExit('Upstream MSI digest mismatch')
# File-table ID is fixed by the verified MSI digest and maps to librustdesk.dll.
file_id='filjWrhjy7FT9YbbOZFpnXRqG2pYpQ'
staging=tools/'downloads/reference-dll-extraction'
subprocess.run([str(tools/'vcpkg/downloads/tools/7zip-26.02-windows/7z.exe'),'x',str(msi),file_id,'-o'+str(staging),'-y','-bso0','-bsp0'],check=True)
extracted=staging/file_id
if sha(extracted)!=dll_hash:raise SystemExit('Reference DLL digest mismatch')
destination=tools/'rustdesk-native-version-probe/librustdesk.dll'
destination.parent.mkdir(parents=True,exist_ok=True)
shutil.copy2(extracted,destination)
print('Verified reference DLL:',destination)
print('MSI was not installed; only the pinned library file was extracted.')
