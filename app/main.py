"""FastAPI-based entry point for the voice-controlled IR system.

Run with: python -m app.main
Or: uvicorn app.main:app --host 0.0.0.0 --port 35789

Features over original:
- Async I/O via Uvicorn ASGI server
- Auto-generated API docs at /docs
- Native WebSocket support (audio streaming + log monitoring)
- Silero VAD integrated in audio pipeline
- Thread-safe model management with locks
"""
import queue
import asyncio
import concurrent.futures
import datetime as _dt
import logging
import logging.handlers
import os
import sys
import warnings
# Desktop installations may have read-only application files. Resolve relative
# runtime data before importing/constructing any managers.
_DESKTOP_RUNTIME = os.environ.get("HONGWAI_DESKTOP_DATA_DIR")
if _DESKTOP_RUNTIME:
    from scripts.import_models_pack import safe_install_path
    _DESKTOP_RUNTIME = str(safe_install_path(_DESKTOP_RUNTIME))
    os.makedirs(_DESKTOP_RUNTIME, exist_ok=True)
    os.chdir(_DESKTOP_RUNTIME)
from app.control import (
    RuntimeMode, resolve_runtime_mode, RemoteDirectorClient,
    RemotePresentationProxy, RemoteIRAuthorizer,
)

# Resolve once before manager construction. Environment edits cannot switch owners.
RUNTIME_MODE = resolve_runtime_mode(os.environ.get("HONGWAI_MODE"))

# Suppress torchaudio warnings
warnings.filterwarnings("ignore", message=".*torchaudio._backend.list_audio_backends.*")
warnings.filterwarnings("ignore", category=UserWarning, module="torchaudio")

# Offline mode
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'

# Ensure ONNX Runtime can find cuDNN from PyTorch's bundled libs
try:
    import torch
    _torch_lib = os.path.join(os.path.dirname(torch.__file__), 'lib')
    if os.path.isdir(_torch_lib):
        os.environ['PATH'] = _torch_lib + os.pathsep + os.environ.get('PATH', '')
except ImportError:
    pass

import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from app.control_access import AccessPolicy, ControlAccessMiddleware
from app.config import CONTROL_ALLOWED_ORIGINS

from app.config import DATA_DIRS, HTTP_HOST, HTTP_PORT, MANUAL_HTTP_PORT, DOMAIN_HTTP_PORT, ASR_MAX_WORKERS, PRELOAD_MODELS
from app.managers.serial_manager import SerialManager
from app.managers.user_manager import UserManager
from app.managers.prompt_manager import PromptManager
from app.managers.ir_code_manager import IRCodeManager
from app.managers.voiceprint_manager import VoiceprintManager
from app.managers.listen_manager import ListenManager
from app.managers.ppt_manager import PPTManager
from app.managers.presentation_manager import PresentationManager
from app.managers.html_ppt_manager import HtmlPptManager
from app.managers.presentation_router import PresentationRouter
from app.control import ControlAuthority
from app.api.routes import router, set_managers, ws_manager, _ensure_log_broadcaster


# --- Colored logging formatter ---
class ColoredFormatter(logging.Formatter):
    """Custom formatter with colors for console output."""

    # ANSI color codes
    COLORS = {
        'DEBUG': '\033[36m',      # Cyan
        'INFO': '\033[0m',        # Default/White
        'WARNING': '\033[33m',    # Yellow
        'ERROR': '\033[31m',      # Red
        'CRITICAL': '\033[35m',   # Magenta
    }
    RESET = '\033[0m'

    def __init__(self, fmt=None, datefmt=None, use_colors=True):
        super().__init__(fmt, datefmt)
        # Enable colors for PyCharm, VS Code, and standard terminals
        # Check for common IDE/terminal indicators
        self.use_colors = use_colors and (
            sys.stderr.isatty() or  # Standard terminal
            os.environ.get('PYCHARM_HOSTED') == '1' or  # PyCharm
            os.environ.get('TERM_PROGRAM') == 'vscode' or  # VS Code
            os.environ.get('WT_SESSION') or  # Windows Terminal
            'ANSICON' in os.environ  # ANSICON for Windows
        )

    def format(self, record):
        if self.use_colors:
            saved_levelname = record.levelname
            saved_msg = record.msg
            color = self.COLORS.get(record.levelname, '')
            if color:
                record.levelname = f"{color}{record.levelname}{self.RESET}"
                record.msg = f"{color}{record.msg}{self.RESET}"
            result = super().format(record)
            record.levelname = saved_levelname
            record.msg = saved_msg
            return result
        return super().format(record)


