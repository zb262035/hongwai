"""Application configuration — single source of truth for all tunable parameters."""
import os

# ── Offline mode ──────────────────────────────────────────────
os.environ['HF_HUB_OFFLINE'] = '1'
os.environ['TRANSFORMERS_OFFLINE'] = '1'

# ── Server ────────────────────────────────────────────────────
HTTP_HOST = os.environ.get("HONGWAI_HOST", "127.0.0.1")
HTTP_PORT = int(os.environ.get("HONGWAI_PORT", "35889"))
MANUAL_HTTP_PORT = int(os.environ.get("HONGWAI_MANUAL_PORT", "35888"))  # 手动保底控制台(语音失效时的备用网页); 被占用则仅主端口提供 /manual.html
DOMAIN_HTTP_PORT = 0      # hosts 域名入口。0 = 由 nginx 占 80/443(见 deploy/nginx-hongwai.conf, 推荐);
                          # 无 nginx 时可设 80 让应用直听(裸域名直达), 设 0 之外端口同理; 80 被占自动跳过

# Startup model loading can be disabled for isolated HTTP verification.
PRELOAD_MODELS = os.environ.get("HONGWAI_PRELOAD_MODELS", "1") == "1"

# ── Serial port ───────────────────────────────────────────────
SERIAL_BAUD_RATE = 9600
SERIAL_WRITE_TIMEOUT_S = 1.0

# ── Audio processing ──────────────────────────────────────────
TARGET_SAMPLE_RATE = 16000
AUDIO_NORMALIZE_PEAK = 0.95
MAX_PROCESS_AUDIO_BASE64_CHARS = 8 * 1024 * 1024
MAX_VOICEPRINT_SAMPLES = 8  # 单次注册/增强样本硬上限 (UI 引导目标 6 条)
TRAIN_SAMPLE_SESSIONS_PER_USER = 5  # M5: 每用户保留的训练样本备份目录数
MAX_VOICEPRINT_SAMPLE_BASE64_CHARS = 8 * 1024 * 1024

# ── VAD (Voice Activity Detection) ───────────────────────────
SILERO_VAD_THRESHOLD = 0.5
VAD_MAX_SPEECH_MS = 8000  # 最长语音强制断句(服务器通道)
SILERO_MIN_SILENCE_MS = 100
# ── FSMN-VAD 流式断句 (服务器通道首选; models/fsmn-vad 缺失时回退能量+Silero 两段式) ──
FSMN_VAD_MODEL_DIR = 'models/fsmn-vad'
FSMN_VAD_CHUNK_MS = 100        # 流式喂入块长 (模型按此粒度推理; 小块降低句尾量化延迟)
FSMN_VAD_END_SILENCE_MS = 300  # 句尾静音判定 (模型默认 800ms; 命令场景压低换发射延迟, 过小易提前断句)
# ── PPT 联动: 检测到 PowerPoint/WPS 打开文稿时自动开启服务器麦克风监听 ──
AUTO_LISTEN_WITH_PPT = os.environ.get("HONGWAI_AUTO_LISTEN", "0") == "1"    # True=开 PPT 即自动录音, 无需手动点「开始监听」;
                               # 手动停止后同一份 PPT 不再自动重启, 关闭 PPT 后复位
