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
        self.assertEqual(parser.scripts, ['/static/js/modules/app-hotkeys.js?v=20261212hk2',
                                          '/static/js/director-console.js?v=20261212hk1'])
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
        self.assertIn('Promise.allSettled', js)
        for id in ['tv3-window-select', 'tv3-window-mode', 'tv3-windows-refresh', 'tv3-window-place', 'tv3-window-restore', 'tv3-window-status']:
            self.assertIn(f'id="{id}"', html)
            self.assertIn(f"'{id}'", js)
        self.assertIn('-- 请选择本机窗口 --', js)
        self.assertIn('JSON.stringify([w.hwnd, w.pid, w.thread_id, w.class_name])', js)
        self.assertIn('thread_id: w.thread_id, class_name: w.class_name', js)
        self.assertIn("? current : ''", js)
        self.assertIn("$('tv3-window-place').disabled = !select.value", js)
        self.assertIn('payload.restore_count', js)
        for path in ['/api/tv3/windows', '/api/tv3/window/place', '/api/tv3/window/restore']:
            self.assertIn(path, js)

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

    def test_tv3_refresh_preserves_only_explicit_selection_and_sends_identity(self):
        node = shutil.which('node')
        self.assertIsNotNone(node, 'Node required for TV3 selection regression')
        script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const js = fs.readFileSync(process.argv[1], 'utf8');
