"""Offline Director shell, API contract and real loopback session regressions."""
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from html.parser import HTMLParser

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / 'static/js/director-console.js'
CSP = "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; form-action 'self'; frame-ancestors 'none'"


class ShellParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.inline = []
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script':
            self.scripts.append(attrs.get('src'))
            self.in_script = True
        if any(k.startswith('on') for k in attrs):
            self.inline.append(attrs)

    def handle_endtag(self, tag):
        if tag == 'script':
            self.in_script = False

    def handle_data(self, data):
        if self.in_script and data.strip():
            self.inline.append(data)


class DirectorConsoleUI(unittest.TestCase):
    def test_shell_and_security_structure(self):
        html = (ROOT / 'templates/director.html').read_text(encoding='utf-8-sig')
        js = JS.read_text(encoding='utf-8-sig')
        parser = ShellParser()
        parser.feed(html)
        self.assertEqual(parser.scripts, ['/static/js/director-console.js?v=20261205c'])
        self.assertEqual(parser.inline, [])
        for forbidden in ['localStorage', 'sessionStorage', 'innerHTML', 'console.log', 'console.debug']:
            self.assertNotIn(forbidden, js)
        self.assertNotRegex(html + js, r'[?&](?:token|control_token)=')
        self.assertNotRegex(html, r'(?:src|href)=["\']https?://')
        self.assertIn("input.value = ''", js)
        self.assertIn("JSON.stringify({token})", js)
        self.assertIn("URL.revokeObjectURL", js)
        self.assertIn('document.hidden', js)
        self.assertIn('state.busy', js)
        self.assertIn("cache: 'no-store'", js)
        self.assertIn('id="preview-fps"', html)
        self.assertIn("['1', '5', '10'].includes(value) ? Number(value) : 5", js)
        self.assertIn("clearInterval(previewTimer)", js)
        self.assertIn("previewTimer = setInterval(", js)
        self.assertIn("Math.round(1000 / previewFps)", js)
        self.assertIn("$('preview-fps').addEventListener('change', startPreviewTimer)", js)
        self.assertIn('DPAPI 凭据库已就绪', js)
        self.assertNotIn('DPAPI Vault ??', js)

    def test_dom_ids_and_js_boot_without_error(self):
        html = (ROOT / 'templates/director.html').read_text(encoding='utf-8-sig')
        js = JS.read_text(encoding='utf-8-sig')
        ids = set(re.findall(r'id="([^"]+)"', html))
        # el() creates tags in this script; $() is the ID lookup helper.
        refs = set(re.findall(r"(?:\$|action|form|getElementById)\('([^']+)'", js))
        refs.update(('arm', 'disarm', 'prev', 'next', 'tv1-status', 'tv2-status'))
        self.assertFalse(refs - ids, refs - ids)
        node = shutil.which('node')
        self.assertIsNotNone(node, 'Node required for DOM initialization smoke')
        stub = r"""
const fs = require('fs'), vm = require('vm');
const ids = new Set(JSON.parse(process.argv[1]));
function element() { return {value:'', hidden:false, addEventListener(){}, append(){}, replaceChildren(){}, setAttribute(){}, removeAttribute(){}, contains(){return false;}}; }
const elements = new Map([...ids].map(id => [id, element()]));
global.document = {getElementById:id => elements.get(id) || null, createElement:element, addEventListener(){}, hidden:true};
global.window = {addEventListener(){}};
global.setInterval = () => 0;
global.clearInterval = () => {};
global.fetch = async () => ({status:401, ok:false});
vm.runInThisContext(fs.readFileSync(process.argv[2], 'utf8'));
"""
        result = subprocess.run([node, '--unhandled-rejections=strict', '-e', stub, json.dumps(sorted(ids)), str(JS)], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_javascript_syntax(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is unavailable; structural checks still run')
        subprocess.run([node, '--check', str(JS)], check=True, capture_output=True, timeout=30)

    def test_api_method_contract(self):
        js = JS.read_text(encoding='utf-8-sig')
        domain = (ROOT / 'director-runtime/src/domain_api.rs').read_text(encoding='utf-8')
        entries = re.findall(r"\['(GET|POST|PUT|DELETE)', '(/api/[^']+)'\]", js)
        self.assertEqual(len(entries), 33)
        self.assertEqual(set(re.findall(r"['\"](/api/[^'\"]+)['\"]", js)), {path for _, path in entries})
        # Parse the actual Rust role match arms, including grouped alternatives.
        allowed = domain.split('impl RequestHandler for DirectorApp', 1)[1]
        pairs = set()
        for methods, paths in re.findall(r'\("([A-Z]+)",\s*((?:"[^"\n]+"\s*\|?\s*)+)\)', allowed):
            for path in re.findall(r'"(/api/[^"\n]+)"', paths):
                pairs.add((methods, path))
        for method, path in entries:
            with self.subTest(method=method, path=path):
                if '{id}' not in path:
                    self.assertIn((method, path), pairs)
                elif path.startswith('/api/sources/'):
                    self.assertIn('strip_prefix("/api/sources/")', domain)
                    self.assertIn('method=="DELETE"', allowed)
                    self.assertIn('method=="POST"', allowed)
                    if method == 'POST':
                        self.assertIn(path.rsplit('/', 1)[1], ('connect', 'disconnect'))
                        self.assertIn('"connect"|"disconnect"', allowed)
                elif path == '/api/credentials/{id}':
                    self.assertEqual(method, 'DELETE')
                    self.assertIn('starts_with("/api/credentials/")', allowed)
                    self.assertIn('strip_prefix("/api/credentials/")', domain)
                else:
                    self.assertEqual((method, path), ('DELETE', '/api/outputs/bind/{id}'))
                    self.assertIn('method=="DELETE" && path.strip_prefix("/api/outputs/bind/")', allowed)

    def test_live_binary_cookie_session(self):
        binary = ROOT / 'director-runtime/target/release/hongwai-director.exe'
        if not binary.exists():
            binary = ROOT / 'director-runtime/target/debug/hongwai-director.exe'
        if not binary.exists():
            self.skipTest('Director has not been built')
        def port():
            with socket.socket() as s:
                s.bind(('127.0.0.1', 0))
                return s.getsockname()[1]
        control, deck = port(), port()
        while deck == control:
            deck = port()
        origin = f'http://127.0.0.1:{control}'
        env = os.environ.copy()
        token = secrets.token_hex(32)
        for role in ('OPERATOR', 'SUPERVISOR', 'RECOGNITION', 'BRIDGE'):
            env[f'HONGWAI_{role}_TOKEN'] = token if role == 'OPERATOR' else secrets.token_hex(32)
        def request(method, path, body=None, headers=None):
            conn = http.client.HTTPConnection('127.0.0.1', control, timeout=5)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                r = conn.getresponse()
                return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
            finally:
                conn.close()
        with tempfile.TemporaryDirectory(prefix='director-ui-', dir=ROOT / 'director-runtime/target') as tmp:
            proc = subprocess.Popen([str(binary), '--bind', f'127.0.0.1:{control}', '--deck-bind', f'127.0.0.1:{deck}', '--state-dir', str(Path(tmp)/'state'), '--deck-root', str(Path(tmp)/'decks'), '--receiver-backend', 'mock', '--output-windows', 'hidden', '--com-mode', 'disabled', '--exit-on-stdin-eof'], cwd=tmp, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 15
                while True:
                    try:
                        status, _, _ = request('GET', '/director.html')
                        break
                    except OSError:
                        if proc.poll() is not None or time.monotonic() > deadline:
                            self.fail('Director failed to start')
                        time.sleep(.1)
                for path, content_type in [('/director.html', 'text/html'), ('/static/js/director-console.js?v=20261205c', 'application/javascript')]:
                    status, headers, body = request('GET', path)
                    self.assertEqual(status, 200)
                    self.assertEqual(headers['cache-control'], 'no-store')
                    self.assertEqual(headers['content-security-policy'], CSP)
                    self.assertTrue(headers['content-type'].startswith(content_type))
                    self.assertTrue(body)
                status, headers, _ = request('POST', '/auth/session', json.dumps({'token': token}), {'Origin': origin, 'Content-Type': 'application/json'})
                self.assertEqual(status, 204)
                cookie_header = headers['set-cookie']
                for flag in ['HttpOnly', 'SameSite=Strict', 'Path=/']:
                    self.assertIn(flag, cookie_header)
                self.assertNotIn('domain=', cookie_header.lower())
                cookie = cookie_header.split(';')[0]
                for path in ['/api/control/status', '/api/sources', '/api/layout', '/api/outputs/bindings', '/api/observations/presentation', '/api/preview/tv1.bmp']:
                    status, _, body = request('GET', path, headers={'Cookie': cookie, 'Sec-Fetch-Site': 'same-origin'})
                    self.assertEqual(status, 200, path)
                    if path.endswith('.bmp'):
                        self.assertEqual(body[:2], b'BM')
                    else:
                        json.loads(body)
                for method, headers in [('GET', {'Cookie': cookie}), ('GET', {'Cookie': cookie, 'Sec-Fetch-Site':'cross-site'}), ('POST', {'Cookie':cookie, 'Sec-Fetch-Site':'same-origin'})]:
                    self.assertEqual(request(method, '/health', headers=headers)[0], 403)
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                proc.stderr.close()
            self.assertEqual(proc.returncode, 0)


if __name__ == '__main__':
    unittest.main()
