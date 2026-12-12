"""Run the Windows hotkey software acceptance checks manually in an isolated checkout."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
CHECKS = ROOT / 'data/hotkey-checks'
TOOLS = Path('C:/hongwai-next-tools')
# Windows CreateProcess resolves the executable before applying the child's PATH.
CARGO = TOOLS / 'cargo/bin/cargo.exe'
REPORT = ROOT / 'dist/hotkey-verification.json'


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()


def run(options):
    if os.name != 'nt' or not ROOT.is_relative_to(Path('C:/hongwai-next')) or not (ROOT/'tests/unit').is_dir():
        raise SystemExit('Run from a Windows development checkout under C:/hongwai-next.')
    if Path(sys.executable).resolve() != (TOOLS/'python-env/python.exe').resolve():
        raise SystemExit('Use the isolated C:/hongwai-next-tools/python-env/python.exe interpreter.')
    CHECKS.mkdir(parents=True, exist_ok=True)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    local = CHECKS/'offline-nuget'
    local.mkdir(exist_ok=True)
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith('HONGWAI_')}
    env.pop('CARGO_TARGET_DIR', None)
    env.update(TEMP=str(CHECKS), TMP=str(CHECKS), PYTHONUTF8='1', HONGWAI_PRELOAD_MODELS='0',
               HONGWAI_AUTO_LISTEN='0', CUDA_VISIBLE_DEVICES='-1', DOTNET_CLI_HOME=str(CHECKS),
               DOTNET_CLI_TELEMETRY_OPTOUT='1', DOTNET_NOLOGO='1',
               NUGET_PACKAGES=str(Path.home()/'.nuget/packages'), CARGO_HOME=str(TOOLS/'cargo'),
               RUSTUP_HOME=str(TOOLS/'rustup'), PATH=str(TOOLS/'cargo/bin')+os.pathsep+env['PATH'])
    report = {'passed':False, 'scope':'Windows offline development checks only', 'hardware_accepted':False,
              'commit':subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip(),
              'started_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(), 'checks':[]}
    def check(name, *args):
        print('Running', name, flush=True)
        started = time.monotonic()
        log = CHECKS/(name+'.log')
        with log.open('wb') as stream:
            try:
                rc = subprocess.run(args, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT).returncode
            except OSError as exc:
                stream.write(f'Cannot start {args[0]}: {exc}\n'.encode('utf-8'))
                rc = 1
        row = {'name':name, 'passed':rc==0, 'elapsed_s':round(time.monotonic()-started,2)}
        report['checks'].append(row)
        summary = log.read_text(encoding='utf-8',errors='replace')
        if name in ('unit', 'packaged-ingress'):
            count = re.search(r'^Ran (\d+) tests?', summary, re.M)
            row['tests'] = int(count[1]) if count else 0
            row['skipped'] = len(re.findall(r'\.\.\. skipped ', summary))
            if not row['tests'] or row['skipped']: row['passed'] = False
        if name in ('director','director-runtime'):
            row['tests'] = sum(int(n) for n in re.findall(r'test result: ok\. (\d+) passed',summary))
            if not row['tests']: row['passed'] = False
        if not row['passed']:
            raise SystemExit(f'{name} failed or was incomplete. See {log}')
    try:
        python = sys.executable
        check('source-manifest',python,'scripts/generate_compliance_manifest.py','--verify')
        cargo = ('--offline','--locked','--manifest-path')
        for mode in ('debug','release'):
            check('build-'+mode,CARGO,'build',*cargo,'director-runtime/Cargo.toml','--bin','hongwai-director',
                  *(['--release'] if mode=='release' else []))
        for project in ('win-hotkey','tests/hotkey-client'):
            check('build-'+Path(project).name,'dotnet','build',project,'-c','Release','--source',str(local),
                  '-p:NuGetAudit=false','-p:UseSharedCompilation=false')
        for project in ('director','director-runtime'):
            check(project,CARGO,'test',*cargo,project+'/Cargo.toml','--','--test-threads=1')
        check('unit',python,'-m','unittest','discover','-s','tests/unit','-v')
        check('ppt',python,'tests/diagnostic/test_ppt_logic.py')
        check('startup',python,'-m','scripts.h0_startup_smoke')
        check('source-after-tests',python,'scripts/generate_compliance_manifest.py','--verify')
        if options.packages:
            for package in ('win','cast'):
                check('sender-'+package,python,'scripts/package_'+package+'_sender.py','--verify-only')
            check('studio',python,'scripts/build_release_packages.py','--verify-only')
            artifacts = ('dist/hongwai-sender-win-x64.zip','dist/hongwai-cast-sender-win-x64.zip',
                         'dist/release/HongwaiStudio-App-win-x64.zip')
            report['sha256'] = {name:digest(ROOT/name) for name in artifacts}
            studio = ROOT/'dist/release/HongwaiStudio-App-win-x64'
            for name in (*artifacts[:2], 'director-runtime/target/release/hongwai-director.exe',
                         'templates/hotkeys.html','static/js/modules/app-hotkeys.js','static/css/hotkeys.css',
                         'static/ppt-bridge.js','app/managers/listen_manager.py','app/managers/presentation_manager.py'):
                if digest(ROOT/name) != digest(studio/name):
                    raise SystemExit('Studio package differs from checkout: '+name)
            env['HONGWAI_TEST_PACKAGED_DIRECTOR'] = '1'
            check('packaged-ingress', python, '-m', 'unittest', 'tests.unit.test_hotkey_ingress', '-v')
        report['passed'] = True
    finally:
        report['finished_utc'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        REPORT.write_text(json.dumps(report,indent=2,ensure_ascii=False)+'\n',encoding='utf-8')
    print('Passed. Software verification report:',REPORT)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--packages', action='store_true', help='Also check locally built Studio and sender archives')
    run(parser.parse_args())
