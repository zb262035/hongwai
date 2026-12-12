"""Deterministic, credential-free release inventory (Python 3.10+, stdlib only)."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
BASE = '95cca3f661f635b3cc85c04935fe8d96d8f432ef'


def safe_path(relative):
    path = (ROOT / relative).resolve()
    if not path.is_relative_to(ROOT):
        raise ValueError('Path must remain inside isolated workspace')
    return path


def git(repo, *args):
    return subprocess.check_output(
        ['git', '--no-optional-locks', '-C', str(safe_path(repo)), *args],
        encoding='utf-8', errors='strict', stderr=subprocess.PIPE).strip()


def digest(relative):
    return hashlib.sha256(safe_path(relative).read_bytes()).hexdigest()


def tracked_entries(repo_rel):
    repo = safe_path(repo_rel)
    if not repo.is_dir() or not (repo / '.git').exists():
        raise ValueError('Missing checked-out repository')
    listing = subprocess.check_output(
        ['git', '--no-optional-locks', '-C', str(repo), 'ls-files', '-s', '-z'])
    entries = []
    for entry in listing.decode('utf-8').split('\0'):
        if not entry:
            continue
        metadata, path = entry.split('\t', 1)
        mode, oid, stage = metadata.split()
        if stage != '0':
            raise ValueError('Unmerged source entry')
        entries.append((path, mode, oid))
    return sorted(entries)


def list_nested_git_repos() -> list[str]:
    repos = []
    def visit(repo):
        repos.append(repo)
        for path, mode, _ in tracked_entries(repo):
            if mode == '160000':
                visit((Path(repo) / path).as_posix())
    visit('.')
    # rustdesk-p0 is an independently maintained nested repository.
    if 'rustdesk-p0' not in repos:
        visit('rustdesk-p0')
    return repos


def source_tree_digest(repo_rel, *, exclude=()) -> tuple[int, str]:
    hasher = hashlib.sha256()
    count = 0
    for relative, mode, oid in tracked_entries(repo_rel):
        if relative in exclude:
            continue
        nested = (Path(repo_rel) / relative).as_posix()
        if mode == '160000':
            hasher.update(b'submodule\0' + relative.encode('utf-8') + b'\0' + oid.encode('utf-8') + b'\0')
            child_count, child_hash = source_tree_digest(nested)
            hasher.update(child_hash.encode('ascii') + b'\0')
            count += child_count
        else:
            path = safe_path(nested)
            if not path.is_file():
                raise ValueError('Missing tracked source file')
            hasher.update(b'file\0' + relative.encode('utf-8') + b'\0' + path.read_bytes() + b'\0')
            count += 1
    return count, hasher.hexdigest()


def locked_packages():
    # Cargo lock v3 package headers use quoted scalar names/versions. Do not
    # export source URLs: git remotes/URLs may contain embedded credentials.
    packages = []
    for block in safe_path('director-runtime/Cargo.lock').read_text(encoding='utf-8').split('[[package]]')[1:]:
        def scalar(key):
            match = re.search(r'^' + key + r' = ("[^"\n]*")$', block, re.M)
            if not match:
                raise ValueError('Missing lockfile scalar: ' + key)
            return json.loads(match.group(1))
        packages.append({'name': scalar('name'), 'version': scalar('version'),
                         'kind': 'external' if re.search(r'^source = ', block, re.M) else 'workspace'})
    if not packages:
        raise ValueError('Empty lockfile inventory')
    return sorted(packages, key=lambda p: (p['name'], p['version']))


def generate_manifest():
    core = safe_path('director/Cargo.toml').read_text(encoding='utf-8')
    # Fail closed if dependencies are added, including target/build/dev sections.
    for section, body in re.findall(r'^\[([^\n]+)\]\s*\n(.*?)(?=^\[|\Z)', core, re.M | re.S):
        if 'dependencies' in section and any(line.strip() and not line.lstrip().startswith('#') for line in body.splitlines()):
            raise ValueError('director is no longer pure std')
    rust = 'rustdesk-p0'
    workspace_count, workspace_hash = source_tree_digest('.', exclude=('docs/p4/compliance-manifest.json',))
    rust_count, rust_hash = source_tree_digest(rust)
    hbb_count, hbb_hash = source_tree_digest(rust + '/libs/hbb_common')
    changed = git(rust, 'diff', '--name-only', BASE, '--').splitlines()
    obligations = ('AGPL-3.0: dynamic loading of librustdesk.dll does NOT avoid AGPL-3.0 obligations; '
                   'full rustdesk-p0 + libs/hbb_common + director + director-runtime source, patches, '
                   'and build instructions must accompany distribution. Preserve copyright and license '
                   'notices, provide corresponding source and required source offers, including network '
                   'interaction source access where applicable.')
    return {
        'schema_version': 1,
        'workspace': {'path': ROOT.as_posix(), 'branch': git('.', 'rev-parse', '--abbrev-ref', 'HEAD'),
                      'plan_commit': git('.', 'log', '-1', '--format=%H', '--', 'docs/MASTER_PLAN_V2.md'),
                      'protocol_commit': git('.', 'log', '-1', '--format=%H', '--', 'docs/contracts/PROTOCOL_V1.md'),
                      'source_file_count': workspace_count, 'source_tree_sha256': workspace_hash,
                      'metadata_scope': 'Full tracked working-tree contents excluding docs/p4/compliance-manifest.json; non-self-referential and verifiable after commit',
                      'sha256': {p: digest(p) for p in ('docs/MASTER_PLAN_V2.md', 'docs/contracts/PROTOCOL_V1.md',
                                                        'docs/contracts/HOTKEY_V1.md', 'docs/contracts/control_authority_vectors.json')}},
        'rustdesk_p0': {'source_file_count': rust_count, 'source_tree_sha256': rust_hash,
                       'dirty': bool(git(rust, 'status', '--porcelain')), 'branch': git(rust, 'rev-parse', '--abbrev-ref', 'HEAD'),
                       'head_commit': git(rust, 'rev-parse', 'HEAD'), 'license': 'AGPL-3.0',
                       'license_sha256': {p: digest(rust + '/' + p) for p in ('LICENCE', 'LICENSE') if safe_path(rust + '/' + p).is_file()},
                       'hbb_common_source_file_count': hbb_count, 'hbb_common_source_tree_sha256': hbb_hash,
                       'hbb_common_dirty': bool(git(rust + '/libs/hbb_common', 'status', '--porcelain')),
                       'hbb_common_commit': git(rust + '/libs/hbb_common', 'rev-parse', 'HEAD'),
                       'diff_base_commit': BASE, 'modified_file_count': len(changed), 'modified_files': changed,
                       'diff_scope': 'tracked working tree versus base; untracked files excluded; not a source archive',
                       'distribution_obligations': obligations},
        'director': {'pure_std': True, 'external_crate_count': 0, 'cargo_toml_sha256': digest('director/Cargo.toml')},
        'director_runtime': {'cargo_toml_sha256': digest('director-runtime/Cargo.toml'),
                             'cargo_lock_sha256': digest('director-runtime/Cargo.lock'), 'locked_crates': locked_packages()},
        'sender_distribution_policy': {
            'scope': 'Windows/macOS share screens over unidirectional video channels. A separately paired Windows companion sends only configured TV2 source, TV3 step and pause/resume commands to the Director over pinned TLS.',
            'excluded': ['remote keyboard/mouse injection', 'clipboard', 'file transfer', 'terminal', 'RDP', 'camera injection'],
            'notices_and_source_offer': obligations,
            'release_gate': 'Full upstream clients are diagnostic references only; final sender capability restriction and source/notice bundle must be reviewed before distribution.'},
        'verification_boundary': {
            'software_verified': ['Software unit/regression verification scope', 'Protocol and control authority vector automated verification',
                                  'Local-window Win32/D3D lifecycle verification scope', 'Dual-process automated fault-injection verification scope'],
            'evidence_scope': 'These describe software verification layers, not fresh test receipts from this generator or physical field acceptance. Consult construction log and test reports.',
            'pending_hardware_acceptance': ['3 physical TVs plus Operator output binding/hotplug', 'Wireless Windows/macOS senders: 1/2/4 x 1080p30',
                                            'Two Windows hotkey devices, actual sleep/wake and private LAN reconnection',
                                            'Real microphone 500-clip corpus (corpus_kind=real)', 'Real serial IR emitter',
                                            'Real PowerPoint COM slideshow and independent HTML window', '8-hour/rehearsal soak'],
            'field_status': 'pending', 'runbook': 'docs/p4/HARDWARE_ACCEPTANCE_RUNBOOK.md'}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', default='docs/p4/compliance-manifest.json')
    parser.add_argument('--verify', action='store_true')
    parser.add_argument('--require-clean', action='store_true')
    args = parser.parse_args(argv)
    try:
        output = safe_path(args.output)
        if args.require_clean:
            for repo in list_nested_git_repos():
                if git(repo, 'status', '--porcelain'):
                    raise ValueError('Uncommitted source changes')
        manifest = generate_manifest()
        if args.verify:
            if json.loads(output.read_text(encoding='utf-8')) != manifest:
                raise ValueError('Manifest differs from current metadata/hashes; regenerate and review')
            print('Compliance manifest verified')
        else:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            print('Compliance manifest generated')
        return 0
    except (OSError, ValueError, subprocess.SubprocessError):
        # Never echo raw git stderr, credentials, or user-supplied paths.
        print('Compliance manifest validation failed (missing, unsafe, or changed input)')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