# Setup colored logging
console_handler = logging.StreamHandler(sys.stderr)
console_handler.setFormatter(
    ColoredFormatter('%(asctime)s - %(levelname)s - %(name)s - %(message)s',
                     datefmt='%H:%M:%S')
)

logging.basicConfig(
    level=logging.INFO,
    handlers=[console_handler]
)
logger = logging.getLogger(__name__)

# --- Manager initialization ---
serial_manager = SerialManager()
user_manager = UserManager()
prompt_manager = PromptManager()
ir_code_manager = IRCodeManager(serial_manager)
voiceprint_manager = VoiceprintManager(user_manager)
presentation_manager = PresentationManager()
from app.control.speaker_tracker import SpeakerTracker
from app.control.speaker_video import SpeakerVideoController

director_client = None
remote_ir_authorizer = None
if RUNTIME_MODE == RuntimeMode.STANDALONE:
    ppt_manager = PPTManager()
    html_ppt_manager = HtmlPptManager()
    control_authority = ControlAuthority(armed=False)
    presentation_router = PresentationRouter(ppt_manager, html_ppt_manager, authority=control_authority)
else:
    ppt_manager = html_ppt_manager = control_authority = None
    director_client = RemoteDirectorClient(
        os.environ.get('HONGWAI_DIRECTOR_URL', 'http://127.0.0.1:35890'),
        os.environ.get('HONGWAI_RECOGNITION_TOKEN'))
    presentation_router = RemotePresentationProxy(director_client)
    remote_ir_authorizer = RemoteIRAuthorizer(director_client)
presentation_manager.set_managers(ppt_manager, html_ppt_manager)
presentation_manager._presentation_router = presentation_router
listen_manager = ListenManager(user_manager, voiceprint_manager,
                                serial_manager, ir_code_manager, ppt_manager,
                                presentation_manager, html_ppt_manager)

listen_manager.set_managers(user_manager, voiceprint_manager,
                             serial_manager, ir_code_manager, ppt_manager,
                             presentation_manager, html_ppt_manager)

listen_manager._presentation_router = presentation_router
listen_manager._control_authority = control_authority
listen_manager._remote_ir_authorizer = remote_ir_authorizer

speaker_tracker = SpeakerTracker(max_evidence_age_s=5.0, allow_pinned_track=True, pinned_confirm_hits=1)
speaker_video_controller = SpeakerVideoController(
    director_client=director_client if RUNTIME_MODE == RuntimeMode.STACK else None)
listen_manager.set_speaker_tracker(speaker_tracker, on_decision=None)
listen_manager.set_speaker_video_controller(speaker_video_controller)

# Note: set_managers will be called in lifespan to ensure correct instance


# --- Log forwarding to WebSocket ---
# 队列权威定义在 app.api.routes(单例模块); 这里仅引用,
# 避免 `python -m app.main` 双重模块加载时产生两个不同的队列
from app.api.routes import _log_queue

_ws_log_handler = None  # lifespan 安装的日志转发器, 关闭时需移除
_manual_server = None   # 手动保底控制台(第二端口)的 uvicorn.Server, lifespan 启动/停止
_manual_task = None
_portal_server = None   # hosts 域名入口(DOMAIN_HTTP_PORT, 通常 80)的 uvicorn.Server
_portal_task = None


class WSLogHandler(logging.Handler):
    """Forward logs to WebSocket clients via thread-safe queue.

    文本日志只在日志监控页在线(routes.logs_wanted)时转发与累积——
    平时跳过, 省去队列打满/历史累积的开销; JSON 推送(转录/发射日志)
    不经此处, 由 _ws_push 直接入队, 主控制台不受影响。"""
    def emit(self, record):
        try:
            from app.api.routes import _log_history, logs_wanted
            if not logs_wanted():
                return
            msg = self.format(record)
            _log_history.append(msg)
            try:
                _log_queue.put_nowait(msg)
            except queue.Full:
                pass
        except Exception:
            pass  # Silently ignore to avoid recursive logging


