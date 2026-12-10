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
import subprocess
import sys
import threading
import time
from typing import Optional
from urllib import request

from scripts.import_models_pack import safe_install_path

ROOT = Path(__file__).absolute().parents[1]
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


def default_python():
    portable = ROOT / 'python-env/python.exe'
    return portable if portable.is_file() else Path('C:/hongwai-next-tools/python-env/python.exe')


@dataclass
class StackConfig:
    director_port: int = 35890
    deck_port: int = 35891
    recognition_port: int = 35889
    manual_port: int = 35888
    director_bin: Path = field(default_factory=default_binary)
    python_exe: Path = field(default_factory=default_python)
    state_dir: Path = ROOT / 'data/director'
    deck_root: Path = ROOT / 'data/decks'
    log_dir: Path = ROOT / 'logs/director-stack'
    receiver_backend: str = 'mock'
    com_mode: str = 'live'
    output_windows: str = 'visible'
    restart_director: bool = False
    director_restart_backoff_s: float = 1.0
    preload_models: bool = False
    restart_backoff_s: float = .2
    tokens: dict = field(default=None, repr=False)
    startup_timeout_s: float = 60
    rustdesk_dll: Optional[Path] = None
    rustdesk_profile_dir: Optional[Path] = None
    max_consecutive_restart_failures: int = 5
    liveness_interval_s: float = 2.0
    liveness_failure_threshold: int = 3

    def __post_init__(self):
        root = safe_install_path(ROOT)
        if not safe_install_path(Path.cwd()).is_relative_to(root):
            raise ValueError('Run only inside application root')
        data_home = os.environ.get('HONGWAI_DESKTOP_DATA_DIR')
        if not data_home and os.environ.get('LOCALAPPDATA'):
            data_home = str(Path(os.environ['LOCALAPPDATA'])/'HongwaiStudio')
        allowed = [root] + ([safe_install_path(data_home)] if data_home else [])
        def stack_path(value, runtime=False):
            path = safe_install_path(value)
            if not any(path != base and path.is_relative_to(base) for base in (allowed if runtime else [root])):
                raise ValueError('Stack paths must stay inside application or authorized data directory')
            return path
        for name in ('director_bin', 'state_dir', 'deck_root', 'log_dir'):
            setattr(self, name, stack_path(getattr(self, name), name != 'director_bin'))
        self.python_exe = safe_install_path(self.python_exe)
        ports = [self.director_port, self.deck_port, self.recognition_port, self.manual_port]
        if len(set(ports)) != 4 or any(type(p) is not int or not 1 <= p <= 65535 for p in ports):
            raise ValueError('Four distinct valid ports required')
        if self.output_windows not in ('visible', 'hidden', 'off'):
            raise ValueError('Invalid output window mode')
        if self.com_mode not in ('live', 'mock', 'disabled') or self.receiver_backend not in ('mock', 'rustdesk'):
            raise ValueError('Invalid backend mode')
        for name in ('rustdesk_dll', 'rustdesk_profile_dir'):
            value = getattr(self, name)
            if name.startswith('rustdesk_') and self.receiver_backend == 'rustdesk':
                if value is None:
                    value = os.environ.get('HONGWAI_' + name.upper())
                if not value or not str(value).strip():
                    raise ValueError('RustDesk requires isolated DLL and profile paths')
            if value is not None:
                setattr(self, name, stack_path(value, name == 'rustdesk_profile_dir'))
        if not math.isfinite(self.director_restart_backoff_s) or not 0 < self.director_restart_backoff_s <= 10:
            raise ValueError('Director backoff must be positive and bounded')
        for value in (self.max_consecutive_restart_failures, self.liveness_failure_threshold):
            if type(value) is not int or value < 1:
                raise ValueError('Failure thresholds must be positive integers')
        if not math.isfinite(self.liveness_interval_s) or self.liveness_interval_s <= 0:
            raise ValueError('Liveness interval must be positive and finite')
        if not math.isfinite(self.restart_backoff_s) or not 0 < self.restart_backoff_s <= 5:
            raise ValueError('Backoff must be between zero and five seconds')
        if not math.isfinite(self.startup_timeout_s) or not 0 < self.startup_timeout_s <= 300:
            raise ValueError('Startup timeout must be between zero and 300 seconds')
        supplied = validate_tokens(self.tokens if self.tokens is not None else {})
        self.tokens = {r: secrets.token_hex(32) for r in ROLES}
        self.tokens.update(supplied)


