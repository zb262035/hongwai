"""FastAPI routes for the voice-controlled IR system.

All API endpoints from the original web_app.py IRControlHandler,
rewritten as FastAPI routes with Pydantic validation.
"""
from app.audio_tracks import run_on_portaudio_thread
import asyncio
import logging
import subprocess
import platform
import time
import functools
import json

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field, StrictBool
from typing import List, Optional
from app.control import ControlTarget, RuntimeMode

from app.config import (
    MAX_PROCESS_AUDIO_BASE64_CHARS,
    MAX_VOICEPRINT_SAMPLE_BASE64_CHARS,
    MAX_VOICEPRINT_SAMPLES,
    MAX_LOG_ENTRIES,
)


# --- Simple in-memory cache for GET endpoints ---
_cache = {}
_cache_lock = asyncio.Lock()

def cached(ttl: float = 2.0):
    """Cache decorator for async functions. TTL in seconds.

    Lock only guards the dict read/write, NOT the underlying call — otherwise
    every cached GET serializes behind every other cached GET (different
    functions share the same lock).
    """
    def decorator(func):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            key = func.__name__
            async with _cache_lock:
                if key in _cache:
                    data, ts = _cache[key]
                    if time.time() - ts < ttl:
                        return data
            result = await func(*args, **kwargs)
            async with _cache_lock:
                _cache[key] = (result, time.time())
            return result
        return wrapper
    return decorator


def invalidate_cache(*names):
    """Invalidate specific cache entries."""
    for n in names:
        _cache.pop(n, None)

logger = logging.getLogger(__name__)

router = APIRouter()

# --- Pydantic models for request validation ---

class PortRequest(BaseModel):
    port: str

class UserRequest(BaseModel):
    username: str

class PromptRequest(BaseModel):
    username: str
    prompt: str

class IRCodeRequest(BaseModel):
    username: str
    prompt: str
    ir_code: str = Field(max_length=1024)

class TestIRRequest(BaseModel):
    ir_code: str = Field(max_length=1024)

class VoiceprintRegisterRequest(BaseModel):
    username: str
    audio_samples: List[str] = Field(min_length=1, max_length=MAX_VOICEPRINT_SAMPLES)

class VoiceprintDeleteRequest(BaseModel):
    username: str
    model_id: Optional[str] = None  # None = 删除该用户所有模型的声纹

class AudioProcessRequest(BaseModel):
    audio: str = Field(min_length=1, max_length=MAX_PROCESS_AUDIO_BASE64_CHARS)
    track_id: Optional[str] = None

class ThresholdRequest(BaseModel):
    value: int

class ModelRequest(BaseModel):
    model_id: str

class IdentifyRequest(BaseModel):
    audio: str = Field(min_length=1, max_length=MAX_PROCESS_AUDIO_BASE64_CHARS)

class AudioDeviceRequest(BaseModel):
    device_index: Optional[int] = None  # None = 系统默认设备

class PPTBindingRequest(BaseModel):
    model_config = {"populate_by_name": True}
    username: str
    prompt: str
    page_number: int = Field(alias="page", ge=1, le=9999)
    click: int = Field(default=0, ge=0, le=99)  # 动画步数, 0=到页即止

class PresentationScriptRequest(BaseModel):
    username: str
    segments: List[dict] = Field(min_length=1, max_length=200)

class PresentationBulkScriptRequest(BaseModel):
    """全部视图批量保存: 每行自带 username(角色)。"""
    segments: List[dict] = Field(min_length=1, max_length=500)

class PresentationPositionRequest(BaseModel):
    username: Optional[str] = None
    position: int = 0
    window: Optional[int] = None  # 进度窗口页数, 0=不限制
    forward_only: Optional[bool] = None  # True=跟随前进(进度永不回退)
    dry_run: Optional[bool] = None  # True=排练评分模式(匹配记分, 不实际跳转)
    max_step: Optional[int] = None  # 每次语音跳页最多向后 N 页 (1=逐页跟进, 0=不限制)

class PresentationRehearsalRequest(BaseModel):
    username: Optional[str] = None

class PresentationVoiceFollowRequest(BaseModel):
    paused: bool

class PPTDeleteRequest(BaseModel):
    username: str
    prompt: str

class DeletePromptRequest(BaseModel):
    username: str
    prompt: str

# Manager references (set by main.py)
_managers = {}

# Log history for WebSocket log monitor
from collections import deque
import queue as _queue_mod
_log_history = deque(maxlen=MAX_LOG_ENTRIES)
# 权威日志队列: 必须定义在本模块(单例)。`python -m app.main` 会把 app.main
# 加载为两份(__main__ + app.main), 若队列定义在那里, WSLogHandler 写入的
# 队列与广播器读取的队列不是同一个对象——普通日志行将永远无法广播。
from app.config import LOG_QUEUE_MAXSIZE
_log_queue = _queue_mod.Queue(maxsize=LOG_QUEUE_MAXSIZE)


def set_managers(serial_mgr, user_mgr, prompt_mgr, ir_code_mgr,
                 voiceprint_mgr, listen_mgr, ppt_mgr, presentation_mgr=None,
                 html_ppt_mgr=None, presentation_router=None, control_authority=None,
                 runtime_mode=None, speaker_tracker=None, speaker_video=None):
    logger.debug(f"set_managers called: voiceprint_mgr id={id(voiceprint_mgr)}")
    _managers['serial'] = serial_mgr
    _managers['user'] = user_mgr
    _managers['prompt'] = prompt_mgr
    _managers['ir_code'] = ir_code_mgr
    _managers['voiceprint'] = voiceprint_mgr
    _managers['listen'] = listen_mgr
    _managers['ppt'] = ppt_mgr
    _managers['speaker_tracker'] = speaker_tracker
    _managers['speaker_video'] = speaker_video
    _managers['runtime_mode'] = runtime_mode
    if control_authority is not None:
        _managers['control_authority'] = control_authority
    else:
        _managers.pop('control_authority', None)
    if presentation_router is not None:
        _managers['presentation_router'] = presentation_router
    if presentation_mgr is not None:
        _managers['presentation'] = presentation_mgr
    if html_ppt_mgr is not None:
        _managers['html_ppt'] = html_ppt_mgr
    else:
        _managers.pop('html_ppt', None)


# --- GET endpoints ---

def _require_standalone():
    if _managers.get('runtime_mode') == RuntimeMode.STACK:
        raise HTTPException(503, "Stack mode active: use Director for manual/control/presentation operations")

def _control_authority():
    authority = _managers.get('control_authority')
    if authority is None:
        raise HTTPException(503, 'Control authority not initialized')
    return authority


class ControlReasonRequest(BaseModel):
    reason: str = ''


class ControlTargetRequest(ControlReasonRequest):
    target: ControlTarget
    actor: str = 'operator'


@router.get('/api/control/status')
async def control_status():
    _require_standalone()
    return _control_authority().snapshot()


@router.post('/api/control/arm')
async def control_arm(req: Optional[ControlReasonRequest] = None):
    _require_standalone()
    result = _control_authority().arm(req.reason if req else '')
    invalidate_cache('get_ppt_status', 'presentation_status')
    return result


@router.post('/api/control/disarm')
async def control_disarm(req: Optional[ControlReasonRequest] = None):
    _require_standalone()
    result = _control_authority().disarm(req.reason if req else '')
    invalidate_cache('get_ppt_status', 'presentation_status')
    return result


@router.post('/api/control/lock')
async def control_lock(req: ControlTargetRequest):
    _require_standalone()
    result = _control_authority().manual_lock(req.target, actor=req.actor, reason=req.reason)
    invalidate_cache('get_ppt_status', 'presentation_status')
    return result.to_dict()


@router.post('/api/control/resume')
async def control_resume(req: ControlTargetRequest):
    _require_standalone()
    result = _control_authority().resume_auto(req.target, actor=req.actor, reason=req.reason)
    invalidate_cache('get_ppt_status', 'presentation_status')
    return result.to_dict()

@router.get('/api/com_ports')
@cached(ttl=30)
async def get_com_ports():
    s = _managers['serial']
    ports = await asyncio.to_thread(s.list_ports, True)
    return {"ports": ports, "status": s.get_status()}

@router.get('/api/com_ports_all')
@cached(ttl=30)
async def get_com_ports_all():
    s = _managers['serial']
    ports = await asyncio.to_thread(s.list_ports_detailed)
    return {"ports": ports, "status": s.get_status()}

@router.get('/api/users')
@cached(ttl=2)
async def get_users():
    return {"users": _managers['user'].get_users()}

@router.get('/api/prompts/{username}')
async def get_prompts(username: str):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(username):
        raise HTTPException(400, "Invalid username")
    return {"prompts": _managers['prompt'].get_prompts(username)}

@router.get('/api/ir_codes/{username}')
async def get_ir_codes(username: str):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(username):
        raise HTTPException(400, "Invalid username")
    return {"ir_codes": _managers['ir_code'].get_codes(username)}