# --- Static files ---
BASE_PATH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(BASE_PATH, "static")
TEMPLATES_DIR = os.path.join(BASE_PATH, "templates")


# --- Run log file: logs/<startup-time>.log ---
LOGS_DIR = os.path.join(_DESKTOP_RUNTIME or BASE_PATH, "logs")
os.makedirs(LOGS_DIR, exist_ok=True)
RUN_LOG_PATH = os.path.join(
    LOGS_DIR, _dt.datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + ".log")

_file_handler = logging.handlers.RotatingFileHandler(
    RUN_LOG_PATH, encoding="utf-8", maxBytes=10 * 1024 * 1024, backupCount=3)
_file_handler.setFormatter(logging.Formatter(
    "%(asctime)s - %(levelname)s - %(name)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"))
logging.getLogger().addHandler(_file_handler)
# Line-buffered mirror handle for print() output (startup banner)
_run_log_file = open(RUN_LOG_PATH, "a", encoding="utf-8", buffering=1)


class _StdoutTee:
    """Mirror print() output (startup banner etc.) into the run log file."""

    def __init__(self, original):
        self._original = original

    def write(self, s):
        self._original.write(s)
        try:
            _run_log_file.write(s)
        except Exception:
            pass
        return len(s)

    def flush(self):
        self._original.flush()
        try:
            _run_log_file.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._original, name)


sys.stdout = _StdoutTee(sys.stdout)
logger.info(f"Run log: {RUN_LOG_PATH}")


