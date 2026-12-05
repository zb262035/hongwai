"""Isolated two-service launcher; credentials travel exclusively in child environments."""
from dataclasses import dataclass, field
import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import threading
import time
from typing import Optional
from urllib import request

ROOT = Path(__file__).resolve().parents[1]
ROLES = ('operator', 'supervisor', 'recognition', 'bridge', 'control')


class TokenRedactingFilter(logging.Filter):
    def __init__(self, tokens):
        super().__init__()
        self._lock = threading.RLock()
        self.tokens = sorted((tokens.values() if isinstance(tokens, dict) else tokens), key=len, reverse=True)

    def add_token(self, token):
        with self._lock:
            self.tokens = sorted(set(self.tokens) | {token}, key=len, reverse=True)

    def scrub(self, value):
        if isinstance(value, str):
            with self._lock:
                tokens = tuple(self.tokens)
            for token in tokens:
                if token:
                    value = value.replace(token, '[REDACTED]')
            return value
        if isinstance(value, dict):
            return {self.scrub(k): self.scrub(v) for k, v in value.items()}
        if isinstance(value, tuple):
            return tuple(self.scrub(v) for v in value)
        if isinstance(value, list):
            return [self.scrub(v) for v in value]
        return self.scrub(str(value))

    def filter(self, record):
        # Render before clearing args, so object reprs and numeric formatters are safe too.
        rendered = record.getMessage()
        record.msg = self.scrub(rendered)
        record.args = ()
        if record.exc_info:
            record.msg += '\n' + self.scrub(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        if record.exc_text:
            record.exc_text = self.scrub(record.exc_text)
        if record.stack_info:
            record.stack_info = self.scrub(record.stack_info)
        return True


def default_binary():
    release = ROOT / 'director-runtime/target/release/hongwai-director.exe'
    return release if release.is_file() else ROOT / 'director-runtime/target/debug/hongwai-director.exe'


@dataclass
class StackConfig:
    director_port: int = 35890
    deck_port: int = 35891
    recognition_port: int = 35889
    manual_port: int = 35888
    director_bin: Path = field(default_factory=default_binary)
    python_exe: Path = Path('C:/hongwai-next-tools/python-env/python.exe')
    state_dir: Path = ROOT / 'data/director'
    deck_root: Path = ROOT / 'data/decks'
    log_dir: Path = ROOT / 'logs/director-stack'
    receiver_backend: str = 'mock'
    com_mode: str = 'live'
    output_windows: str = 'visible'
    preload_models: bool = False
    restart_backoff_s: float = .2
    tokens: dict = field(default=None, repr=False)
    startup_timeout_s: float = 60
    rustdesk_dll: Optional[Path] = None
    rustdesk_profile_dir: Optional[Path] = None
    session_token_file: Optional[Path] = None
    input_token_file: Optional[Path] = None
    max_consecutive_restart_failures: int = 5
    liveness_interval_s: float = 2.0
    liveness_failure_threshold: int = 3

    def __post_init__(self):
        if ROOT != Path('C:/hongwai-next').resolve() or not Path.cwd().resolve().is_relative_to(ROOT):
            raise ValueError('Run only inside C:/hongwai-next')
        for name in ('director_bin', 'state_dir', 'deck_root', 'log_dir'):
            path = Path(getattr(self, name)).resolve()
            if not path.is_relative_to(ROOT):
                raise ValueError('Stack paths must stay inside isolated workspace')
            setattr(self, name, path)
        self.python_exe = Path(self.python_exe).resolve()
        if any(self.python_exe.is_relative_to(Path(p).resolve()) for p in ('C:/hongwai', 'C:/hongwai-next-rustdesk')):
            raise ValueError('Protected Python interpreter')
        ports = [self.director_port, self.deck_port, self.recognition_port, self.manual_port]
        if len(set(ports)) != 4 or any(type(p) is not int or not 1 <= p <= 65535 for p in ports):
            raise ValueError('Four distinct valid ports required')
        if self.output_windows not in ('visible', 'hidden', 'off'):
            raise ValueError('Invalid output window mode')
        if self.com_mode not in ('live', 'mock', 'disabled') or self.receiver_backend not in ('mock', 'rustdesk'):
            raise ValueError('Invalid backend mode')
        for name in ('rustdesk_dll', 'rustdesk_profile_dir', 'session_token_file', 'input_token_file'):
            value = getattr(self, name)
            if name.startswith('rustdesk_') and self.receiver_backend == 'rustdesk':
                if value is None:
                    value = os.environ.get('HONGWAI_' + name.upper())
                if not value or not str(value).strip():
                    raise ValueError('RustDesk requires isolated DLL and profile paths')
            if value is not None:
                path = Path(value).resolve()
                if path == ROOT or not path.is_relative_to(ROOT):
                    raise ValueError('Stack paths must stay strictly inside isolated workspace')
                setattr(self, name, path)
        if self.session_token_file and self.session_token_file == self.input_token_file:
            raise ValueError('Input and output credential files must differ')
        for value in (self.max_consecutive_restart_failures, self.liveness_failure_threshold):
            if type(value) is not int or value < 1:
                raise ValueError('Failure thresholds must be positive integers')
        if not math.isfinite(self.liveness_interval_s) or self.liveness_interval_s <= 0:
            raise ValueError('Liveness interval must be positive and finite')
        if not math.isfinite(self.restart_backoff_s) or not 0 < self.restart_backoff_s <= 5:
            raise ValueError('Backoff must be between zero and five seconds')
        if not math.isfinite(self.startup_timeout_s) or not 0 < self.startup_timeout_s <= 300:
            raise ValueError('Startup timeout must be between zero and 300 seconds')
        self.tokens = dict(self.tokens) if self.tokens is not None else {r: secrets.token_hex(32) for r in ROLES}
        if self.input_token_file:
            try:
                supplied = json.loads(self.input_token_file.read_text(encoding='utf-8'))
                if not isinstance(supplied, dict) or set(supplied) - {'operator', 'control', 'bridge'}:
                    raise ValueError()
                self.tokens.update(supplied)
            except Exception:
                raise ValueError('Invalid input credential file') from None
        if set(self.tokens) != set(ROLES) or any(not isinstance(t, str) or len(t) < 32 or '\r' in t or '\n' in t for t in self.tokens.values()):
            raise ValueError('Five valid role credentials required')


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class DirectorStackSupervisor:
    def __init__(self, config=None):
        self.config = config or StackConfig()
        self.director_proc = self.rec_proc = None
        self.recognition_restarts = 0
        self.running = self.healthy = False
        self._stop = threading.Event()
        self._monitor = None
        self._readers = []
        self._session_file_created = False
        self.log = logging.getLogger('director-stack.' + secrets.token_hex(8))
        self.log.propagate = False
        self.log.setLevel(logging.INFO)
        self.config.log_dir.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(self.config.log_dir / 'supervisor.log', maxBytes=5*1024*1024, backupCount=3, encoding='utf-8')
        handler.addFilter(TokenRedactingFilter(self.config.tokens))
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        self.log.addHandler(handler)

    def _http(self, path, method='GET', recognition=False):
        port = self.config.recognition_port if recognition else self.config.director_port
        headers = {} if recognition else {'Authorization': 'Bearer ' + self.config.tokens['supervisor']}
        req = request.Request(f'http://127.0.0.1:{port}' + path, headers=headers, method=method,
                              data=b'{}' if method == 'POST' else None)
        try:
            with request.build_opener(request.ProxyHandler({}), NoRedirect()).open(req, timeout=.75) as response:
                data = response.read(1024*1024)
                return json.loads(data) if method == 'POST' else response.status == 200
        except Exception:
            if method == 'POST':
                raise RuntimeError('Supervisor control request failed') from None
            return False

    def director_liveness(self):
        return self._http('/health')

    def director_readiness(self):
        return self._http('/ready')

    def recognition_ready(self):
        return self._http('/auth', recognition=True)

    def disarm_director(self):
        return self._http('/api/control/disarm', 'POST')

    def rotate_recognition_session(self):
        result = self._http('/api/control/recognition_session/rotate', 'POST')
        self.config.tokens['recognition'] = result['recognition_token']
        for handler in self.log.handlers:
            for redactor in handler.filters:
                if isinstance(redactor, TokenRedactingFilter):
                    redactor.add_token(result['recognition_token'])
        return result

    def _env(self, recognition=False):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith('HONGWAI_')}
        roles = ('recognition', 'control') if recognition else ('operator', 'supervisor', 'recognition', 'bridge')
        env.update({f'HONGWAI_{r.upper()}_TOKEN': self.config.tokens[r] for r in roles})
        env['PYTHONIOENCODING'] = 'utf-8'
        if not recognition and self.config.receiver_backend == 'rustdesk':
            env['HONGWAI_RUSTDESK_DLL'] = str(self.config.rustdesk_dll)
            env['HONGWAI_RUSTDESK_PROFILE_DIR'] = str(self.config.rustdesk_profile_dir)
        if recognition:
            c = self.config
            env.update(HONGWAI_MODE='stack', HONGWAI_DIRECTOR_URL=f'http://127.0.0.1:{c.director_port}',
                       HONGWAI_HOST='127.0.0.1', HONGWAI_PORT=str(c.recognition_port), HONGWAI_HTTP_PORT=str(c.recognition_port),
                       HONGWAI_MANUAL_PORT=str(c.manual_port), HONGWAI_MANUAL_HTTP_PORT=str(c.manual_port),
                       HONGWAI_DOMAIN_HTTP_PORT='0', HONGWAI_PRELOAD_MODELS=str(int(c.preload_models)), HONGWAI_AUTO_LISTEN='0')
            if not c.preload_models:
                env['CUDA_VISIBLE_DEVICES'] = '-1'
        return env

    def _spawn(self, args, recognition=False):
        proc = subprocess.Popen(args, cwd=ROOT, env=self._env(recognition), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
        def drain():
            try:
                for line in proc.stdout:
                    self.log.info('%s: %s', 'recognition' if recognition else 'director', line.rstrip())
            finally:
                proc.stdout.close()
        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        self._readers.append(reader)
        return proc

    def _wait_ready(self, proc, probe):
        deadline = time.monotonic() + self.config.startup_timeout_s
        while not self._stop.is_set():
            if proc.poll() is not None:
                raise RuntimeError('Child exited before readiness')
            if probe():
                return
            if time.monotonic() >= deadline:
                raise RuntimeError('Child readiness timed out')
            self._stop.wait(.05)
        raise RuntimeError('Stack stopping')

    def _start_recognition(self):
        self.rec_proc = self._spawn([str(self.config.python_exe), '-m', 'app.main'], True)
        self._wait_ready(self.rec_proc, self.recognition_ready)

    def start(self):
        if self.running or self.director_proc is not None:
            raise RuntimeError('Supervisor already started')
        c = self.config
        try:
            self.director_proc = self._spawn([str(c.director_bin), '--exit-on-stdin-eof', '--bind', f'127.0.0.1:{c.director_port}',
                '--deck-bind', f'127.0.0.1:{c.deck_port}', '--state-dir', str(c.state_dir), '--deck-root', str(c.deck_root),
                '--output-windows', c.output_windows, '--receiver-backend', c.receiver_backend, '--com-mode', c.com_mode, '--python-exe', str(c.python_exe)])
            self._wait_ready(self.director_proc, lambda: self.director_liveness() and self.director_readiness())
            self.disarm_director()
            self.rotate_recognition_session()
            self._start_recognition()
            if c.session_token_file:
                self._write_session_token_file()
            self.running = self.healthy = True
            self._monitor = threading.Thread(target=self._monitor_loop, daemon=True)
            self._monitor.start()
            return self
        except Exception:
            self.stop()
            raise

    def operator_bootstrap(self):
        c = self.config
        return dict(director_url=f'http://127.0.0.1:{c.director_port}',
                    recognition_url=f'http://127.0.0.1:{c.recognition_port}',
                    deck_url=f'http://127.0.0.1:{c.deck_port}',
                    **{r + '_token': c.tokens[r] for r in ('operator', 'control', 'bridge')})

    def _write_session_token_file(self):
        path = self.config.session_token_file
        # Exclusive creation avoids overwriting existing files or following symlinks.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self._session_file_created = True
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                if os.name == 'nt' and shutil.which('icacls'):
                    identity = subprocess.check_output(['whoami', '/user', '/fo', 'csv', '/nh'], text=True)
                    import csv
                    sid = next(csv.reader([identity.strip()]))[1]
                    subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r', '*' + sid + ':F'],
                                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                json.dump(self.operator_bootstrap(), stream)
        except Exception:
            path.unlink(missing_ok=True)
            self._session_file_created = False
            raise RuntimeError('Session credential delivery failed') from None

    def _monitor_loop(self):
        consecutive_restart_failures = consecutive_liveness_failures = 0
        next_liveness_at = time.monotonic() + self.config.liveness_interval_s
        try:
            while not self._stop.wait(.02):
                if self.director_proc.poll() is not None:
                    raise RuntimeError('Director exited unexpectedly')
                fault = consecutive_restart_failures > 0 or self.rec_proc.poll() is not None
                if not fault and time.monotonic() >= next_liveness_at:
                    consecutive_liveness_failures = 0 if self.recognition_ready() else consecutive_liveness_failures + 1
                    next_liveness_at = time.monotonic() + self.config.liveness_interval_s
                    fault = consecutive_liveness_failures >= self.config.liveness_failure_threshold
                if fault:
                    self.log.warning('Recognition unavailable; disarming and rotating session')
                    self.disarm_director()
                    self.rotate_recognition_session()
                    self.recognition_restarts += 1
                    self._terminate(self.rec_proc)
                    if self._stop.wait(min(5., self.config.restart_backoff_s * 2**min(consecutive_restart_failures, 16))):
                        break
                    try:
                        self._start_recognition()
                    except Exception:
                        consecutive_restart_failures += 1
                        self._terminate(self.rec_proc)
                        self.log.warning('Recognition restart failed (%d)', consecutive_restart_failures)
                        if consecutive_restart_failures >= self.config.max_consecutive_restart_failures:
                            raise RuntimeError('Recognition restart limit reached') from None
                        continue
                    consecutive_restart_failures = consecutive_liveness_failures = 0
                    next_liveness_at = time.monotonic() + self.config.liveness_interval_s
        except Exception:
            if not self._stop.is_set():
                self.log.error('Stack unhealthy; stopping Recognition')
                self.healthy = self.running = False
                self._terminate(self.rec_proc)

    @staticmethod
    def _terminate(proc, eof=False):
        if proc is None:
            return
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
        if proc.poll() is None:
            if not eof:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    def stop(self):
        self._stop.set()
        if self._monitor:
            self._monitor.join(timeout=10)
        self._terminate(self.rec_proc)
        self._terminate(self.director_proc, eof=True)
        for reader in self._readers:
            reader.join(timeout=5)
        self.running = self.healthy = False
        if self._session_file_created:
            self.config.session_token_file.unlink(missing_ok=True)
            self._session_file_created = False
        for handler in self.log.handlers[:]:
            handler.close()
            self.log.removeHandler(handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name, default in [('director', 35890), ('deck', 35891), ('recognition', 35889), ('manual', 35888)]:
        parser.add_argument('--' + name + '-port', type=int, default=default)
    parser.add_argument('--output-windows', choices=('visible', 'hidden', 'off'), default='visible')
    parser.add_argument('--com-mode', choices=('live', 'mock', 'disabled'), default='live')
    parser.add_argument('--receiver-backend', choices=('mock', 'rustdesk'), default='mock')
    parser.add_argument('--preload-models', action='store_true')
    for name in ('rustdesk-dll', 'rustdesk-profile-dir', 'session-token-file', 'input-token-file'):
        parser.add_argument('--' + name, type=Path)
    for name, default in [('state-dir', ROOT/'data/director'), ('deck-root', ROOT/'data/decks'), ('log-dir', ROOT/'logs/director-stack')]:
        parser.add_argument('--' + name, type=Path, default=default)
    parser.add_argument('--check-only', action='store_true')
    args = vars(parser.parse_args())
    check = args.pop('check_only')
    config = StackConfig(**args)
    if check:
        print(json.dumps({k: str(v) for k, v in vars(config).items() if k != 'tokens'}, indent=2))
        return 0
    supervisor = DirectorStackSupervisor(config)
    try:
        supervisor.start()
        if sys.stdout.isatty() and not config.session_token_file:
            info = supervisor.operator_bootstrap()
            sys.stdout.write('Local operator session: ' + json.dumps({k: info[k] for k in
                ('director_url', 'operator_token', 'control_token', 'bridge_token')}) + '\n')
            sys.stdout.flush()
        while supervisor.running:
            time.sleep(.2)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        supervisor.stop()


if __name__ == '__main__':
    raise SystemExit(main())