@router.get('/api/voiceprint_status/{username}')
async def get_voiceprint_status(username: str):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(username):
        raise HTTPException(400, "Invalid username")
    return {
        "status": _managers['voiceprint'].get_status(username),
        "registered_models": _managers['voiceprint'].get_registered_models(username),
    }

@router.get('/api/check_voiceprint_quality/{username}')
async def check_voiceprint_quality(username: str):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(username):
        raise HTTPException(400, "Invalid username")
    report, msg = _managers['voiceprint'].check_quality(username)
    if report:
        return {"status": "success", "report": report}
    raise HTTPException(404, msg)

@router.get('/api/listening_status')
async def get_listening_status():
    lm = _managers['listen']
    return {"is_listening": lm.is_listening,
            "is_server_listening": lm.server_listening}

@router.get('/api/logs')
async def get_logs(after: Optional[int] = None):
    """Get listen manager logs (real-time recognition logs).

    after=<seq>: 增量模式, 只返回 seq 大于 after 的条目 (最新在前, 截断 200),
    附 last_seq 供前端续传; 缺省全量 (最多 200 条)。"""
    if after is None:
        return {"logs": _managers['listen'].get_logs()}
    logs, last_seq = _managers['listen'].get_logs_after(after)
    return {"logs": logs, "last_seq": last_seq}

@router.get('/api/system_logs')
async def get_system_logs():
    """Get system logs for log monitor page"""
    return {"logs": list(_log_history)}

@router.get('/api/voiceprint_models')
async def get_voiceprint_models():
    vp = _managers['voiceprint']
    # 与 ASR 模型接口对齐：附带 loaded 状态，前端用于在选项后显示 ✓
    models = {mid: {**info, "loaded": vp._active_family == mid}
              for mid, info in vp.AVAILABLE_MODELS.items()}
    return {"models": models, "current_model": vp.current_model}

@router.get('/api/gpu_status')
@cached(ttl=5)
async def get_gpu_status():
    # import torch / CUDA 探测可能秒级阻塞(import 锁), 必须丢线程池
    def _probe():
        vp = _managers['voiceprint']
        lm = _managers['listen']
        try:
            import torch
            cuda_available = torch.cuda.is_available()
            cuda_device = torch.cuda.get_device_name(0) if cuda_available else None
        except Exception:
            cuda_available = False
            cuda_device = None
        return {
            "voiceprint_device": vp.device,
            "voiceprint_loaded": bool(vp.loaded),
            "asr_gpu": lm._gpu_available,
            "asr_loaded": any(lm._model_loaded.values()),
            "cuda_available": cuda_available,
            "cuda_device": cuda_device
        }
    return await asyncio.to_thread(_probe)

@router.get('/api/debug_vp')
async def debug_vp():
    """Debug endpoint to check voiceprint model state"""
    vp = _managers['voiceprint']
    return {
        "manager_id": id(vp),
        "eres2netv2_model_type": str(type(vp.eres2netv2_model)),
        "campplus_model_type": str(type(vp.campplus_model)),
        "wespeaker_model_type": str(type(vp.wespeaker_model)),
        "eres2netv2_is_none": vp.eres2netv2_model is None,
        "campplus_is_none": vp.campplus_model is None,
        "wespeaker_is_none": vp.wespeaker_model is None,
        "eres2netv2_bool": bool(vp.eres2netv2_model is not None),
        "campplus_bool": bool(vp.campplus_model is not None),
        "wespeaker_bool": bool(vp.wespeaker_model is not None),
        "loaded_check": bool(vp.loaded),
        "current_model": vp.current_model
    }

@router.get('/api/gpu_debug')
async def get_gpu_debug():
    # torch/onnxruntime 导入与设备探测可能秒级阻塞, 丢线程池
    return await asyncio.to_thread(_gpu_debug_payload)


def _gpu_debug_payload():
    try:
        import torch
    except Exception:
        torch = None
    vp = _managers['voiceprint']
    lm = _managers['listen']
    debug = {
        "system": {"platform": platform.system(), "python_version": platform.python_version()},
        "nvidia_gpu": None,
        "pytorch": {"installed": torch is not None, "cuda_available": torch.cuda.is_available() if torch else False},
        "onnxruntime": {"installed": False, "gpu_provider": "CPU"},
    }
    if torch and torch.cuda.is_available():
        debug["pytorch"]["cuda_version"] = torch.version.cuda
        debug["pytorch"]["device_name"] = torch.cuda.get_device_name(0)
    try:
        import onnxruntime as ort
        providers = ort.get_available_providers()
        gpu_prov = "CPU"
        if "CUDAExecutionProvider" in providers:
            gpu_prov = "CUDA"
        elif "DmlExecutionProvider" in providers:
            gpu_prov = "DirectML"
        elif "TensorrtExecutionProvider" in providers:
            gpu_prov = "TensorRT"
        debug["onnxruntime"] = {"installed": True, "version": ort.__version__,
                                 "available_providers": providers, "gpu_provider": gpu_prov}
    except ImportError:
        pass
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,memory.free,driver_version",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5
        )
        if r.returncode == 0:
            gpus = []
            for line in r.stdout.strip().split('\n'):
                parts = [p.strip() for p in line.split(',')]
                if len(parts) >= 5:
                    gpus.append({"name": parts[0], "memory_total_mb": int(parts[1]),
                                 "memory_used_mb": int(parts[2]), "memory_free_mb": int(parts[3]),
                                 "driver_version": parts[4]})
            debug["nvidia_gpu"] = gpus or None
    except Exception:
        pass
    # Model device bindings (expected by gpu_debug.html)
    gpu_info = lm._gpu_available
    asr_provider = gpu_info.get("onnx_provider_name", "CPU") if isinstance(gpu_info, dict) else "CPU"
    debug["models"] = {
        "asr": {
            "name": "SenseVoice (ONNX)",
            "loaded": lm._model_loaded.get("sensevoice", False),
            "device": "GPU" if (isinstance(gpu_info, dict) and gpu_info.get("onnx_gpu")) else "CPU",
            "provider": asr_provider,
        },
        "voiceprint": {
            "name": "ERes2NetV2 / CAM++ / WeSpeaker",
            "loaded": vp.loaded,
            "device": vp.device,
        },
    }
    return debug

@router.get('/api/asr_models')
@cached(ttl=10)
async def get_asr_models():
    lm = _managers['listen']
    available = lm.get_available_models()
    gpu_info = lm._gpu_available
    # Frontend expects ALL models with available/loaded/version/device flags
    models = {}
    for mid, info in lm.AVAILABLE_MODELS.items():
        models[mid] = {
            **info,
            "available": mid in available,
            "loaded": lm._model_loaded.get(mid, False),
            "version": info.get("version", ""),
            "device": "GPU (CUDA)" if (isinstance(gpu_info, dict) and gpu_info.get("onnx_gpu")) else "CPU",
        }
    return {"models": models, "current": {"model_id": lm.get_current_model()}}

@router.get('/api/get_vad_threshold')
async def get_vad_threshold():
    return {"vad_threshold": _managers['listen'].get_vad_threshold()}

@router.get('/api/get_mic_volume')
async def get_mic_volume():
    return {"mic_volume": _managers['listen'].get_mic_volume()}

@router.get('/api/get_similarity_threshold')
async def get_similarity_threshold():
    return {"similarity_threshold": _managers['listen'].get_similarity_threshold()}

@router.get('/api/get_fuzzy_match_threshold')
async def get_fuzzy_match_threshold():
    return {"fuzzy_match_threshold": _managers['listen'].get_fuzzy_match_threshold()}

@router.get('/api/get_transcript')
async def get_transcript():
    lm = _managers['listen']
    return {"transcript": lm.get_transcript(), "prompts": lm.get_all_prompts_for_highlight()}

@router.get('/api/get_emit_logs')
async def get_emit_logs():
    return {"emit_logs": _managers['listen'].get_emit_logs()}

@router.get('/api/get_all_prompts')
async def get_all_prompts():
    return {"prompts": _managers['listen'].get_all_prompts_for_highlight()}

@router.get('/api/binding_relations')
@cached(ttl=2)  # 前端 5s 级轮询; 三表 JOIN+逐行 json.loads 不必每次现算
async def get_binding_relations():
    from app import storage
    return {"relations": storage.get_binding_relations()}

@router.get('/api/all_ppt_bindings')
async def get_all_ppt_bindings():
    from app import storage
    return {"bindings": storage.get_all_ppt_bindings()}

@router.get('/api/ppt_bindings/{username}')
async def get_ppt_bindings(username: str):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(username):
        raise HTTPException(400, "Invalid username")
    from app import storage
    return {"bindings": storage.get_ppt_bindings(username)}