def validate_tokens(supplied):
    if (not isinstance(supplied, dict) or set(supplied) - {'operator', 'control', 'bridge'}
            or any(not isinstance(t, str) or len(t) < 32 or '\r' in t or '\n' in t
                   for t in supplied.values())):
        raise ValueError('Invalid provisioned credentials')
    return dict(supplied)


def read_stdin_tokens():
    # Read one extra byte to reject oversized input without unbounded allocation.
    try:
        raw = sys.stdin.buffer.read(4097)
        if len(raw) > 4096:
            raise ValueError()
        return validate_tokens(json.loads(raw.decode('utf-8')))
    except (ValueError, UnicodeError, OSError):
        raise ValueError('Invalid stdin credentials') from None


def format_operator_tty_banner(config) -> str:
    return 'Local operator session: ' + json.dumps(dict(
        director_url=f'http://127.0.0.1:{config.director_port}',
        recognition_url=f'http://127.0.0.1:{config.recognition_port}',
        deck_url=f'http://127.0.0.1:{config.deck_port}',
        **{r + '_token': config.tokens[r] for r in ('operator', 'control', 'bridge')})) + '\n'



class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class DirectorStackSupervisor:
    def __init__(self, config=None):
        self.config = config or StackConfig()
        self.director_proc = self.rec_proc = None
        self.recognition_restarts = 0
        self.director_restarts = 0
        self.running = self.healthy = False
        self._stop = threading.Event()
        self._monitor = None
        self._readers = []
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
        if os.environ.get('HONGWAI_DESKTOP_DATA_DIR'):
            env['HONGWAI_DESKTOP_DATA_DIR'] = str(safe_install_path(os.environ['HONGWAI_DESKTOP_DATA_DIR']))
        if not recognition:
            for key in ('HONGWAI_CAST_FFMPEG', 'HONGWAI_CAST_LISTEN', 'HONGWAI_OUTPUT_FPS'):
                if key in os.environ:
                    env[key] = os.environ[key]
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

    def _start_director(self):
        c = self.config
        cast_args = []
        ffmpeg = ROOT / 'dist/cast-tools/ffmpeg.exe'
        if 'HONGWAI_CAST_FFMPEG' not in os.environ and ffmpeg.is_file():
            cast_args = ['--cast-ffmpeg', str(ffmpeg.absolute())]
        self.director_proc = self._spawn([str(c.director_bin), '--exit-on-stdin-eof', '--bind', f'127.0.0.1:{c.director_port}',
            '--deck-bind', f'127.0.0.1:{c.deck_port}', '--state-dir', str(c.state_dir), '--deck-root', str(c.deck_root),
            '--output-windows', c.output_windows, '--receiver-backend', c.receiver_backend, '--com-mode', c.com_mode, '--python-exe', str(c.python_exe)] + cast_args)
        self._wait_ready(self.director_proc, lambda: self.director_liveness() and self.director_readiness())

    def start(self):
        if self.running or self.director_proc is not None:
            raise RuntimeError('Supervisor already started')
        c = self.config
        try:
            self._start_director()
            self.disarm_director()
            self.rotate_recognition_session()
            self._start_recognition()
            self.running = self.healthy = True
            self._monitor = threading.Thread(target=self._monitor_loop, daemon=True)
            self._monitor.start()
            return self
        except Exception:
            self.stop()
            raise

    def _monitor_loop(self):
        consecutive_restart_failures = consecutive_liveness_failures = 0
        director_failures = 0
        director_stable_since = time.monotonic()
        director_pending = False
        next_liveness_at = time.monotonic() + self.config.liveness_interval_s
        try:
            while not self._stop.wait(.02):
                if time.monotonic() - director_stable_since >= 60 and not director_pending:
                    director_failures = 0
                if director_pending or self.director_proc.poll() is not None:
                    if not self.config.restart_director:
                        raise RuntimeError('Director exited unexpectedly')
                    if director_failures >= self.config.max_consecutive_restart_failures:
                        raise RuntimeError('Director restart limit reached')
                    director_failures += 1
                    director_pending = True
                    self._terminate(self.rec_proc)
                    self._terminate(self.director_proc)
                    delay = min(10., self.config.director_restart_backoff_s * 2**(director_failures-1))
                    self.log.warning('Director unavailable; recovery attempt %d in %.1fs', director_failures, delay)
                    if self._stop.wait(delay):
                        break
                    try:
                        self.director_restarts += 1
                        self._start_director()
                        self.disarm_director()
                        self.rotate_recognition_session()
                        self._start_recognition()
                    except Exception:
                        self.log.warning('Director recovery failed (%d)', director_failures)
                        continue
                    director_pending = False
                    director_stable_since = time.monotonic()
                    consecutive_restart_failures = consecutive_liveness_failures = 0
                    next_liveness_at = time.monotonic() + self.config.liveness_interval_s
                    self.log.info('Director and Recognition recovered; control remains disarmed')
                    continue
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
        for handler in self.log.handlers[:]:
            handler.close()
            self.log.removeHandler(handler)


