"""Cache fixed official sender packages; verify bytes and SHA256 before publishing."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import hashlib
import json
import urllib.request

project = Path(__file__).resolve().parents[1]
manifest = json.loads((project / 'docs/p0/sender-assets.json').read_text(encoding='utf-8'))
destination = Path('C:/hongwai-next-tools/artifacts/p0-senders')
destination.mkdir(parents=True, exist_ok=True)


def fetch(asset):
    name = asset['name']
    if Path(name).name != name or '/' in name or '\\' in name:
        raise ValueError('Invalid asset name')
    expected = asset['digest'].removeprefix('sha256:')
    target = destination / name
    if target.exists():
        if target.stat().st_size != asset['bytes'] or hashlib.sha256(target.read_bytes()).hexdigest() != expected:
            raise ValueError('Existing package differs from manifest: ' + str(target))
        return {'name': name, 'sha256': expected, 'verified': True, 'cached': True}
    temporary = destination / (name + '.download')
    digest = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(asset['url'], timeout=30) as response, temporary.open('wb') as output:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > asset['bytes']:
                raise ValueError('Asset exceeds expected length: ' + name)
            digest.update(chunk)
            output.write(chunk)
    if size != asset['bytes'] or digest.hexdigest() != expected:
        raise ValueError('Asset digest or length mismatch: ' + name)
    temporary.replace(target)
    return {'name': name, 'sha256': expected, 'verified': True, 'cached': False}


if __name__ == '__main__':
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(fetch, manifest['assets']))
    receipt = {'release': manifest['release'], 'directory': str(destination), 'packages': results, 'executed': False}
    (destination / 'download-receipt.json').write_text(json.dumps(receipt, indent=2), encoding='utf-8')
    print(json.dumps(receipt, indent=2))