@router.get('/api/ppt_status')
@cached(ttl=1)  # COM 探测(GetActiveObject)每秒轮询, 1s 缓存减半开销; 手动跳页最多延迟 1s 可见
async def get_ppt_status():
    # COM 探测/ROT 枚举可能耗时几十~几百毫秒, 必须丢线程池, 不能阻塞事件循环
    # (主控台/导播台每 2s 轮询本接口)
    return await asyncio.to_thread(_managers['presentation_router'].get_status)


@router.get('/api/vad_params')
@cached(ttl=30)
async def get_vad_params():
    """浏览器通道 VAD 参数唯一来源 (app.js 启动时拉取覆盖本地默认)。"""
    from app.config import (BROWSER_VAD_SILENCE_MS, BROWSER_VAD_MIN_SPEECH_MS,
                            BROWSER_VAD_MAX_SPEECH_MS)
    return {'silence_ms': BROWSER_VAD_SILENCE_MS,
            'min_speech_ms': BROWSER_VAD_MIN_SPEECH_MS,
            'max_speech_ms': BROWSER_VAD_MAX_SPEECH_MS}


# --- POST endpoints ---

@router.post('/api/bind_com')
async def bind_com(req: PortRequest):
    invalidate_cache('get_com_ports', 'get_com_ports_all')
    success, msg = await asyncio.to_thread(_managers['serial'].bind, req.port)
    invalidate_cache('get_com_ports', 'get_com_ports_all')
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(500, msg)

@router.post('/api/unbind_com')
async def unbind_com():
    success, msg = await asyncio.to_thread(_managers['serial'].unbind)
    invalidate_cache('get_com_ports', 'get_com_ports_all')
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(500, msg)

@router.post('/api/add_user')
async def add_user(req: UserRequest):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    success, msg = _managers['user'].add_user(req.username)
    if success:
        invalidate_cache('get_users', 'get_binding_relations')
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)

@router.post('/api/delete_user')
async def delete_user(req: UserRequest):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    success, msg = _managers['user'].delete_user(req.username)
    if success:
        invalidate_cache('get_users', 'get_binding_relations')
        _managers['listen'].invalidate_prompt_cache(req.username)
        _managers['listen'].invalidate_highlight_cache()
        if _managers.get('ppt') is not None:
            _managers['ppt'].invalidate_cache(req.username)
        _managers['voiceprint'].invalidate_embedding_cache(req.username)
        return {"status": "success", "message": msg}
    raise HTTPException(404, msg)


class RenameUserRequest(BaseModel):
    username: str
    new_username: str


class ManuscriptEnhanceRequest(BaseModel):
    username: str
    audio: str  # 完整稿件录音 base64 (浏览器端已转 16kHz WAV)
    source_name: Optional[str] = None


@router.post('/api/rename_user')
async def rename_user(req: RenameUserRequest):
    """改用户名: 5 张表 + 声纹文件 + 训练样本目录 + 元数据一并迁移。"""
    from app.managers.user_manager import is_safe_username
    if (not is_safe_username(req.username)
            or not is_safe_username(req.new_username)):
        raise HTTPException(400, "Invalid username format")
    from app import storage
    success, msg = await asyncio.to_thread(
        storage.rename_user, req.username, req.new_username)
    if success:
        invalidate_cache('get_users', 'get_binding_relations')
        # 旧/新两个名字的缓存都要清 (旧名清残留, 新名防脏读)
        _managers['listen'].invalidate_prompt_cache(req.username)
        _managers['listen'].invalidate_prompt_cache(req.new_username)
        _managers['listen'].invalidate_highlight_cache()
        if _managers.get('ppt') is not None:
            _managers['ppt'].invalidate_cache(req.username)
        if _managers.get('ppt') is not None:
            _managers['ppt'].invalidate_cache(req.new_username)
        _managers['voiceprint'].invalidate_embedding_cache(req.username)
        _managers['voiceprint'].invalidate_embedding_cache(req.new_username)
        # 演示模式若绑定旧名, 台词查找已失效, 直接结束避免静默失灵
        if 'presentation' in _managers and _managers['presentation'].active:
            try:
                if _managers['presentation'].status().get('user') == req.username:
                    await asyncio.to_thread(_managers['presentation'].stop)
                    msg += "（演示模式已结束，请用新名字重新开启）"
            except Exception:
                pass
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)

@router.post('/api/add_prompt')
async def add_prompt(req: PromptRequest):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    success, msg = _managers['prompt'].add_prompt(req.username, req.prompt)
    if success:
        invalidate_cache('get_users', 'get_binding_relations')
        _managers['listen'].invalidate_prompt_cache(req.username)
        _managers['listen'].invalidate_highlight_cache()
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)


@router.post('/api/delete_prompt')
async def delete_prompt(req: DeletePromptRequest):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    success, msg = _managers['prompt'].delete_prompt(req.username, req.prompt)
    if success:
        invalidate_cache('get_users', 'get_binding_relations')
        _managers['listen'].invalidate_prompt_cache(req.username)
        _managers['listen'].invalidate_highlight_cache()
        if _managers.get('ppt') is not None:
            _managers['ppt'].invalidate_cache(req.username)
        return {"status": "success", "message": msg}
    raise HTTPException(404, msg)

@router.post('/api/bind_ir_code')
async def bind_ir_code(req: IRCodeRequest):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    # Validate hex format
    cleaned = req.ir_code.replace(" ", "").replace("0x", "").replace("0X", "")
    if not cleaned:
        raise HTTPException(400, "IR code cannot be empty")
    if not all(c in '0123456789abcdefABCDEF' for c in cleaned):
        raise HTTPException(400, "IR code contains invalid hex characters")
    if len(cleaned) % 2 != 0:
        raise HTTPException(400, "IR code must have an even number of hex digits")
    success, msg = _managers['ir_code'].bind_ir_code(req.username, req.prompt, cleaned)
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)

@router.post('/api/test_ir')
async def test_ir(req: TestIRRequest):
    _require_standalone()
    cleaned = req.ir_code.replace(" ", "").replace("0x", "").replace("0X", "")
    if not cleaned or not all(c in '0123456789abcdefABCDEF' for c in cleaned) or len(cleaned) % 2 != 0:
        raise HTTPException(400, "Invalid hex IR code")
    success, msg = await asyncio.to_thread(_managers['ir_code'].test_ir, cleaned)
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(500, msg)

@router.post('/api/register_voiceprint')
async def register_voiceprint(req: VoiceprintRegisterRequest):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    if any(len(sample) > MAX_VOICEPRINT_SAMPLE_BASE64_CHARS for sample in req.audio_samples):
        raise HTTPException(413, "Voiceprint audio sample too large")
    success, msg, metadata = await asyncio.to_thread(
        _managers['voiceprint'].register_voiceprint, req.username, req.audio_samples)
    if success:
        return {"status": "success", "message": msg, "metadata": metadata}
    raise HTTPException(500, msg)

@router.post('/api/update_voiceprint')
async def update_voiceprint(req: VoiceprintRegisterRequest):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    if any(len(sample) > MAX_VOICEPRINT_SAMPLE_BASE64_CHARS for sample in req.audio_samples):
        raise HTTPException(413, "Voiceprint audio sample too large")
    success, msg, metadata = await asyncio.to_thread(
        _managers['voiceprint'].update_voiceprint, req.username, req.audio_samples)
    if success:
        return {"status": "success", "message": msg, "metadata": metadata}
    raise HTTPException(500, msg)


# 稿件是单文件整体上传, 上限高于单样本 (48MB base64 ≈ 36MB WAV ≈ 19 分钟)
MAX_MANUSCRIPT_BASE64_CHARS = 48 * 1024 * 1024


class AmbientNoiseRequest(BaseModel):
    audio: str  # 5 秒左右环境噪声 base64 WAV


@router.post('/api/save_ambient')
async def save_ambient_noise(req: AmbientNoiseRequest):
    """保存真实环境噪声(识别环境采集), 注册数据增强将以其替代合成高斯噪声。"""
    if len(req.audio) > MAX_VOICEPRINT_SAMPLE_BASE64_CHARS:
        raise HTTPException(413, "噪声录音过大")
    import base64
    try:
        audio_bytes = base64.b64decode(req.audio)
    except Exception:
        raise HTTPException(400, "audio base64 解码失败")
    vp = _managers['voiceprint']
    waveform = await asyncio.to_thread(vp._process_audio, audio_bytes)
    if waveform is None or waveform.numel() < 2 * 16000:
        raise HTTPException(400, "噪声录音需至少 2 秒")
    from app.config import AMBIENT_NOISE_PATH
    # 环境音过长时截取中段 30s (打分时 _ambient_crop 按语音长度取段, 30s 足够多样)
    MAX_AMBIENT_S = 30
    flat = waveform.reshape(-1)
    trimmed_note = ""
    if flat.numel() > MAX_AMBIENT_S * 16000:
        n = MAX_AMBIENT_S * 16000
        start = (flat.numel() - n) // 2
        flat = flat[start:start + n]
        trimmed_note = "（超过 30 秒，已截取中段）"
    def _write():
        import os
        from scipy.io import wavfile
        import numpy as _np
        os.makedirs(os.path.dirname(AMBIENT_NOISE_PATH) or '.', exist_ok=True)
        wavfile.write(AMBIENT_NOISE_PATH, 16000,
                      (flat.cpu().numpy() * 32767).astype(_np.int16))
    await asyncio.to_thread(_write)
    return {"status": "success",
            "message": f"环境噪声已保存（{flat.numel() / 16000:.1f} 秒）{trimmed_note}，"
                       f"注册与二次增强的数据增强都会使用"}


