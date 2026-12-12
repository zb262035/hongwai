import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from scripts import build_release_packages as build
from scripts import import_models_pack as models
from scripts import install_studio as installer
from scripts.director_shutdown_pipe import ShutdownPipe, pipe_name

ROOT = Path(__file__).resolve().parents[2]


class ReleasePackagesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='.release-test-', dir=ROOT)
        self.root = Path(self.temp.name)
        for directory in ('app', 'templates', 'static', 'scripts', 'desktop-shell/publish', 'models', 'docs/p4', 'director', 'director-runtime', 'rustdesk-p0/libs/hbb_common'):
            (self.root/directory).mkdir(parents=True, exist_ok=True)
        for name in ('desktop-shell/publish/HongwaiStudio.exe', 'director-runtime/target/release/hongwai-director.exe', 'rustdesk-p0/target/release/librustdesk.dll', 'dist/hongwai-sender-win-x64.zip', 'rustdesk-p0/LICENCE', 'models/tiny.onnx', 'start-director-voice.bat', 'stop-director.bat', 'app/code.py', 'app/data/credentials.json', 'app/models/secret.pt', 'app/.git/config', 'app/__pycache__/x.pyc'):
            p = self.root/name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b'mock-'+name.encode())
        (self.root/'docs/p4/compliance-manifest.json').write_text('{}')
        for name in ('install_studio.py', 'import_models_pack.py', 'build_release_packages.py'):
            (self.root/'scripts'/name).write_bytes((ROOT/'scripts'/name).read_bytes())

    def tearDown(self):
        self.temp.cleanup()

    def test_app_build_verify_and_exclusions(self):
        dest = build.build_app(self.root)
        models.verify_tree(dest, 'SHA256SUMS.txt')
        required = {'HongwaiStudio.exe', 'director-runtime/target/release/hongwai-director.exe', 'rustdesk-p0/target/release/librustdesk.dll', 'LICENSE-AGPL-3.0.txt', 'THIRD_PARTY_NOTICES.txt'}
        with zipfile.ZipFile(dest.with_suffix('.zip')) as z:
            names = set(z.namelist())
        self.assertTrue(required <= names)
        for name in names:
            self.assertFalse(set(Path(name).parts) & {'models', 'data', '.git', '__pycache__'})
        build.verify_release(self.root)
        (dest/'app/code.py').write_text('tamper')
        with self.assertRaises(ValueError):
            models.verify_tree(dest, 'SHA256SUMS.txt')

    def test_hotkey_companion_equality_and_rust_embedded_assets(self):
        for name in build.DIRECTOR_ASSETS + ('director-runtime/src/bin/hongwai-director.rs',
                                            'win-hotkey/Program.cs', 'win-hotkey/bin/Debug/generated.txt'):
            path = self.root/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
        with zipfile.ZipFile(self.root/'dist/hongwai-sender-win-x64.zip', 'w') as inner:
            inner.writestr('hongwai-sender-win-x64/hongwai-hotkey.exe', b'client')
        cast = self.root/'dist/hongwai-cast-sender-win-x64.zip'
        with zipfile.ZipFile(cast, 'w') as inner:
            inner.writestr('hongwai-hotkey.exe', b'wrong-build')
        with self.assertRaisesRegex(ValueError, '热键程序版本不一致'):
            build.build_app(self.root)
        with zipfile.ZipFile(cast, 'w') as inner:
            inner.writestr('hongwai-hotkey.exe', b'client')
        dest = build.build_app(self.root)
        build.verify_release(self.root)
        source = dest/'corresponding-source'
        self.assertTrue((source/'win-hotkey/Program.cs').is_file())
        self.assertFalse((source/'win-hotkey/bin').exists())
        self.assertTrue((source/'director-runtime/src/bin/hongwai-director.rs').is_file())
        (source/'templates/hotkeys.html').write_text('out-of-date')
        with self.assertRaisesRegex(ValueError, '导播台文件'):
            build.verify_hotkey_payload(dest)

    def test_optional_cast_tools_and_sender(self):
        names = ('dist/cast-tools/ffmpeg.exe', 'dist/cast-tools/FFmpeg-LICENSE.txt',
                 'dist/hongwai-cast-sender-win-x64.zip')
        for name in names:
            p = self.root/name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b'cast-fixture')
        dest = build.build_app(self.root)
        with zipfile.ZipFile(dest.with_suffix('.zip')) as z:
            for name in names: self.assertEqual(z.read(name), b'cast-fixture')
            self.assertIn('FFmpeg-LICENSE.txt', z.read('THIRD_PARTY_NOTICES.txt').decode('utf-8'))
        build.verify_release(self.root)
        (self.root/names[1]).unlink()
        dest = build.build_app(self.root)
        self.assertFalse((dest/names[0]).exists())
        self.assertTrue((dest/names[2]).exists())

    def test_models_roundtrip_and_tamper(self):
        archive = build.build_models(self.root)
        target = self.root/'installed'
        models.import_pack(archive, target)
        original = (target/'models/tiny.onnx').read_bytes()
        with zipfile.ZipFile(archive) as z:
            entries = {i.filename: z.read(i) for i in z.infolist()}
        entries['models/tiny.onnx'] = b'tampered'
        with zipfile.ZipFile(archive, 'w') as z:
            for name, value in entries.items():
                z.writestr(name, value)
        with self.assertRaises(ValueError):
            models.import_pack(archive, target)
        self.assertEqual((target/'models/tiny.onnx').read_bytes(), original)
        self.assertFalse(list(target.glob('.models-stage-*')))

    def test_traversal_and_limits_and_links(self):
        archive = self.root/'bad.zip'
        for name in ('../evil', '/evil', 'C:/evil', 'models/../evil', 'models\\evil', 'models/CON'):
            with zipfile.ZipFile(archive, 'w') as z:
                z.writestr(name, b'x')
            with self.assertRaises(ValueError):
                models.import_pack(archive, self.root/'installed')
        archive = build.build_models(self.root)
        for limits in ({'max_total': 1}, {'max_file': 1}):
            with self.assertRaises(ValueError):
                models.import_pack(archive, self.root/'installed', **limits)
        with zipfile.ZipFile(archive, 'w') as z:
            info = zipfile.ZipInfo('models/link')
            info.create_system = 3
            info.external_attr = 0o120777 << 16
            z.writestr(info, 'target')
        with self.assertRaises(ValueError):
            models.import_pack(archive, self.root/'installed')
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('models/bomb', b'0'*2_000_000)
        with self.assertRaises(ValueError):
            models.import_pack(archive, self.root/'installed')

    def test_install_uninstall_keeps_user_data(self):
        dest = build.build_app(self.root)
        local = self.root/'localappdata'
        userdata = local/'HongwaiStudio/voiceprints/user.pt'
        userdata.parent.mkdir(parents=True)
        userdata.write_bytes(b'private')
        with patch.dict(os.environ, {'LOCALAPPDATA': str(local)}):
            target = installer.install(dest, self.root/'installed', shortcuts=False)
            for name in ('data/voiceprints/u.pt', 'models/tiny.onnx', 'logs/session.log', 'custom.txt'):
                p = target/name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b'user-owned')
            marker = json.loads((target/installer.MARKER).read_text())
            self.assertIn('HongwaiStudio.exe', marker['installed_files'])
            self.assertIn('SHA256SUMS.txt', marker['installed_files'])
            self.assertEqual(marker['shortcuts'], [])
            installer.uninstall(target)
            self.assertFalse((target/'HongwaiStudio.exe').exists())
            for name in ('data/voiceprints/u.pt', 'models/tiny.onnx', 'logs/session.log', 'custom.txt'):
                self.assertEqual((target/name).read_bytes(), b'user-owned')
        self.assertEqual(userdata.read_bytes(), b'private')
        (dest/'HongwaiStudio.exe').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            installer.install(dest, self.root/'rejected', shortcuts=False)
        self.assertFalse((self.root/'rejected').exists())

    def test_path_boundary_and_crlf(self):
        for value in ('C:/hongwai/test', 'C:/hongwai-next-rustdesk/test', 'C:/outside/test', str(ROOT)):
            with self.assertRaises(ValueError):
                models.safe_path(value)
        data = (ROOT/'start-director-voice.bat').read_bytes()
        self.assertNotIn(b'\n', data.replace(b'\r\n', b''))
        self.assertIn(b'/auth', data)

    def test_install_path_policy(self):
        for value in ('C:/hongwai', 'C:/hongwai-next-rustdesk', 'C:/Windows/System32', 'C:/Program Files'):
            with self.assertRaises(ValueError):
                models.safe_install_path(value)
        for value in (self.root/'Downloads/package.zip', self.root/'Local/Programs/HongwaiStudio'):
            self.assertEqual(models.safe_install_path(value), value)
        release_install = Path(os.environ['LOCALAPPDATA'])/'Programs/HongwaiStudio'
        self.assertEqual(models.safe_install_path(release_install), release_install)
        self.assertEqual(models.safe_install_path('C:/Downloads/package.zip'), Path('C:/Downloads/package.zip'))
        # Synthetic reparse metadata is deterministic without OS symlink privileges.
        import stat
        original = Path.lstat
        def reparse(p, *args, **kwargs):
            if p == self.root:
                from types import SimpleNamespace
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
            return original(p, *args, **kwargs)
        with patch.object(Path, 'lstat', reparse):
            with self.assertRaises(ValueError):
                models.safe_install_path(self.root/'linked/file')

    def test_supervisor_relocated_root_and_runtime_boundary(self):
        from scripts.run_director_stack import StackConfig
        relocated = self.root/'release'
        runtime = self.root/'userdata'
        fields = dict(director_bin=relocated/'director.exe', python_exe=relocated/'python.exe',
                      state_dir=runtime/'state', deck_root=runtime/'decks', log_dir=runtime/'logs',
                      receiver_backend='rustdesk', rustdesk_dll=relocated/'receiver.dll',
                      rustdesk_profile_dir=runtime/'profile')
        with patch('scripts.run_director_stack.ROOT', relocated), \
             patch('pathlib.Path.cwd', return_value=relocated), \
             patch.dict(os.environ, HONGWAI_DESKTOP_DATA_DIR=str(runtime)):
            self.assertEqual(StackConfig(**fields).state_dir, runtime/'state')
            for key in ('state_dir', 'deck_root', 'log_dir', 'rustdesk_profile_dir', 'director_bin', 'rustdesk_dll'):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    StackConfig(**{**fields, key: self.root/'unauthorized/file'})
            for key in ('state_dir', 'python_exe'):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    StackConfig(**{**fields, key: Path('C:/hongwai/private')})

    def test_purge_only_removes_runtime_data(self):
        target = installer.install(build.build_app(self.root), self.root/'installed', shortcuts=False)
        (target/'data').mkdir()
        (target/'data/private').write_bytes(b'data')
        (target/'custom.txt').write_bytes(b'custom')
        installer.uninstall(target, keep_data=False)
        self.assertFalse((target/'data').exists())
        self.assertEqual((target/'custom.txt').read_bytes(), b'custom')

    def test_pipe_name_validation(self):
        for value in ('../bad', 'a\\b', '', 'x'*129, 'pipe\n'):
            with self.assertRaises(argparse.ArgumentTypeError):
                pipe_name(value)
        self.assertEqual(pipe_name('Studio_test-1'), 'Studio_test-1')

    @unittest.skipUnless(os.name == 'nt', 'Windows named pipe ACL')
    def test_current_user_pipe_shutdown(self):
        import win32api, win32con, win32file, win32security
        class Stack:
            def __init__(self):
                self._stop = threading.Event()
                self.disarmed = self.stopped = False
            def disarm_director(self):
                self.disarmed = True
            def stop(self):
                self.stopped = True
        stack = Stack()
        name = 'release-test-'+str(os.getpid())
        pipe = ShutdownPipe(name, stack)
        try:
            sd = win32security.GetSecurityInfo(pipe.handle, win32security.SE_KERNEL_OBJECT, win32security.DACL_SECURITY_INFORMATION)
            acl = sd.GetSecurityDescriptorDacl()
            self.assertEqual(acl.GetAceCount(), 1)
            token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
            try:
                sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
            finally:
                token.Close()
            self.assertEqual(str(acl.GetAce(0)[2]), str(sid))
            with self.assertRaises(argparse.ArgumentTypeError):
                ShutdownPipe('../invalid', stack)
            client = win32file.CreateFile('\\\\.\\pipe\\'+name, win32con.GENERIC_READ | win32con.GENERIC_WRITE, 0, None, win32con.OPEN_EXISTING, 0, None)
            try:
                win32file.WriteFile(client, b'shutdown\n')
                self.assertEqual(win32file.ReadFile(client, 64)[1], b'ok\n')
            finally:
                win32file.CloseHandle(client)
            pipe.thread.join(3)
            self.assertTrue(stack.disarmed and stack.stopped and stack._stop.is_set())
        finally:
            stack._stop.set()
            pipe.close()


if __name__ == '__main__':
    unittest.main()