@asynccontextmanager
async def lifespan(app):
    """Application lifespan: startup and shutdown."""
    control_access.initialize(os.environ.get("HONGWAI_CONTROL_TOKEN"))
    global _manual_server, _manual_task, _portal_server, _portal_task
    # --- Startup ---
    # Install WebSocket log handler first to capture all startup logs
    global _ws_log_handler
    _ws_log_handler = WSLogHandler()
    _ws_log_handler.setFormatter(logging.Formatter(
        '%(asctime)s - %(levelname)s - %(name)s - %(message)s', datefmt='%H:%M:%S'))
    logging.getLogger().addHandler(_ws_log_handler)
    ws_handler = _ws_log_handler  # 兼容下方既有引用
    logger.info("WebSocket log handler installed")

    # Register managers first to ensure correct instances
    set_managers(serial_manager, user_manager, prompt_manager, ir_code_manager,
                 voiceprint_manager, listen_manager, ppt_manager, presentation_manager,
                 html_ppt_manager, presentation_router, control_authority=control_authority,
                 runtime_mode=RUNTIME_MODE, speaker_tracker=speaker_tracker,
                 speaker_video=speaker_video_controller)

    # 启动即开日志广播器: 不必等首个 /ws/logs 客户端, 也避免懒启动时的积压回放
    await _ensure_log_broadcaster()

    for d in DATA_DIRS:
        os.makedirs(os.path.join(_DESKTOP_RUNTIME or BASE_PATH, d), exist_ok=True)

    # 清理历史运行日志（保留最近 LOG_RETENTION_COUNT 个）
    try:
        import glob as _glob
        from app.config import LOG_RETENTION_COUNT
        old_logs = sorted(_glob.glob(os.path.join(LOGS_DIR, '20*.log')))
        for old_log in old_logs[:-LOG_RETENTION_COUNT]:
            try:
                os.remove(old_log)
            except OSError:
                pass
    except Exception:
        pass

    from app import storage
    storage.init_db()
    storage.migrate_from_json()
    print("SQLite database ready", flush=True)

    if PRELOAD_MODELS:
        print("\n=== Pre-loading models (FastAPI) ===")
        print(f"VoiceprintManager id: {id(voiceprint_manager)}", flush=True)
        print("Loading voiceprint model...", flush=True)
        try:
            voiceprint_manager.load_model()
            vp_ok = voiceprint_manager.loaded
            print(f"  VP result: eres2netv2={voiceprint_manager.eres2netv2_model is not None}, campplus={voiceprint_manager.campplus_model is not None}, wespeaker={voiceprint_manager.wespeaker_model is not None}, device={voiceprint_manager.device}", flush=True)
            if vp_ok:
                print(f"  [OK] Voiceprint loaded (device: {voiceprint_manager.device})", flush=True)
            else:
                print("  [FAIL] Voiceprint model failed to load", flush=True)
                logger.error("Voiceprint model failed to load")
        except Exception as e:
            print(f"  [ERROR] Error loading voiceprint model: {e}", flush=True)
            import traceback; traceback.print_exc()

        print("Loading SenseVoice ASR model...", flush=True)
        try:
            listen_manager.load_asr_model()
            asr_ok = listen_manager._model_loaded.get("sensevoice", False)
            print(f"  ASR result: sensevoice={asr_ok}, engine={listen_manager._asr.asr_model is not None}", flush=True)
            if asr_ok:
                print("  [OK] SenseVoice loaded", flush=True)
            else:
                print("  [FAIL] SenseVoice failed to load", flush=True)
        except Exception as e:
            print(f"  [ERROR] Error loading ASR model: {e}", flush=True)
            import traceback; traceback.print_exc()

        # Clear GPU status cache after models are loaded
        from app.api.routes import invalidate_cache
        invalidate_cache('get_gpu_status', 'get_voiceprint_models')
        logger.info("Model loading complete, GPU status cache cleared")

        # Warmup: run dummy inference through executor threads so CUDA/ONNX
        # per-thread initialization happens at startup, not on first request
        print("Warming up models...", flush=True)
        import torch
        import numpy as np
        from app.config import TARGET_SAMPLE_RATE

        def warmup_task():
            t0 = time.perf_counter()
            dummy = torch.randn(1, TARGET_SAMPLE_RATE)
            if voiceprint_manager.campplus_model is not None:
                voiceprint_manager._get_embedding_from_waveform(dummy)
            if listen_manager._asr.asr_model and listen_manager._asr.asr_frontend:
                dummy_np = np.random.randn(TARGET_SAMPLE_RATE).astype(np.float32) * 0.01
                listen_manager._transcribe(None, waveform=dummy_np)
            return (time.perf_counter() - t0) * 1000

        import time
        # Submit both warmups BEFORE waiting: ThreadPoolExecutor reuses idle
        # threads, so sequential submit-then-wait would warm the same thread twice
        # and leave the second executor thread cold.
        # 预热全部 worker 线程: 重叠语句/多任务并发时不会踩到冷线程的
        # CUDA/ONNX 逐线程初始化 (单次数百 ms, 正好落在延迟敏感的那句上)
        warmup_futures = [listen_manager._executor.submit(warmup_task)
                          for _ in range(ASR_MAX_WORKERS)]
        for thread_index, future in enumerate(warmup_futures):
            try:
                ms = future.result(timeout=30)
                print(f"  Executor warmup (thread {thread_index}): {ms:.0f}ms", flush=True)
            except Exception as e:
                future.cancel()
                print(f"  Executor warmup (thread {thread_index}) failed: {e}", flush=True)
                logger.warning(f"Executor warmup failed on thread {thread_index}: {e}")

        # Warmup Silero VAD (lazy-loaded in app.vad, would cause ~1s delay on first audio)
        print("Warming up Silero VAD...", flush=True)
        try:
            from app.vad import is_speech
            t0 = time.perf_counter()
            vad_dummy = np.random.randn(TARGET_SAMPLE_RATE).astype(np.float32) * 0.01
            is_speech(vad_dummy, sample_rate=TARGET_SAMPLE_RATE)
            print(f"  VAD warmup: {(time.perf_counter()-t0)*1000:.0f}ms", flush=True)
        except Exception as e:
            print(f"  VAD warmup failed: {e}", flush=True)

        # Preload voiceprint embeddings cache
        try:
            users = user_manager.get_users()
            if users:
                import time as _t
                t0 = _t.perf_counter()
                for u in users:
                    voiceprint_manager._get_cached_embedding(u)
                print(f"  Preloaded {len(users)} voiceprint embeddings: {(_t.perf_counter()-t0)*1000:.0f}ms", flush=True)
        except Exception as e:
            print(f"  Voiceprint cache preload failed: {e}", flush=True)

        print("=====================================\n")

    else:
        logger.info("Startup model loading and inference warmup disabled")

    # --- 手动保底控制台: 第二端口轻量应用 (复用同一 router 与管理器单例;
    #     manual_app 无 lifespan, 模型只在主服务加载一次) ---
    if _is_port_available(MANUAL_HTTP_PORT):
        manual_config = uvicorn.Config(
            manual_app, host=HTTP_HOST, port=MANUAL_HTTP_PORT,
            access_log=False, log_level="warning")
        _manual_server = uvicorn.Server(manual_config)
        _manual_task = asyncio.create_task(_manual_server.serve())
        logger.info(f"Manual console listening on :{MANUAL_HTTP_PORT}")
    else:
        logger.warning(
            f"Manual console port {MANUAL_HTTP_PORT} in use — "
            f"manual page still available at /manual.html on the main port")

    # --- hosts 域名入口: 同一主应用在 DOMAIN_HTTP_PORT(通常 80) 二次监听 ---
    # lifespan="off" 避免二次跑模型加载; 裸域名(http://域名/)直达主界面,
    # /sd 为手动保底页。hosts 只映射域名→IP, 映射不了端口, 故必须占用 80。
    if DOMAIN_HTTP_PORT and _is_port_available(DOMAIN_HTTP_PORT):
        portal_config = uvicorn.Config(
            app, host=HTTP_HOST, port=DOMAIN_HTTP_PORT,
            access_log=False, log_level="warning", lifespan="off",
            ws_max_size=10 * 1024 * 1024)
        _portal_server = uvicorn.Server(portal_config)
        _portal_task = asyncio.create_task(_portal_server.serve())
        logger.info(f"Domain portal listening on :{DOMAIN_HTTP_PORT} "
                    f"(http://<your-hosts-domain>/ and /sd)")
    elif DOMAIN_HTTP_PORT:
        logger.warning(
            f"Domain portal port {DOMAIN_HTTP_PORT} in use — "
            f"use http://localhost:{HTTP_PORT} instead")

    # 模型加载/端口装配全部就绪后才放行 ppt-watch 联动:
    # 防止看门狗在启动期抢跑自动录音, 与 lifespan 的模型加载抢 GPU
    try:
        listen_manager._ppt_watch_enabled.set()
    except Exception:
        pass

    yield  # Application runs here

    # --- Shutdown ---
    logger.info("Shutting down server...")

    # 先关 ppt-watch 门控: 防止关闭路径上看门狗又把监听/演示拉起来
    try:
        listen_manager._ppt_watch_enabled.clear()
    except Exception:
        pass

    # 先停附加端口 (与主服务共用事件循环, should_exit 让 serve 协程自然退出)
    for server, task in ((_portal_server, _portal_task), (_manual_server, _manual_task)):
        if server is not None:
            server.should_exit = True
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=3)
            except Exception:
                pass

    # Cancel log broadcaster task
    try:
        from app.api import routes as _routes
        if _routes._broadcast_task is not None and not _routes._broadcast_task.done():
            _routes._broadcast_task.cancel()
    except Exception:
        pass

    # Stop server-side microphone capture before tearing down executor
    try:
        listen_manager.stop_server_listen()
    except Exception as e:
        logger.warning(f"stop_server_listen error during shutdown: {e}")

    try:
        listen_manager._executor.shutdown(wait=False)
        # 有界等待: 个别 ONNX/CUDA 任务僵死时不能把 Ctrl+C 关闭路径永久挂住
        concurrent.futures.wait(
            [f for f in getattr(listen_manager._executor, "_pending_work_items", {}).values()]
            if hasattr(listen_manager._executor, "_pending_work_items") else [],
            timeout=10)
    except Exception as e:
        logger.warning(f"Executor shutdown error: {e}")
    serial_manager.unbind()

    # Close all database connections
    from app import storage
    storage.close_all_connections()

    logger.info("Server shutdown complete.")

    # L4: 移除 WSLogHandler, lifespan 重入(测试场景)时不再叠加
    if _ws_log_handler is not None:
        try:
            logging.getLogger().removeHandler(_ws_log_handler)
        except Exception:
            pass

    # Close the run log file and restore stdout (after the final log line)
    try:
        if isinstance(sys.stdout, _StdoutTee):
            sys.stdout = sys.stdout._original
        logging.getLogger().removeHandler(_file_handler)
        _file_handler.close()
        _run_log_file.close()
    except Exception:
        pass