@router.post('/api/capture_server_ambient')
async def capture_server_ambient():
    """用服务端麦克风采集 5 秒底噪写入环境噪声文件。

    底噪谱系与运行时识别的采集通道完全一致 (同一设备、同一前级),
    消除浏览器采底噪与服务端识别之间的通道错配。需先停止服务器录音。"""
    from app.config import AMBIENT_NOISE_PATH, TARGET_SAMPLE_RATE
    if _managers['listen'].server_listening:
        raise HTTPException(400, "服务器录音正在运行，请先停止录音再采集底噪")

    def _capture():
        import os
        import numpy as _np
        from scipy.io import wavfile
        from app import storage
        from app.audio_tracks import AudioTrackConfig, capture_sounddevice_ambient
        active_track = None
        try:
            for row in storage.list_audio_tracks():
                if row.get('enabled') and row.get('adapter', 'sounddevice') == 'sounddevice':
                    active_track = AudioTrackConfig.from_dict(row)
                    break
        except Exception:
            active_track = None
        legacy_idx = None
        try:
            saved = storage.get_setting('server_audio_device')
            if saved not in (None, ''):
                legacy_idx = int(saved)
        except Exception:
            legacy_idx = None
        audio, dev_name, api_name = capture_sounddevice_ambient(
            duration_s=5.0,
            target_sr=TARGET_SAMPLE_RATE,
            track=active_track,
            legacy_device_index=legacy_idx,
            refresh=True,
        )
        os.makedirs(os.path.dirname(AMBIENT_NOISE_PATH) or '.', exist_ok=True)
        wavfile.write(AMBIENT_NOISE_PATH, TARGET_SAMPLE_RATE,
                      (_np.clip(audio, -1.0, 1.0) * 32767).astype(_np.int16))
        return float(_np.sqrt(_np.mean(audio ** 2))), dev_name, api_name

    try:
        rms, dev_name, api_name = await asyncio.to_thread(_capture)
    except Exception as e:
        raise HTTPException(500, f"服务端底噪采集失败: {e}")
    src_desc = f"{dev_name} ({api_name})" if api_name else dev_name
    return {"status": "success",
            "message": f"服务端底噪已采集（5 秒，{src_desc}，RMS {rms:.4f}），谱系与运行时识别通道一致，"
                       f"注册与二次增强的数据增强都会使用"}


@router.get('/api/ambient_status')
async def ambient_status():
    """环境音状态: 是否已采集及时长 (注册/增强的数据增强用)。"""
    import os
    from app.config import AMBIENT_NOISE_PATH
    if not os.path.exists(AMBIENT_NOISE_PATH):
        return {"exists": False, "duration_s": None}
    try:
        import wave
        with wave.open(AMBIENT_NOISE_PATH, 'rb') as w:
            return {"exists": True, "duration_s": round(w.getnframes() / w.getframerate(), 1)}
    except Exception:
        return {"exists": True, "duration_s": None}


@router.post('/api/delete_ambient')
async def delete_ambient():
    """删除已保存的环境音; 之后的注册/增强退回合成高斯噪声增强。"""
    import os
    from app.config import AMBIENT_NOISE_PATH
    if not os.path.exists(AMBIENT_NOISE_PATH):
        return {"status": "success", "message": "环境音尚未采集"}
    os.remove(AMBIENT_NOISE_PATH)
    return {"status": "success", "message": "环境音已删除，注册/增强将退回合成噪声增强"}


# --- 自检页独立红外码表 (与主系统 ir_codes 完全分离, 自检界面在线管理) ---

SELFCHECK_IR_FILE = 'data/selfcheck_ir.json'
_selfcheck_ir_lock = __import__('threading').Lock()


def _load_selfcheck_ir() -> list:
    """读自检码表; 文件不存在时以 config.SELFCHECK_IR_CODES 初始化并落盘。"""
    import json, os
    from app.config import SELFCHECK_IR_CODES
    with _selfcheck_ir_lock:
        if os.path.exists(SELFCHECK_IR_FILE):
            try:
                with open(SELFCHECK_IR_FILE, encoding='utf-8') as f:
                    data = json.load(f)
                return [x for x in data
                        if isinstance(x, dict) and x.get('code')]
            except Exception:
                pass
        items = [{"label": f"自检码 {i + 1}", "code": str(c)}
                 for i, c in enumerate(SELFCHECK_IR_CODES)]
        try:
            os.makedirs(os.path.dirname(SELFCHECK_IR_FILE) or '.', exist_ok=True)
            with open(SELFCHECK_IR_FILE, 'w', encoding='utf-8') as f:
                json.dump(items, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        return items


def _save_selfcheck_ir(items: list):
    import json, os
    with _selfcheck_ir_lock:
        os.makedirs(os.path.dirname(SELFCHECK_IR_FILE) or '.', exist_ok=True)
        tmp = SELFCHECK_IR_FILE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SELFCHECK_IR_FILE)


@router.get('/api/selfcheck_info')
async def selfcheck_info():
    """自检页聚合信息: 自检红外码按钮列表 (自检界面独立管理, 不读主绑定库)。"""
    return {"ir_codes": await asyncio.to_thread(_load_selfcheck_ir)}


class SelfcheckIRItem(BaseModel):
    label: str = Field(min_length=1, max_length=40)
    code: str = Field(min_length=2, max_length=2048)


class SelfcheckIRSaveRequest(BaseModel):
    codes: List[SelfcheckIRItem] = Field(max_length=12)


@router.post('/api/selfcheck_ir')
async def save_selfcheck_ir(req: SelfcheckIRSaveRequest):
    """保存自检页的红外码表 (覆盖式); 码在保存前统一清洗为纯 hex。"""
    items = []
    seen = set()
    for it in req.codes:
        code = it.code.replace(" ", "").replace("0x", "").replace("0X", "")
        if not code or not all(c in '0123456789abcdefABCDEF' for c in code) or len(code) % 2:
            raise HTTPException(400, f"「{it.label}」的红外码不是合法 hex（需偶数位十六进制）")
        if code in seen:
            continue
        seen.add(code)
        items.append({"label": it.label.strip(), "code": code})
    await asyncio.to_thread(_save_selfcheck_ir, items)
    return {"status": "success", "count": len(items),
            "message": f"自检码表已保存（{len(items)} 条）"}


@router.post('/api/enhance_from_manuscript')
async def enhance_from_manuscript(req: ManuscriptEnhanceRequest):
    """上传完整稿件录音: 服务端 VAD 切分 → 加权增强 → 切片留档。"""
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    if len(req.audio) > MAX_MANUSCRIPT_BASE64_CHARS:
        raise HTTPException(413, "稿件录音过大（约 19 分钟以内），请剪辑后重试")
    import base64
    try:
        audio_bytes = base64.b64decode(req.audio)
    except Exception:
        raise HTTPException(400, "audio base64 解码失败")
    if not audio_bytes:
        raise HTTPException(400, "audio 为空")
    # 服务端 VAD + 切分 + 嵌入提取可能耗时数十秒
    success, msg, metadata = await asyncio.to_thread(
        _managers['voiceprint'].enhance_from_manuscript,
        req.username, audio_bytes, req.source_name)
    if success:
        return {"status": "success", "message": msg, "metadata": metadata}
    raise HTTPException(400, msg)

@router.post('/api/register_from_manuscript')
async def register_from_manuscript(req: ManuscriptEnhanceRequest):
    """上传完整稿件录音注册声纹: 服务端 VAD 切分 → 标准注册管线 → 切片留档。"""
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    if len(req.audio) > MAX_MANUSCRIPT_BASE64_CHARS:
        raise HTTPException(413, "稿件录音过大（约 19 分钟以内），请剪辑后重试")
    import base64
    try:
        audio_bytes = base64.b64decode(req.audio)
    except Exception:
        raise HTTPException(400, "audio base64 解码失败")
    if not audio_bytes:
        raise HTTPException(400, "audio 为空")
    # 服务端 VAD + 切分 + 嵌入提取可能耗时数十秒
    success, msg, metadata = await asyncio.to_thread(
        _managers['voiceprint'].register_from_manuscript,
        req.username, audio_bytes, req.source_name)
    if success:
        return {"status": "success", "message": msg, "metadata": metadata}
    raise HTTPException(400, msg)