PPT_WATCH_INTERVAL_S = 3.0     # PPT 开启状态探测间隔 (只探测已运行实例, 绝不拉起进程)
# ── sherpa-onnx KWS 口令热词旁路 (连续语流中直接检出提示词, 不依赖断句结果) ──
KWS_MODEL_DIR = 'models/kws/sherpa-onnx-streaming-zipformer-zh-14M-2023-02-23'
KWS_KEYWORDS_FILE = 'models/kws/keywords.txt'  # 由绑定提示词自动生成
KWS_KEYWORDS_SCORE = 2.0       # 热词 boosting 分数 (越大越容易命中)
KWS_KEYWORDS_THRESHOLD = 0.25  # 触发概率阈值 (越大越难触发)
KWS_SPEAKER_MAX_AGE_S = 30     # 命中后允许复用最近说话人识别的时长 (与会话平滑一致)
# ── sherpa-onnx 流式 Paraformer 实时字幕旁路 (2pass pass-1, CPU; 段尾 SenseVoice 仍为最终文本) ──
PARA_STREAM_MODEL_DIR = 'models/paraformer-streaming-sherpa/sherpa-onnx-streaming-paraformer-bilingual-zh-en'
# sherpa-onnx 旁路 (KWS/流式字幕) 推理后端。注意: PyPI 官方 wheel 只编译了
# CPU (实测 provider='cuda' 会警告并回退); 要用 GPU 需换装 k2-fsa GitHub
# release 的 cu121/cu124 wheel。两个模型 RTF 0.013/0.053, CPU 已 >18 倍实时,
# 且 GPU 会与 SenseVoice 的 CUDA 突发推理争抢 —— 默认 CPU 是刻意选择。
SHERPA_PROVIDER = 'cpu'
# 浏览器通道 VAD 参数的唯一来源: /api/vad_params 下发给前端 (app.js 不再自带副本)
BROWSER_VAD_SILENCE_MS = 300    # 静音多久断句
BROWSER_VAD_MIN_SPEECH_MS = 200  # 最短语音时长
BROWSER_VAD_MAX_SPEECH_MS = 8000  # 最长语音强制断句
# 长段内部分句再分发: 连续语流下端点检测会把多句粘成一段(口令延迟到整段
# 结束才执行、多遍口令只算一次、混入他人语音拖垮声纹), 分发前按内部
# >=UTTERANCE_SPLIT_GAP_S 的静音中点切开, 逐句独立走 ASR+声纹+匹配。
UTTERANCE_SPLIT_MIN_S = 3.0     # 段长达到该值才做内部分句
UTTERANCE_SPLIT_GAP_S = 0.4     # 内部静音 >= 该值视为句界

# ── Speaker verification ──────────────────────────────────────
DEFAULT_SIMILARITY_THRESHOLD = 0.50
# AS-Norm 相对分门限: 最高分须比其余用户得分均值高该倍数 σ 才接受。
# 绝对余弦阈值随通道/距离/增益漂移失效, 相对分对此不敏感。
# 2.5 → 2.0 (2026-09-10): 日志实测短口令在 4 人 cohort 下 z 中位数仅 ~1.8,
# 真实注册用户的口令大量落在 2.0~2.5 被误拒 (被拒者 raw 中位 0.46, 远超绝对阈值)。
ASNORM_Z_THRESHOLD = 2.0
AS_NORM_HARD_GATE = False  # False=近平手(AS-Norm 不过)时按最高置信归属, 音色接近的
                           # 用户对不再整句拒绝; True=整句拒绝(宁可不发不发错)。
                           # 关掉硬门后防误触依赖绝对阈值, 建议把相似度阈值滑条调到 ~0.40
# 注册用户少于该值时协 cohorts 无区分度, 跳过 AS-Norm 门(仅绝对阈值)
ASNORM_MIN_USERS = 3
# AS-Norm cohort 先验收缩强度 (等效先验样本数): 小 cohort(3~5人)的均值/方差
# 估计噪声大, 用注册嵌入间的互 impostor 分布做收缩稳定。0=关闭收缩。
ASNORM_PRIOR_STRENGTH = 2.0
# 边际声纹分救回: 绝对阈值下方该范围内, 且文本强命中"仅该用户绑定"的
# 提示词时放行(共享提示词无法定归属, 不救回)
SPEAKER_RESCUE_MARGIN = 0.10
# 多嵌入打分: 每用户留档的逐样本嵌入上限(第0行恒为质心, 兼容旧单张量文件)
VP_STORED_SAMPLES_MAX = 20
VP_ROW_DOMAIN_SHORT_S = 4.0   # 逐样本域分界: <4s 短口令域 / ≥4s 长段域 (识别按语句时长选同域行)
# 增强 EMA: 新数据固定占比(旧逻辑按累计数加权, 双计数 bug 致逐轮减半失效)
ENHANCE_NEW_SHARE = 0.20
# 增强安全门: 新嵌入与现有质心的平均余弦低于该值时拒绝(疑非本人/坏音频)
ENHANCE_MIN_CENTROID_SIM = 0.20
# 注册后与其他用户质心交叉相似度超过该值时告警(易混淆)
CONFUSION_WARN_SIM = 0.40
CONFUSION_MIN_MARGIN = 0.10  # 混淆拒绝门(可分边距): 新素材每行的"对自己声纹池最高分"
                             # 减"对他人声纹池最高分"的平均边距低于此值才拒绝。
                             # 质心相似度不是可分性的可靠判据 (实测质心 0.70 的两个
                             # 不同人, 逐样本+分域打分边距可达 0.3, 必须放行)