control_access = AccessPolicy(CONTROL_ALLOWED_ORIGINS)
from app.control.director_operator_proxy import DirectorOperatorProxy
from app.api.director_routes import router as director_operator_router

control_access.mode = RUNTIME_MODE.value
director_operator_proxy = None
if RUNTIME_MODE == RuntimeMode.STACK:
    director_operator_proxy = DirectorOperatorProxy(
        os.environ.get('HONGWAI_DIRECTOR_URL', 'http://127.0.0.1:35890'), control_access)
    control_access.director_proxy = director_operator_proxy

app = FastAPI(title="语音控制红外发射系统", version="2.0.0",
              description="Voice-controlled infrared emission system with FastAPI backend",
              lifespan=lifespan)
# 手动保底页允许把 API 指到其它端口/机器(外部设置), 跨源 fetch 需要 CORS
app.add_middleware(CORSMiddleware, allow_origins=CONTROL_ALLOWED_ORIGINS,
                   allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
                   allow_headers=["Content-Type", "Authorization"], allow_credentials=True)


app.add_middleware(ControlAccessMiddleware, policy=control_access)


def _studio_html():
    path = os.path.join(TEMPLATES_DIR, "index.html")
    with open(path, encoding='utf-8') as page, open(
        os.path.join(TEMPLATES_DIR, 'hotkeys.html'), encoding='utf-8'
    ) as hotkeys:
        return page.read().replace('<!-- studio-hotkeys -->', hotkeys.read())