@router.post('/api/delete_voiceprint')
async def delete_voiceprint(req: VoiceprintDeleteRequest):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    success, msg = await asyncio.to_thread(
        _managers['voiceprint'].delete_voiceprint, req.username, req.model_id)
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(404, msg)

@router.post('/api/start_listen')
async def start_listen():
    lm = _managers['listen']
    if lm.is_listening:
        return {"status": "success", "message": "Already listening"}
    lm.start_listen()
    return {"status": "success", "message": "Listening started"}

@router.post('/api/start_server_listen')
async def start_server_listen():
    lm = _managers['listen']
    success, msg = await asyncio.to_thread(lm.start_server_listen)
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(500, msg)

@router.post('/api/stop_server_listen')
async def stop_server_listen():
    lm = _managers['listen']
    success, msg = await asyncio.to_thread(lm.stop_server_listen)
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(500, msg)

@router.get('/api/server_volume')
async def get_server_volume():
    return {"volume": _managers['listen'].get_server_volume()}


# --- 声纹测试（纯识别，不触发任何动作） ---
@router.post('/api/identify_speaker')
async def identify_speaker(req: IdentifyRequest):
    vp = _managers['voiceprint']
    if vp._manual_unloaded:
        raise HTTPException(400, "声纹模型处于手动卸载状态，请先装载")
    import base64 as _b64
    audio_bytes = _b64.b64decode(req.audio)
    user, score = await asyncio.to_thread(vp.identify_from_audio, audio_bytes)
    if score is None:
        raise HTTPException(422, "音频无法解析或声纹提取失败")
    if user:
        return {"status": "success", "user": user, "score": round(score, 4)}
    return {"status": "not_identified", "user": None, "score": round(score, 4)}


# --- 服务器录音设备选择 ---

@router.get('/api/audio_devices')
async def get_audio_devices(all: bool = False, refresh: bool = False):
    """List server-side input audio devices (for 服务器录音).

    Default returns real microphones only (virtual mappers/duplicates filtered,
    like COM port's ir_only view); all=true returns everything (like com_ports_all).
    refresh=true re-initializes PortAudio first so hot-plugged USB mics show up
    without restarting the process (skipped while server capture is running).
    """
    def _list():
        from app.audio_tracks import get_sounddevice
        sd = get_sounddevice()
        from app.audio_tracks import list_sounddevice_inputs
        list_sounddevice_inputs(refresh=refresh and not getattr(
            _managers.get('listen'), '_server_listening', False))
        default_in = sd.default.device[0]
        devices = []
        for i, d in enumerate(sd.query_devices()):
            if d['max_input_channels'] > 0:
                devices.append({
                    "index": i,
                    "name": d['name'],
                    "channels": d['max_input_channels'],
                    "is_default": i == default_in,
                })
        return devices

    def _filter_real(devices):
        # 只保留真正的麦克风：排除虚拟映射器、扬声器、立体声混音等非话筒条目
        exclude_patterns = ('映射器', '主声音捕获', '主声音录制',
                            'Mapper', 'Primary Sound',
                            '扬声器', 'Stereo Mix', '立体声混音',
                            'Input ()')
        seen_names = set()
        real = []
        for d in devices:
            if any(p.lower() in d['name'].lower() for p in exclude_patterns):
                continue
            if d['name'] in seen_names:  # 同名去重（MME/WASAPI 重复项）
                continue
            seen_names.add(d['name'])
            real.append(d)
        return real

    try:
        devices = await asyncio.to_thread(run_on_portaudio_thread, _list)
    except Exception as e:
        raise HTTPException(500, f"查询录音设备失败: {e}")
    from app import storage
    saved = storage.get_setting('server_audio_device')
    current = int(saved) if saved not in (None, '') else None
    current_name = next((d['name'] for d in devices if d['index'] == current), None)
    if not all:
        devices = _filter_real(devices)
    return {
        "devices": devices,
        "current": current,
        "current_name": current_name,
        "filtered": not all,
    }


@router.post('/api/set_audio_device')
async def set_audio_device(req: AudioDeviceRequest):
    from app import storage
    if req.device_index is None:
        storage.set_setting('server_audio_device', '')
        return {"status": "success", "message": "已恢复系统默认录音设备"}
    # 校验设备存在且为输入设备
    def _check():
        from app.audio_tracks import get_sounddevice
        sd = get_sounddevice()
        d = sd.query_devices(req.device_index)
        if d['max_input_channels'] <= 0:
            raise ValueError("所选设备不是输入设备")
        return d['name']
    try:
        name = await asyncio.to_thread(run_on_portaudio_thread, _check)
    except Exception as e:
        raise HTTPException(400, f"无效设备: {e}")
    storage.set_setting('server_audio_device', str(req.device_index))
    return {"status": "success", "message": f"服务器录音设备已设为 {name}（下次启动服务器录音生效）"}

@router.post('/api/stop_listen')
async def stop_listen():
    lm = _managers['listen']
    if not lm.is_listening:
        return {"status": "success", "message": "Not listening"}
    lm.stop_listen()
    return {"status": "success", "message": "Listening stopped"}

@router.post('/api/process_audio')
async def process_audio(req: AudioProcessRequest):
    try:
        if req.track_id is not None:
            from app import storage as _storage
            if not _storage.is_valid_track_id(req.track_id):
                raise HTTPException(400, "Invalid track_id")
        result = await asyncio.to_thread(_managers['listen'].process_audio, req.audio, req.track_id)
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Audio processing error: {e}")
        return {"status": "error", "reason": "Audio processing failed"}

@router.post('/api/set_vad_threshold')
async def set_vad_threshold(req: ThresholdRequest):
    return {"status": "success", "vad_threshold": _managers['listen'].set_vad_threshold(req.value)}

@router.post('/api/set_mic_volume')
async def set_mic_volume(req: ThresholdRequest):
    return {"status": "success", "mic_volume": _managers['listen'].set_mic_volume(req.value)}

@router.post('/api/set_similarity_threshold')
async def set_similarity_threshold(req: ThresholdRequest):
    return {"status": "success", "similarity_threshold": _managers['listen'].set_similarity_threshold(req.value)}

@router.post('/api/set_fuzzy_match_threshold')
async def set_fuzzy_match_threshold(req: ThresholdRequest):
    return {"status": "success", "fuzzy_match_threshold": _managers['listen'].set_fuzzy_match_threshold(req.value)}

@router.post('/api/clear_transcript')
async def clear_transcript():
    _managers['listen'].clear_transcript()
    return {"status": "success"}

@router.post('/api/clear_emit_log')
async def clear_emit_log():
    _managers['listen'].clear_emit_logs()
    return {"status": "success"}

@router.post('/api/set_asr_model')
async def set_asr_model(req: ModelRequest):
    lm = _managers['listen']
    if req.model_id not in lm.AVAILABLE_MODELS:
        raise HTTPException(400, f"Unknown model: {req.model_id}")
    # Run model loading in thread pool to avoid blocking event loop
    success, msg = await asyncio.to_thread(lm.set_model, req.model_id)
    if success:
        invalidate_cache('get_asr_models', 'get_gpu_status')
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)

@router.post('/api/set_voiceprint_model')
async def set_voiceprint_model(req: ModelRequest):
    vp = _managers['voiceprint']
    if req.model_id not in vp.AVAILABLE_MODELS:
        raise HTTPException(400, f"Unknown model: {req.model_id}")
    loop = asyncio.get_running_loop()
    success, msg = await loop.run_in_executor(None, vp.set_model, req.model_id)
    if success:
        invalidate_cache('get_gpu_status')
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)


# --- Manual model load / unload (free GPU/RAM when idle) ---

@router.get('/api/model_states')
async def get_model_states():
    lm = _managers['listen']
    vp = _managers['voiceprint']
    return {
        "asr": {"current": lm.current_model, "loaded": any(lm._model_loaded.values())},
        "voiceprint": {"current": vp.current_model, "loaded": vp.loaded},
    }


@router.post('/api/load_asr_model')
async def load_asr_model():
    await asyncio.to_thread(_managers['listen'].load_asr_model)
    invalidate_cache('get_asr_models', 'get_gpu_status')
    return {"status": "success", "message": "ASR model loaded"}


@router.post('/api/unload_asr_model')
async def unload_asr_model():
    await asyncio.to_thread(_managers['listen'].unload_asr_model)
    invalidate_cache('get_asr_models', 'get_gpu_status')
    return {"status": "success", "message": "ASR model unloaded"}


@router.post('/api/load_voiceprint_model')
async def load_voiceprint_model():
    await asyncio.to_thread(_managers['voiceprint'].load_model)
    invalidate_cache('get_gpu_status')
    return {"status": "success", "message": "Voiceprint model loaded"}


