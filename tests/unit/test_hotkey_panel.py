"""Exercise the shared desk component in a short-lived offline Chromium profile."""
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'static/js/modules/app-hotkeys.js'
PANEL = ROOT / 'templates/hotkeys.html'
EDGE = Path(os.environ.get('PROGRAMFILES(X86)', 'C:/Program Files (x86)')) / 'Microsoft/Edge/Application/msedge.exe'
CHROME = Path(os.environ.get('PROGRAMFILES', 'C:/Program Files')) / 'Google/Chrome/Application/chrome.exe'


def fixture():
    # No real tokens, live ports, user browser profile, clipboard writes, or input injection.
    page = (ROOT / 'templates/index.html').read_text(encoding='utf-8')
    start = page.index('<section class="hk-bar"')
    bar = page[start:page.index('</section>', start)+len('</section>')]
    css = '\n'.join((ROOT / f'static/css/{name}.css').read_text(encoding='utf-8')
                    for name in ('style', 'hotkeys'))
    checks = (ROOT / 'tests/diagnostic/hotkey_panel.js').read_text(encoding='utf-8')
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
        <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">
        <style>{css}</style></head><body><main class="container" style="display:block">
        {bar}{PANEL.read_text(encoding='utf-8')}</main>
        <script>{SCRIPT.read_text(encoding='utf-8')}</script><script>{checks}</script></body></html>"""


def run_browser(page, directory, preview=False):
    executable = next((p for p in (CHROME, EDGE) if p.is_file()), None) or shutil.which('chromium') or shutil.which('google-chrome')
    if not executable:
        raise unittest.SkipTest('Offline Chromium is unavailable')
    path = directory / 'hotkeys.html'
    path.write_text(page, encoding='utf-8')
    mode = ['--screenshot='+str(directory/'preview.png'), '--window-size=1200,1040'] if preview else ['--dump-dom']
    return subprocess.run([str(executable), '--headless=new', '--no-first-run', '--disable-extensions',
                           '--disable-background-networking', '--disable-sync', '--disable-gpu',
                           '--no-default-browser-check', '--disable-component-update', '--disable-default-apps',
                           '--user-data-dir='+str(directory/'profile'), '--virtual-time-budget=2500',
                           *mode, path.as_uri() + ('#preview' if preview else '')],
                          cwd=directory, capture_output=True, timeout=35,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


class HotkeyPanel(unittest.TestCase):
    def test_same_template_no_persistent_pairing_or_markup(self):
        script = SCRIPT.read_text(encoding='utf-8')
        for forbidden in ['innerHTML', 'localStorage', 'sessionStorage', 'console.', 'eval(', 'sendBeacon']:
            self.assertNotIn(forbidden, script)
        for template in ['index', 'director']:
            html = (ROOT / f'templates/{template}.html').read_text(encoding='utf-8')
            self.assertIn('<!-- studio-hotkeys -->', html)
            full = html.replace('<!-- studio-hotkeys -->', PANEL.read_text(encoding='utf-8'))
            ids = re.findall(r'id="(hk-[^"]+)"', full)
            self.assertEqual(len(ids), len(set(ids)))
            self.assertFalse({'hk-'+s for s in re.findall(r"\$\('([^']+)'\)", script)} - set(ids))

    def test_real_dom_pair_edit_conflict_receipt_and_revoke(self):
        with tempfile.TemporaryDirectory(prefix='ui-', dir=ROOT/'data', ignore_cleanup_errors=True) as tmp:
            result = run_browser(fixture(), Path(tmp))
            body = result.stdout.decode('utf-8', errors='replace')
            self.assertEqual(result.returncode, 0)
            self.assertIn('<body>HOTKEY_UI_PASS</body>', body[-250:])