@app.get("/")
async def serve_index():
    return HTMLResponse(await asyncio.to_thread(_studio_html), headers={'Cache-Control': 'no-store'})


@app.get("/gpu_debug.html")
async def serve_gpu_debug():
    path = os.path.join(TEMPLATES_DIR, "gpu_debug.html")
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(404, "Not found")


@app.get("/log_monitor.html")
async def serve_log_monitor():
    path = os.path.join(TEMPLATES_DIR, "log_monitor.html")
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(404, "Not found")


@app.get("/html_test.html")
async def serve_html_test():
    path = os.path.join(TEMPLATES_DIR, "html_test.html")
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(404, "Not found")


@app.get("/console.html")
async def serve_console():
    """导播/提词器副屏: 演示模式的现场可观测 + 快捷控制。"""
    path = os.path.join(TEMPLATES_DIR, "console.html")
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(404, "Not found")


@app.get("/sd")
@app.get("/manual.html")
async def serve_manual():
    """手动保底控制台 (/sd 为 hosts 域名入口的短路径; manual.html 兼容旧地址)。

    页面内 API 全部按同源绝对路径 (/api/...) 调用, 主应用含同一 router,
    故无需 35788 端口也能完整工作。"""
    path = os.path.join(TEMPLATES_DIR, "manual.html")
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(404, "Not found")


@app.get("/selfcheck.html")
async def serve_selfcheck():
    """自检控制台: 红外发射 / 麦克风音量 / ASR+声纹 逐项自检。"""
    path = os.path.join(TEMPLATES_DIR, "selfcheck.html")
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(404, "Not found")


# --- API routes ---
app.include_router(router)
app.state.control_access = control_access
app.include_router(director_operator_router)


# --- HTTP request logging middleware ---
from starlette.requests import Request
from starlette.responses import Response

# 前端高频轮询端点 —— 正常 200 时不打 INFO：这些请求每秒多次，
# 会刷屏控制台并把 /ws/logs 的日志历史（上限 200 条）全部冲掉
_POLLING_PATHS = {
    '/api/server_volume', '/api/logs', '/api/get_transcript',
    '/api/get_emit_logs', '/api/gpu_status', '/api/listening_status',
    '/api/ppt_status', '/api/presentation/status',
    '/api/presentation/rehearsal/status',
}


@app.middleware("http")
async def log_requests(request: Request, call_next):
    response: Response = await call_next(request)
    path = request.url.path
    if path.startswith(('/static', '/docs', '/openapi', '/redoc', '/favicon')):
        return response
    msg = f"{request.method} {path} -> {response.status_code}"
    # 轮询端点只有出错（>=400）才值得 INFO，正常静默
    if request.method == 'GET' and path in _POLLING_PATHS and response.status_code < 400:
        logger.debug(msg)
    else:
        logger.info(msg)
    return response