@router.post('/api/unload_voiceprint_model')
async def unload_voiceprint_model():
    await asyncio.to_thread(_managers['voiceprint'].unload_model)
    invalidate_cache('get_gpu_status')
    return {"status": "success", "message": "Voiceprint model unloaded"}

@router.post('/api/add_ppt_binding')
async def add_ppt_binding(req: PPTBindingRequest):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    from app import storage
    success, msg = storage.add_ppt_binding(req.username, req.prompt, req.page_number, req.click)
    if success:
        from app.managers.ppt_manager import invalidate_ppt_binding_cache
        invalidate_ppt_binding_cache(req.username)
        if _managers.get("ppt") is not None:
            _managers["ppt"].invalidate_cache(req.username)
        invalidate_cache('get_users', 'get_binding_relations')
        _managers['listen'].invalidate_prompt_cache(req.username)
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)

@router.post('/api/delete_ppt_binding')
async def delete_ppt_binding(req: PPTDeleteRequest):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username format")
    from app import storage
    success, msg = storage.delete_ppt_binding(req.username, req.prompt)
    invalidate_cache('get_users', 'get_binding_relations')
    if success:
        from app.managers.ppt_manager import invalidate_ppt_binding_cache
        invalidate_ppt_binding_cache(req.username)
        if _managers.get("ppt") is not None:
            _managers["ppt"].invalidate_cache(req.username)
        return {"status": "success", "message": msg}
    raise HTTPException(404, msg)

# --- 演示模式: 台词驱动帧级同步 ---

@router.get('/api/presentation/script')
async def get_presentation_script(username: str = None):
    from app import storage
    from app.managers.user_manager import is_safe_username
    if username and not is_safe_username(username):
        raise HTTPException(400, "Invalid username")
    return {"segments": storage.get_presentation_segments(username)}


@router.post('/api/presentation/script')
async def save_presentation_script(req: PresentationScriptRequest):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username")
    if 'presentation' not in _managers:
        raise HTTPException(503, "演示模式未就绪")
    success, msg = await asyncio.to_thread(
        _managers['presentation'].save_script, req.segments, req.username)
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)


@router.post('/api/presentation/script/all')
async def save_presentation_script_all(req: PresentationBulkScriptRequest):
    """全部视图批量保存: 每行带角色, 分用户整体重写（按页码排序）。"""
    if 'presentation' not in _managers:
        raise HTTPException(503, "演示模式未就绪")
    success, msg = await asyncio.to_thread(
        _managers['presentation'].save_script_bulk, req.segments)
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)


@router.post('/api/presentation/start')
async def start_presentation(req: PresentationPositionRequest):
    target = _managers.get('presentation_router')
    if not req.dry_run and target is not None and target.selected_backend is None:
        raise HTTPException(400, "请先选择演示目标（原生 PPT 或 HTML）")
    from app.managers.user_manager import is_safe_username
    if req.username and not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username")
    # username 可空 = 多角色模式(按声纹匹配各自台词)
    success, msg = await asyncio.to_thread(
        _managers['presentation'].start, req.username, req.position, req.window,
        req.forward_only, req.dry_run, req.max_step)
    if success:
        invalidate_cache('presentation_status')
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)


@router.post('/api/presentation/stop')
async def stop_presentation():
    success, msg = await asyncio.to_thread(_managers['presentation'].stop)
    invalidate_cache('presentation_status')
    return {"status": "success", "message": msg}


@router.get('/api/presentation/status')
@cached(ttl=1)  # 主控台+导播台并发轮询, 1s 内合并为一次计算
async def presentation_status():
    # 内含 SQLite 查询 + 全量脚本排序(next_up), 丢线程池避免事件循环抖动
    return await asyncio.to_thread(_managers['presentation'].status)


@router.post('/api/presentation/sync')
async def sync_presentation():
    """手动同步: 重载脚本 + 以实际页重导进度 (改完提示词一键生效)。"""
    if 'presentation' not in _managers:
        raise HTTPException(503, "演示模式未就绪")
    success, msg = await asyncio.to_thread(_managers['presentation'].manual_sync)
    invalidate_cache('presentation_status')
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)


@router.post('/api/presentation/resync')
async def resync_presentation(req: PresentationPositionRequest):
    from app.managers.user_manager import is_safe_username
    if req.username and not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username")
    success, msg = await asyncio.to_thread(
        _managers['presentation'].resync, req.position, req.username)
    if success:
        invalidate_cache('presentation_status')
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)


@router.post('/api/presentation/rehearsal/start')
async def start_rehearsal(req: PresentationRehearsalRequest):
    """排练录制: 正常讲一遍并手动翻页, 系统记录转录流+翻页事件。"""
    from app.managers.user_manager import is_safe_username
    if req.username and not is_safe_username(req.username):
        raise HTTPException(400, "Invalid username")
    success, msg = await asyncio.to_thread(
        _managers['presentation'].start_rehearsal, req.username)
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(400, msg)


@router.post('/api/presentation/rehearsal/stop')
async def stop_rehearsal():
    """结束排练并对齐生成脚本提案 (锚点自动优选, 人工复核后保存)。"""
    success, result = await asyncio.to_thread(_managers['presentation'].stop_rehearsal)
    if success:
        return {"status": "success", **result}
    raise HTTPException(400, result or "未在排练中")


@router.get('/api/presentation/rehearsal/status')
async def rehearsal_status():
    return _managers['presentation'].rehearsal_status()


@router.post('/api/presentation/voice_follow')
async def set_voice_follow(req: PresentationVoiceFollowRequest):
    """导播屏一键暂停/恢复语音跟页。"""
    success, msg = await asyncio.to_thread(
        _managers['presentation'].set_voice_paused, req.paused)
    return {"status": "success", "message": msg}


@router.post('/api/presentation/confirm_near_miss')
async def confirm_near_miss():
    """确认一次边际命中 (得分略低于阈值的等待段) 并执行跳转。"""
    _require_standalone()
    if 'presentation' not in _managers or 'listen' not in _managers:
        raise HTTPException(503, "演示模式未就绪")
    seg = await asyncio.to_thread(_managers['presentation'].confirm_near_miss, commit=False)
    if not seg:
        raise HTTPException(404, "没有待确认的边际命中（或已超时）")
    kwargs = {'source': 'manual'} if 'control_authority' in _managers else {}
    success, msg = await asyncio.to_thread(
        _managers['listen']._ppt_goto, seg['page'], seg.get('click', 0), **kwargs)
    if success:
        await asyncio.to_thread(_managers['presentation'].commit_hit, seg['position'], seg)
    invalidate_cache('presentation_status')
    return {"status": "success" if success else "error",
            "message": msg,
            "segment": {"anchor": seg["anchor"], "page": seg["page"],
                        "click": seg.get("click", 0)}}


@router.get('/api/presentation/dryrun_report')
async def dryrun_report():
    """排练评分报表: 每段命中次数/险过次数/最高得分。"""
    return _managers['presentation'].dry_run_report()


@router.post('/api/ppt/next_step')
async def ppt_next_step():
    _require_standalone()
    success, msg = await asyncio.to_thread(_managers['presentation_router'].execute, 'next')
    if success and 'presentation' in _managers:
        # 带上实际换到的页: 保留只前进锚与钳制基准 (而不是清空重新对齐)
        page = None  # wait for observed state; send completion is not page confirmation
        await asyncio.to_thread(_managers['presentation'].on_manual_jump, page)
    invalidate_cache('get_ppt_status', 'presentation_status')
    if success:
        return {"status": "success", "message": msg}
    # 边界(已是第一/最后一页)等友好失败返回 200+status, 前端提示而非报错
    return {"status": "error", "message": msg}


@router.post('/api/ppt/prev_step')
async def ppt_prev_step():
    _require_standalone()
    success, msg = await asyncio.to_thread(_managers['presentation_router'].execute, 'prev')
    if success and 'presentation' in _managers:
        page = None  # wait for observed state; send completion is not page confirmation
        await asyncio.to_thread(_managers['presentation'].on_manual_jump, page)
    invalidate_cache('get_ppt_status', 'presentation_status')
    if success:
        return {"status": "success", "message": msg}
    return {"status": "error", "message": msg}


class PPTJumpRequest(BaseModel):
    page: int = Field(ge=1, le=9999)


@router.post('/api/ppt/jump')
async def ppt_jump(req: PPTJumpRequest):
    """导播台直接跳页 (等同手动翻页, 会重锚演示进度)。"""
    _require_standalone()
    success, msg = await asyncio.to_thread(_managers['presentation_router'].execute, 'goto', req.page)
    if success and 'presentation' in _managers:
        await asyncio.to_thread(_managers['presentation'].on_manual_jump, None)
    invalidate_cache('get_ppt_status', 'presentation_status')
    if success:
        return {"status": "success", "message": msg}
    return {"status": "error", "message": msg}