const elements = new Map();
function el(tag, text) { return {textContent:text, value:'', children:[], append(e){this.children.push(e);}, replaceChildren(){this.children=[];this.value='';}, addEventListener(type, fn){this[type]=fn;}}; }
const $ = id => { if (!elements.has(id)) elements.set(id, el()); return elements.get(id); };
const actions = new Map(); let sent;
const context = { $, el, document:{}, action:(id,fn)=>actions.set(id,fn), mutate:(route,payload)=>{sent={route,payload};}, tv3Windows:[] };
vm.createContext(context);
const renderer = js.slice(js.indexOf('  const tv3WindowKey ='), js.indexOf('  const previews'));
const handlers = js.slice(js.indexOf("  $('tv3-window-place').disabled = true;"), js.indexOf("  action('tv3-window-restore'"));
vm.runInContext(renderer + handlers, context);
const a = {hwnd:'0x1',pid:11,thread_id:101,class_name:'ClassA',title:'A'};
const b = {hwnd:'0x2',pid:12,thread_id:102,class_name:'ClassB',title:'B'};
const keyA = JSON.stringify([a.hwnd, a.pid, a.thread_id, a.class_name]);
const keyB = JSON.stringify([b.hwnd, b.pid, b.thread_id, b.class_name]);
const select = $('tv3-window-select'), place = $('tv3-window-place');
context.renderTv3Windows({windows:[a,b],restore_count:0});
assert.equal(select.children[0].value,''); assert(select.children[0].textContent.includes('-- '));
assert.equal(select.value,''); assert(place.disabled);
select.value=keyA; select.change(); assert(!place.disabled);
context.renderTv3Windows({windows:[b,a],placed:a,restore_count:2});
assert.equal(select.value,keyA); assert(!place.disabled);
assert($('tv3-window-status').textContent.includes('2'));
(async()=>{
  await actions.get('tv3-window-place')();
  assert.equal(sent.payload.thread_id,101); assert.equal(sent.payload.class_name,'ClassA');
  assert.equal(sent.payload.hwnd,'0x1'); assert.equal(sent.payload.pid,11);
  context.renderTv3Windows({windows:[{...a,class_name:'ClassB'},b],restore_count:1});
  assert.equal(select.value,''); assert(place.disabled);
  select.value=keyB; select.change(); assert(!place.disabled);
  context.document.activeElement=select;
  context.renderTv3Windows({windows:[a],restore_count:1});
  assert.equal(select.value,''); assert(place.disabled);
  await assert.rejects(actions.get('tv3-window-place')(), /no_window_selected/);
  select.value=keyA; select.change();
  context.renderTv3Windows({windows:[{...a,thread_id:999}],restore_count:1});
  assert.equal(select.value,''); assert(place.disabled);
  context.renderTv3Windows({windows:[],restore_count:0});
  assert.equal(select.children.length,1); assert.equal(select.value,''); assert(place.disabled);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        result = subprocess.run([node, '--unhandled-rejections=strict', '-e', script, str(JS)], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_tv2_program_tags_hide_offline_sources(self):
        node = shutil.which('node')
        self.assertIsNotNone(node, 'Node required for TV2 tag regression')
        script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const js = fs.readFileSync(process.argv[1], 'utf8');
const elements = new Map();
function el(tag, text, cls) { return {tag, textContent:text, className:cls, children:[], append(...es){this.children.push(...es);}, replaceChildren(){this.children=[];}}; }
const $ = id => { if (!elements.has(id)) elements.set(id, el('div')); return elements.get(id); };
const context = { $, el, pretty: JSON.stringify, button: (label, fn) => el('button', label), mutate(){}, requestId: () => 'r1', sources: [], activeLayoutSources: new Set(['win_1','win_2','win_3','win_4']) };
vm.createContext(context);
const fnSrc = js.slice(js.indexOf('  function renderSources()'), js.indexOf('  function select('));
vm.runInContext(fnSrc, context);
const mk = (id, alias, status) => ({source_id:id, alias, status, endpoint:{host:'1.2.3.4',port:21128,remote_display:0}, last_frame_seq:1, last_frame_age_ms:5, last_error:null});
context.sources = [mk('win_1','Win1','receiving'), mk('win_2','Win2','disconnected'), mk('win_3','Win3','stale'), mk('win_4','Win4','connecting'), mk('win_5','Win5','receiving')];
context.renderSources();
assert.deepEqual($('program-sources').children.map(c => c.textContent), ['Win1 (win_1)', '仅人工覆盖：', 'Win5 (win_5) [手动]']);
context.activeLayoutSources = new Set();
context.renderSources();
assert.deepEqual($('program-sources').children.map(c => c.textContent), ['暂无 TV1 在线视频源', '仅人工覆盖：', 'Win1 (win_1) [手动]', 'Win5 (win_5) [手动]']);
context.sources = [mk('win_2','Win2','disconnected')];
context.renderSources();
assert.deepEqual($('program-sources').children.map(c => c.textContent), ['暂无 TV1 在线视频源']);
"""
        result = subprocess.run([node, '--unhandled-rejections=strict', '-e', script, str(JS)], capture_output=True, text=True, timeout=30)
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
        self.assertEqual(len(entries), 42)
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
                for path, content_type in [('/director.html', 'text/html'),
                                           ('/static/js/modules/app-hotkeys.js?v=20261212hk2', 'application/javascript'),
                                           ('/static/js/director-console.js?v=20261212hk1', 'application/javascript')]:
                    status, headers, body = request('GET', path)
                    self.assertEqual(status, 200)
                    self.assertEqual(headers['cache-control'], 'no-store')
                    self.assertEqual(headers['content-security-policy'], CSP)
                    self.assertTrue(headers['content-type'].startswith(content_type))
                    self.assertTrue(body)
                    if path == '/director.html':
                        self.assertIn(b'id="hk-editor"', body)
                        self.assertNotIn(b'<!-- studio-hotkeys -->', body)
                status, headers, _ = request('POST', '/auth/session', json.dumps({'token': token}), {'Origin': origin, 'Content-Type': 'application/json'})
                self.assertEqual(status, 204)
                cookie_header = headers['set-cookie']
                for flag in ['HttpOnly', 'SameSite=Strict', 'Path=/']:
                    self.assertIn(flag, cookie_header)
                self.assertNotIn('domain=', cookie_header.lower())
                cookie = cookie_header.split(';')[0]
                for path in ['/api/control/status', '/api/hotkeys', '/api/sources', '/api/layout', '/api/outputs/bindings', '/api/observations/presentation', '/api/preview/tv1.bmp']:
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