# --- Static files mount (MUST be after all routes) ---
if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# --- 手动保底控制台应用 (第二端口, config.MANUAL_HTTP_PORT=35788) ---
# 35788 轻量入口: 导航页(/) → 手动保底控制台 / 自检控制台。
# 复用同一个 router 与管理器单例 (发射红外/用麦克风必须共享硬件单例);
# 刻意不带 lifespan, 避免第二端口启动时重复跑模型加载/预热。
# 页面本身自包含(内联 CSS/JS), 不依赖前端构建链。
manual_app = FastAPI(
    title="语音控制红外发射系统 — 轻量入口", version="2.0.1",
    description="Voice-loss fallback: manual IR emission, self-check & PPT control")
manual_app.add_middleware(CORSMiddleware, allow_origins=CONTROL_ALLOWED_ORIGINS,
                          allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
                          allow_headers=["Content-Type", "Authorization"], allow_credentials=True)


manual_app.add_middleware(ControlAccessMiddleware, policy=control_access)


@manual_app.get("/")
async def manual_index():
    """35788 入口导航页: 手动控制台 / 自检控制台 / 主控台跳转。"""
    path = os.path.join(TEMPLATES_DIR, "portal.html")
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(404, "Not found")


@manual_app.get("/manual.html")
async def manual_page():
    path = os.path.join(TEMPLATES_DIR, "manual.html")
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(404, "Not found")


@manual_app.get("/selfcheck.html")
async def selfcheck_page():
    path = os.path.join(TEMPLATES_DIR, "selfcheck.html")
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(404, "Not found")


manual_app.include_router(router)
manual_app.state.control_access = control_access
manual_app.include_router(director_operator_router)
if os.path.exists(STATIC_DIR):
    manual_app.mount("/static", StaticFiles(directory=STATIC_DIR), name="manual_static")


def _find_free_port(start=8000, end=8099):
    """Find a free port in the given range. 全占用返回 None (调用方显式报错退出)。"""
    import socket
    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind((HTTP_HOST, port))
                return port
            except OSError:
                continue
    return None


def _is_port_available(port):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((HTTP_HOST, port))
            return True
        except OSError:
            return False


def main():
    """Run the server."""
    os.chdir(_DESKTOP_RUNTIME or BASE_PATH)

    port = HTTP_PORT
    if not _is_port_available(port):
        old_port = port
        port = _find_free_port()
        if port is None:
            print("  ERROR: 主端口与 8000-8099 回落区间全部被占用，无法启动。"
                  "请释放端口或设置 HTTP_PORT 后重试。", flush=True)
            raise SystemExit(1)
        print(f"  Port {old_port} is in use, using {port}")

    import socket
    local_ip = "127.0.0.1"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass

    print(f"\n  Server running at:")
    print(f"    http://localhost:{port}")
    print(f"    http://{local_ip}:{port}")
    if _is_port_available(MANUAL_HTTP_PORT):
        print(f"  Manual console (fallback) at:")
        print(f"    http://localhost:{MANUAL_HTTP_PORT}")
        print(f"    http://{local_ip}:{MANUAL_HTTP_PORT}\n")
    else:
        print(f"  Manual console: port {MANUAL_HTTP_PORT} busy, "
              f"fallback to http://localhost:{port}/manual.html\n")
    if DOMAIN_HTTP_PORT and _is_port_available(DOMAIN_HTTP_PORT):
        print(f"  Domain portal (hosts entry) at:")
        print(f"    http://<你的hosts域名>/          → 主界面")
        print(f"    http://<你的hosts域名>/sd        → 手动保底控制台\n")

    uvicorn.run(
        app,
        host=HTTP_HOST,
        port=port,
        # 请求访问日志由下方 log_requests 中间件统一记录（进 /ws/logs 监控页），
        # uvicorn 自带的 access log 会与之重复，每请求打两行
        access_log=False,
        log_level="info",
        ws_max_size=10 * 1024 * 1024,
    )


if __name__ == "__main__":
    main()