@router.post('/api/test_ppt_jump')
async def test_ppt_jump(req: PPTBindingRequest):
    _require_standalone()
    success, msg = await asyncio.to_thread(
        _managers['presentation_router'].execute, 'goto', req.page_number, req.click)
    if success:
        return {"status": "success", "message": msg}
    raise HTTPException(500, msg)


# --- WebSocket endpoint for real-time log streaming ---

class ConnectionManager:
    def __init__(self):
        self.active: list[WebSocket] = []
        self._lock = asyncio.Lock()

    async def connect(self, ws: WebSocket):
        await ws.accept()
        async with self._lock:
            self.active.append(ws)

    async def disconnect(self, ws: WebSocket):
        async with self._lock:
            try:
                self.active.remove(ws)
            except ValueError:
                pass

    async def broadcast(self, message: str):
        """并发分发: 每客户端独立任务。半开/僵尸连接只会挂起自己的发送任务,
        不再阻塞其他客户端的日志推送(串行发送时一个僵尸即卡死全局)。"""
        async with self._lock:
            connections = list(self.active)

        for ws in connections:
            asyncio.create_task(self._send_one(ws, message))

    async def _send_one(self, ws: WebSocket, message: str):
        try:
            await asyncio.wait_for(ws.send_text(message), timeout=2.0)
        except Exception:
            await self.disconnect(ws)

ws_manager = ConnectionManager()

# Single background broadcaster — avoids per-connection queue consumption
_broadcast_task = None


_broadcaster_lock = asyncio.Lock()

async def _ensure_log_broadcaster():
    """Start a single background task that drains the log queue and broadcasts."""
    global _broadcast_task
    async with _broadcaster_lock:
        if _broadcast_task is not None and not _broadcast_task.done():
            return

        async def _loop():
            while True:
                try:
                    # 直接用本模块全局 _log_queue: 从 app.main 取会触发
                    # app.main 二次导入 (python -m app.main 下双份管理器)
                    msgs = []
                    while True:
                        try:
                            msgs.append(_log_queue.get_nowait())
                        except Exception:
                            break
                    # 无订阅者时积压直接丢弃: 新客户端不回放旧转录/旧日志
                    if msgs and ws_manager.active:
                        await ws_manager.broadcast('\n'.join(msgs))
                except Exception:
                    pass
                await asyncio.sleep(0.1)

        _broadcast_task = asyncio.create_task(_loop())


# --- HTML 演示桥 ---
BRIDGE_AUTH_TIMEOUT_S = 3.0

@router.websocket('/ws/ppt_bridge')
async def ppt_bridge_ws(ws: WebSocket):
    """HTML 演示页的桥接通道: 下发 goto/next/prev, 接收状态回报。"""
    if _managers.get('runtime_mode') == RuntimeMode.STACK:
        await ws.close(code=4503)
        return
    mgr = _managers.get('html_ppt')
    if mgr is None:
        await ws.close(code=1011)
        return
    await ws.accept()
    policy = ws.scope.get('hongwai_access_policy')
    preauth = bool(ws.scope.get('hongwai_bridge_preauthenticated', False))
    if policy is not None and not preauth:
        try:
            raw = await asyncio.wait_for(ws.receive_text(), timeout=BRIDGE_AUTH_TIMEOUT_S)
            if len(raw.encode('utf-8')) > 4096:
                raise ValueError('auth payload too large')
            data = json.loads(raw)
            valid = (isinstance(data, dict) and data.get('type') == 'auth'
                     and isinstance(data.get('token'), str)
                     and policy.verify_bridge_token(data['token']))
            if not valid:
                raise ValueError('invalid bridge authentication')
        except WebSocketDisconnect:
            return
        except (asyncio.TimeoutError, ValueError, KeyError):
            await ws.close(code=4401)
            return
        await ws.send_json({'type': 'auth_ok'})
    mgr.attach(ws)
    try:
        while True:
            data = await ws.receive_json()
            if isinstance(data, dict):
                if data.get('type') == 'auth':
                    await ws.send_json({'type': 'auth_ok'})
                else:
                    # A replaced socket must not overwrite the new deck's state.
                    if mgr._ws is ws:
                        mgr.on_message(data)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug('ppt_bridge closed')
    finally:
        mgr.detach(ws)


@router.get('/api/html_ppt/status')
async def html_ppt_status():
    _require_standalone()
    return _managers['html_ppt'].get_status()


class HtmlDeckBindingRequest(BaseModel):
    deck_id: Optional[str] = None


@router.post('/api/html_ppt/bind_deck')
async def html_ppt_bind_deck(req: HtmlDeckBindingRequest):
    _require_standalone()
    bound = _managers['html_ppt'].bind_deck(req.deck_id)
    invalidate_cache('get_ppt_status', 'presentation_status')
    return {'status': 'success', 'bound_deck_id': bound}


class HtmlGotoRequest(BaseModel):
    page: int = Field(ge=1, le=9999)
    click: int = Field(default=0, ge=0, le=99)


@router.post('/api/html_ppt/goto')
async def html_ppt_goto(req: HtmlGotoRequest):
    _require_standalone()
    success, msg = await asyncio.to_thread(
        _managers['presentation_router'].execute, 'goto', req.page, req.click, 'html')
    if success:
        if "presentation" in _managers:
            await asyncio.to_thread(_managers["presentation"].on_manual_jump, None)
        invalidate_cache("get_ppt_status", "presentation_status")
        return {"status": "success", "message": msg}
    raise HTTPException(503, msg)


class HtmlStepRequest(BaseModel):
    direction: int  # 1=下一步, -1=上一步


@router.post('/api/html_ppt/step')
async def html_ppt_step(req: HtmlStepRequest):
    _require_standalone()
    action = 'next' if req.direction > 0 else 'prev'
    success, msg = await asyncio.to_thread(
        _managers['presentation_router'].execute, action, required_backend='html')
    if success:
        if "presentation" in _managers:
            await asyncio.to_thread(_managers["presentation"].on_manual_jump, None)
        invalidate_cache("get_ppt_status", "presentation_status")
        return {"status": "success", "message": msg}
    raise HTTPException(503, msg)


# 文本日志订阅数: 仅日志监控页(?logs=1)在线时才转发/累积日志, 关闭即停
_logs_wanted = 0


def logs_wanted() -> bool:
    return _logs_wanted > 0


@router.websocket('/ws/logs')
async def websocket_logs(ws: WebSocket):
    global _logs_wanted
    await _ensure_log_broadcaster()
    # 主控制台默认连接: 只收 JSON 推送(转录/发射日志); 日志监控页带 ?logs=1
    # 才订阅文本日志, 且打开时只看实时流, 不回放历史(省资源)
    wants_logs = (ws.query_params.get('logs') == '1')
    await ws_manager.connect(ws)
    if wants_logs:
        _logs_wanted += 1
    try:
        while True:
            # Just keep the connection alive; data arrives via broadcast
            await ws.receive_text()
    except (WebSocketDisconnect, ConnectionResetError, RuntimeError):
        pass
    except Exception:
        pass
    finally:
        try:
            await ws_manager.disconnect(ws)
        except Exception:
            pass
        if wants_logs:
            _logs_wanted -= 1

_ws_audio_busy = False  # M9: 单帧处理期间直接丢弃后续帧(背压), 防无限堆积


@router.websocket('/ws/audio')
async def websocket_audio(ws: WebSocket):
    """WebSocket endpoint for streaming audio processing."""
    global _ws_audio_busy
    await ws.accept()
    lm = _managers['listen']
    ws_track_id = ws.query_params.get('track_id')
    if ws_track_id is not None:
        from app import storage as _storage
        if not _storage.is_valid_track_id(ws_track_id):
            await ws.close(code=1008)
            return
    # Cap each frame — ~150KB covers 5s of 16kHz mono PCM with overhead
    MAX_AUDIO_FRAME_BYTES = 512 * 1024
    try:
        while True:
            # Receive raw binary audio data
            data = await ws.receive_bytes()
            if len(data) > MAX_AUDIO_FRAME_BYTES:
                await ws.send_json({"status": "ignored",
                                    "reason": f"Frame too large: {len(data)} > {MAX_AUDIO_FRAME_BYTES}"})
                continue
            if not lm.browser_listening:
                await ws.send_json({"status": "ignored", "reason": "Not listening"})
                continue
            if _ws_audio_busy:
                # 上一帧还在处理: 丢帧保持实时性, 而不是排队堆积
                await ws.send_json({"status": "busy"})
                continue
            _ws_audio_busy = True
            try:
                # M2: 原始字节直通, 不做 b64 编码再解码的往返
                result = await asyncio.to_thread(lm.process_audio_bytes, data, ws_track_id)
            finally:
                _ws_audio_busy = False
            await ws.send_json(result)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.error(f"ws/audio error: {e}")  # M9: 不再吞错