# 真实环境噪声文件(存在时注册增强用其替代合成高斯噪声)
AMBIENT_NOISE_PATH = 'data/ambient_noise.wav'
# 自检页"红外自检"码表: 由自检界面在线增删并持久化 (data/selfcheck_ir.json),
# 与主系统 ir_codes 绑定库完全独立; 也可在下方预置初始码, 启动时若文件
# 尚不存在则以其初始化。每项 {"label": 按钮文案, "code": hex}
SELFCHECK_IR_CODES = []
# 会话平滑(仅演示模式): 连续同一说话人 streak 内, 阈值下方该裕度内接续
SESSION_SMOOTH_GAP_S = 30
SESSION_SMOOTH_MARGIN = 0.15
SESSION_SMOOTH_MIN_STREAK = 2

# ── Prompt matching thresholds ────────────────────────────────
FUZZY_MATCH_THRESHOLD = 0.7
PPT_FUZZY_MATCH_THRESHOLD = 0.8
# IR 发射防抖: 同一 (用户, 提示词) 在该秒数内重复命中时抑制第二次发射。
# 长时运行中回声/断句重叠导致的双发是最常见误发射来源。PPT 演示跳转不受限。
IR_DEBOUNCE_S = 2.5

# ── ThreadPool ────────────────────────────────────────────────
ASR_MAX_WORKERS = 4
ASR_LATENCY_TARGET_MS = 100

# ── Data directories (relative to project root) ───────────────
DATA_DIRS = ['data/voiceprints', 'data/train_samples', 'models']

# ── Model paths ───────────────────────────────────────────────
CAMPPLUS_MODEL_DIR = 'models/campplus'
ERES2NETV2_MODEL_DIR = 'models/eres2netv2'
ERES2NETV2_MODEL_FILE = 'eres2netv2_cn_common.ckpt'
SENSEVOICE_MODEL_DIR = 'models/sensevoice'
VOSK_MODEL_DIR = 'models/vosk/vosk-model-small-cn-0.22'
VOSK_FULL_MODEL_DIR = 'models/vosk/vosk-model-cn-0.22'
WESPEAKER_MODEL_DIR = 'models/wespeaker/voxceleb_resnet34'

# ── SenseVoice required files ─────────────────────────────────
SENSEVOICE_FILES = ["am.mvn", "embedding.npy", "sense-voice-encoder.onnx",
                    "chn_jpn_yue_eng_ko_spectok.bpe.model"]
SENSEVOICE_INT8_ENCODER = "sense-voice-encoder-int8.onnx"  # 量化版，CPU 快 3-4 倍

# ── Log / history limits ──────────────────────────────────────
LOG_QUEUE_MAXSIZE = 2000
MAX_LOG_ENTRIES = 500
MAX_TRANSCRIPT_ENTRIES = 500
MAX_EMIT_LOG_ENTRIES = 200
LOG_RETENTION_COUNT = 30  # logs/ 目录保留的最近运行日志数量

# ── Prompt cache TTL (seconds) ────────────────────────────────
PROMPT_CACHE_TTL = 30
PPT_CACHE_TTL = 30

# Explicit browser origins for both development entry points. No wildcard CORS.
CONTROL_ALLOWED_ORIGINS = [
    f"http://{host}:{port}" for host in ("localhost", "127.0.0.1")
    for port in (HTTP_PORT, MANUAL_HTTP_PORT)
] + [value.strip() for value in os.environ.get("HONGWAI_ALLOWED_ORIGINS", "").split(",") if value.strip()]

# Keep packaged models read-only while desktop runtime files live in user data.
if os.environ.get('HONGWAI_DESKTOP_DATA_DIR'):
    from pathlib import Path as _Path
    _model_root = _Path(__file__).absolute().parents[1]
    for _key, _value in list(globals().items()):
        if isinstance(_value, str) and _value.startswith('models/'):
            globals()[_key] = str(_model_root / _value)
    DATA_DIRS = [d for d in DATA_DIRS if d != 'models']
    KWS_KEYWORDS_FILE = 'data/kws-keywords.txt'