def main(argv=None):
    try:
        from scripts.director_shutdown_pipe import ShutdownPipe, pipe_name
    except ModuleNotFoundError:
        from director_shutdown_pipe import ShutdownPipe, pipe_name
    parser = argparse.ArgumentParser(description=__doc__)
    for name, default in [('director', 35890), ('deck', 35891), ('recognition', 35889), ('manual', 35888)]:
        parser.add_argument('--' + name + '-port', type=int, default=default)
    parser.add_argument('--output-windows', choices=('visible', 'hidden', 'off'), default='visible')
    parser.add_argument('--com-mode', choices=('live', 'mock', 'disabled'), default='live')
    parser.add_argument('--receiver-backend', choices=('mock', 'rustdesk'), default='mock')
    parser.add_argument('--restart-director', action='store_true')
    parser.add_argument('--preload-models', action='store_true')
    parser.add_argument('--python-exe', type=Path, default=default_python())
    parser.add_argument('--director-bin', type=Path, default=default_binary())
    for name in ('rustdesk-dll', 'rustdesk-profile-dir'):
        parser.add_argument('--' + name, type=Path)
    for name, default in [('state-dir', ROOT/'data/director'), ('deck-root', ROOT/'data/decks'), ('log-dir', ROOT/'logs/director-stack')]:
        parser.add_argument('--' + name, type=Path, default=default)
    parser.add_argument('--check-only', action='store_true')
    parser.add_argument('--tokens-from-stdin', action='store_true')
    parser.add_argument('--shutdown-pipe', type=pipe_name)
    args = vars(parser.parse_args(argv))
    try:
        if args.pop('tokens_from_stdin'):
            args['tokens'] = read_stdin_tokens()
    except ValueError:
        parser.error('Invalid stdin credentials')
    check = args.pop('check_only')
    shutdown_name = args.pop('shutdown_pipe')
    if shutdown_name and os.name != 'nt':
        parser.error('--shutdown-pipe requires Windows')
    config = StackConfig(**args)
    if check:
        print(json.dumps({k: str(v) for k, v in vars(config).items() if k != 'tokens'}, indent=2))
        return 0
    supervisor = DirectorStackSupervisor(config)
    pipe = None
    try:
        if shutdown_name:
            pipe = ShutdownPipe(shutdown_name, supervisor)
        supervisor.start()
        if sys.stdout.isatty():
            sys.stdout.write(format_operator_tty_banner(config))
            sys.stdout.flush()
        while supervisor.running and not supervisor._stop.wait(.2):
            pass
        if pipe:
            pipe.thread.join(timeout=30)
        return 0 if supervisor._stop.is_set() is True else 1
    except KeyboardInterrupt:
        return 0
    finally:
        supervisor.stop()
        if pipe:
            pipe.close()


if __name__ == '__main__':
    raise SystemExit(main())