class PresentationTargetRequest(BaseModel):
    backend: str


@router.get('/api/presentation/target')
async def presentation_target():
    _require_standalone()
    return await asyncio.to_thread(_managers['presentation_router'].get_status)


@router.post('/api/presentation/target')
async def select_presentation_target(req: PresentationTargetRequest):
    # Pause voice following before changing target, preventing timeline cross-over.
    _require_standalone()
    pres = _managers.get('presentation')
    if pres is not None and pres.active:
        raise HTTPException(409, '请先停止演示跟页，再切换演示目标')
    success, msg = await asyncio.to_thread(
        _managers['presentation_router'].select, req.backend)
    if not success:
        raise HTTPException(400, msg)
    invalidate_cache('get_ppt_status', 'presentation_status')
    return {'status': 'success', 'message': msg}


class SpeakerVideoBindingRequest(BaseModel):
    source_id: str
    enabled: bool = True


class SpeakerVideoModeRequest(BaseModel):
    mode: str


class Tv3SpeakerGateRequest(BaseModel):
    enabled: StrictBool


@router.get('/api/presentation/voice_gate')
@cached(ttl=0.5)
async def get_tv3_speaker_gate():
    from app import storage
    return {"enabled": await asyncio.to_thread(storage.get_tv3_speaker_gate)}


@router.put('/api/presentation/voice_gate')
async def put_tv3_speaker_gate(req: Tv3SpeakerGateRequest):
    from app import storage
    enabled = await asyncio.to_thread(storage.set_tv3_speaker_gate, req.enabled)
    invalidate_cache('get_tv3_speaker_gate', 'get_speaker_video_bindings')
    return {"enabled": enabled}


@router.get('/api/speaker_video/bindings')
@cached(ttl=0.5)
async def get_speaker_video_bindings():
    from app import storage
    def read():
        tracker = _managers.get('speaker_tracker')
        return {"mode": storage.get_auto_video_mode(), "bindings": storage.get_speaker_video_bindings(),
                "tv3_speaker_gate": storage.get_tv3_speaker_gate(),
                "tracker": tracker.snapshot() if tracker else None}
    return await asyncio.to_thread(read)


def _validate_speaker_video_username(username):
    from app.managers.user_manager import is_safe_username
    if not is_safe_username(username):
        raise HTTPException(400, "Invalid username")


@router.put('/api/speaker_video/bindings/{username}')
async def put_speaker_video_binding(username: str, req: SpeakerVideoBindingRequest):
    from app import storage
    _validate_speaker_video_username(username)
    try:
        result = await asyncio.to_thread(storage.upsert_speaker_video_binding, username, req.source_id, req.enabled)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    invalidate_cache('get_speaker_video_bindings')
    return result


@router.delete('/api/speaker_video/bindings/{username}')
async def delete_speaker_video_binding(username: str):
    from app import storage
    _validate_speaker_video_username(username)
    deleted = await asyncio.to_thread(storage.delete_speaker_video_binding, username)
    invalidate_cache('get_speaker_video_bindings')
    return {"deleted": deleted}


@router.put('/api/speaker_video/mode')
async def put_speaker_video_mode(req: SpeakerVideoModeRequest):
    from app import storage
    try:
        mode = await asyncio.to_thread(storage.set_auto_video_mode, req.mode)
    except ValueError:
        raise HTTPException(400, "Invalid auto_video_mode") from None
    invalidate_cache('get_speaker_video_bindings')
    return {"mode": mode}


# --- Open Multi-Track Audio Input API ---

class AudioTrackRequest(BaseModel):
    track_id: Optional[str] = None
    label: str = Field(min_length=1, max_length=120)
    adapter: str = Field(default='sounddevice', min_length=1, max_length=32)
    device_name: str = ''
    device_index: Optional[int] = None
    hostapi: str = ''
    channel_mode: str = 'mono'
    gain: float = 1.0
    candidate_users: List[str] = Field(default_factory=list)
    verify_voiceprint: StrictBool = False
    enabled: StrictBool = True


class MultiTrackBleedConfigRequest(BaseModel):
    enabled: StrictBool
    window_ms: int = Field(ge=0, le=2000)
    snr_margin_db: float = Field(ge=0.0, le=30.0)


@router.get('/api/audio_tracks')
async def get_audio_tracks():
    from app import storage
    from app.audio_tracks import DEFAULT_TRACK_ADAPTER_REGISTRY
    lm = _managers.get('listen')
    tracks, bleed_config = await asyncio.to_thread(
        lambda: (storage.list_audio_tracks(), storage.get_multi_track_bleed_config())
    )
    statuses = lm.get_audio_track_statuses() if lm and hasattr(lm, 'get_audio_track_statuses') else []
    registry = getattr(lm, '_track_adapter_registry', None) or DEFAULT_TRACK_ADAPTER_REGISTRY
    return {
        "tracks": tracks,
        "statuses": statuses,
        "bleed_config": bleed_config,
        "available_adapters": registry.available_adapters(),
        "is_server_listening": bool(getattr(lm, 'server_listening', False)),
    }


@router.get('/api/audio_tracks/devices')
async def get_audio_track_devices(all: bool = False, refresh: bool = False):
    from app.audio_tracks import list_sounddevice_inputs
    lm = _managers.get('listen')
    can_refresh = bool(refresh and not getattr(lm, '_server_listening', False))
    try:
        devices = await asyncio.to_thread(list_sounddevice_inputs, include_all=all, refresh=can_refresh)
    except Exception as exc:
        raise HTTPException(500, f"Failed to enumerate audio devices: {exc}") from None
    return {"devices": devices}


@router.put('/api/audio_tracks/bleed_config')
async def put_audio_tracks_bleed_config(req: MultiTrackBleedConfigRequest):
    from app import storage
    try:
        cfg = await asyncio.to_thread(
            storage.set_multi_track_bleed_config,
            enabled=req.enabled,
            window_ms=req.window_ms,
            snr_margin_db=req.snr_margin_db,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"bleed_config": cfg}


@router.post('/api/audio_tracks')
async def post_audio_track(req: AudioTrackRequest):
    from app import storage
    from app.audio_tracks import DEFAULT_TRACK_ADAPTER_REGISTRY
    if not req.track_id:
        raise HTTPException(400, "track_id is required")
    lm = _managers.get('listen')
    registry = getattr(lm, '_track_adapter_registry', None) or DEFAULT_TRACK_ADAPTER_REGISTRY
    if req.adapter not in registry.available_adapters():
        raise HTTPException(400, f"Unsupported adapter: {req.adapter}")
    try:
        track = await asyncio.to_thread(
            storage.upsert_audio_track,
            req.track_id,
            label=req.label,
            adapter=req.adapter,
            device_name=req.device_name,
            device_index=req.device_index,
            hostapi=req.hostapi,
            channel_mode=req.channel_mode,
            gain=req.gain,
            candidate_users=req.candidate_users,
            verify_voiceprint=req.verify_voiceprint,
            enabled=req.enabled,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"track": track}


@router.put('/api/audio_tracks/{track_id}')
async def put_audio_track(track_id: str, req: AudioTrackRequest):
    from app import storage
    from app.audio_tracks import DEFAULT_TRACK_ADAPTER_REGISTRY
    if req.track_id is not None and req.track_id != track_id:
        raise HTTPException(400, "track_id mismatch")
    lm = _managers.get('listen')
    registry = getattr(lm, '_track_adapter_registry', None) or DEFAULT_TRACK_ADAPTER_REGISTRY
    if req.adapter not in registry.available_adapters():
        raise HTTPException(400, f"Unsupported adapter: {req.adapter}")
    try:
        track = await asyncio.to_thread(
            storage.upsert_audio_track,
            track_id,
            label=req.label,
            adapter=req.adapter,
            device_name=req.device_name,
            device_index=req.device_index,
            hostapi=req.hostapi,
            channel_mode=req.channel_mode,
            gain=req.gain,
            candidate_users=req.candidate_users,
            verify_voiceprint=req.verify_voiceprint,
            enabled=req.enabled,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"track": track}


@router.delete('/api/audio_tracks/{track_id}')
async def delete_audio_track_route(track_id: str):
    from app import storage
    try:
        deleted = await asyncio.to_thread(storage.delete_audio_track, track_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"deleted": deleted}


@router.post('/api/audio_tracks/reload')
async def reload_audio_tracks():
    lm = _managers.get('listen')
    if lm is None:
        raise HTTPException(503, "ListenManager unavailable")
    if not getattr(lm, 'server_listening', False):
        return {"reloaded": False, "is_server_listening": False, "message": "服务器录音未运行，新配置将在下次启动时生效"}
    await asyncio.to_thread(lm.stop_server_listen)
    ok, msg = await asyncio.to_thread(lm.start_server_listen)
    if not ok:
        raise HTTPException(500, msg)
    return {"reloaded": True, "is_server_listening": True, "message": msg}
