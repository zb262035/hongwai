// static/js/app.js

// Global timer tracking for cleanup
const activeTimers = {
    intervals: new Set(),
    timeouts: new Set()
};

// Wrapped timer functions to track active timers
const trackedSetInterval = (fn, delay) => {
    const id = setInterval(fn, delay);
    activeTimers.intervals.add(id);
    return id;
};

const trackedSetTimeout = (fn, delay) => {
    const id = setTimeout(() => {
        fn();
        activeTimers.timeouts.delete(id);
    }, delay);
    activeTimers.timeouts.add(id);
    return id;
};

const trackedClearInterval = (id) => {
    clearInterval(id);
    activeTimers.intervals.delete(id);
};

const trackedClearTimeout = (id) => {
    clearTimeout(id);
    activeTimers.timeouts.delete(id);
};

// Cleanup all timers
function cleanupAllTimers() {
    activeTimers.intervals.forEach(id => clearInterval(id));
    activeTimers.timeouts.forEach(id => clearTimeout(id));
    activeTimers.intervals.clear();
    activeTimers.timeouts.clear();
}

// Debounce utility for slider API calls
function debounce(fn, delay) {
    let timer = null;
    return function(...args) {
        if (timer) clearTimeout(timer);
        timer = setTimeout(() => { timer = null; fn.apply(this, args); }, delay);
    };
}

let currentUser = null;
let currentPrompt = null;
let isListening = false;
let audioContext = null;
let wavDecodeContext = null;  // Reusable context for convertToWav
let mediaStream = null;
let scriptProcessor = null;
let audioSamples = []; // 用于声纹注册的样本
let allPrompts = []; // 所有用户的提示词，用于高亮
let logFetchInterval = null;

// --- WebSocket 音频传输 ---
let audioWebSocket = null;
let useWebSocket = false; // 是否使用 WebSocket 传输音频

function connectAudioWebSocket() {
    if (audioWebSocket && audioWebSocket.readyState === WebSocket.OPEN) return;
    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    audioWebSocket = new WebSocket(`${protocol}//${location.host}/ws/audio`);
    audioWebSocket.binaryType = 'arraybuffer';
    audioWebSocket.onopen = () => {
        console.debug('Audio WebSocket connected');
        useWebSocket = true;
    };
    audioWebSocket.onmessage = (event) => {
        try {
            const result = JSON.parse(event.data);
            // Transcript display is handled by logWebSocket via _ws_push("transcript").
            // Don't call handleTranscriptResult here to avoid duplicates.
        } catch (e) {
            console.error('WS parse error:', e);
        }
    };
    audioWebSocket.onclose = () => {
        console.debug('Audio WebSocket closed, falling back to HTTP');
        useWebSocket = false;
        audioWebSocket = null;
    };
    audioWebSocket.onerror = () => {
        useWebSocket = false;
    };
}

function disconnectAudioWebSocket() {
    if (audioWebSocket) {
        audioWebSocket.close();
        audioWebSocket = null;
    }
    useWebSocket = false;
}

async function sendAudioViaWebSocket(wavBlob) {
    if (!audioWebSocket || audioWebSocket.readyState !== WebSocket.OPEN) {
        return false;
    }
    const arrayBuffer = await wavBlob.arrayBuffer();
    audioWebSocket.send(arrayBuffer);
    return true;
}

// --- WebSocket 实时接收服务器录音结果 ---
let logWebSocket = null;
let logWsReconnectAttempts = 0;
const MAX_LOG_WS_RECONNECT = 10;

function connectLogWebSocket() {
    if (logWebSocket && logWebSocket.readyState === WebSocket.OPEN) return;
    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    logWebSocket = new WebSocket(`${protocol}//${location.host}/ws/logs`);
    logWebSocket.onmessage = (event) => {
        const lines = event.data.split('\n');
        for (const line of lines) {
            if (line.startsWith('\x00JSON:')) {
                try {
                    const msg = JSON.parse(line.substring(6));
                    if (msg.type === 'transcript' && msg.data) {
                        handleTranscriptResult(msg.data);
                    } else if (msg.type === 'live_text') {
                        // 流式字幕 (2pass pass-1): 句中实时增长, 句尾清空转正
                        const el = document.getElementById('live-caption');
                        if (el) {
                            const t = (msg.data && msg.data.text) || '';
                            el.textContent = t ? `⏳ ${t}` : '';
                            el.style.display = t ? 'block' : 'none';
                        }
                    } else if (msg.type === 'emit_log' && msg.data) {
                        // Map server field names to frontend expectations
                        const d = msg.data;
                        if (d.username && !d.user) d.user = d.username;
                        addEmitLogEntry(d);
                    }
                } catch (e) {
                    console.warn('Failed to parse log message:', line, e);
                }
            }
            // Plain log lines are ignored here (fetched via fetchLogs polling)
        }
    };
    logWebSocket.onopen = () => {
        logWsReconnectAttempts = 0; // Reset on successful connection
        console.debug('Log WebSocket connected');
    };
    logWebSocket.onclose = function (event) {
        // 只清理仍指向自己的引用 (旧 socket 的异步 onclose 不能抹掉新连接)
        if (logWebSocket !== null && logWebSocket !== this) return;
        logWebSocket = null;
        // Don't reconnect if closed normally (code 1000-1001)
        if (event.code === 1000 || event.code === 1001) {
            console.debug('Log WebSocket closed normally');
            return;
        }
        // Exponential backoff; 达到上限后转为 60s 慢速无限重试,
        // 避免服务器一次较长重启就永久退化为全量轮询
        if (logWsReconnectAttempts < MAX_LOG_WS_RECONNECT) {
            const delay = Math.min(5000 * Math.pow(1.5, logWsReconnectAttempts), 30000);
            logWsReconnectAttempts++;
            console.debug(`Log WebSocket reconnecting in ${delay}ms (attempt ${logWsReconnectAttempts})`);
            trackedSetTimeout(connectLogWebSocket, delay);
        } else {
            console.warn('Log WebSocket slow reconnecting in 60s');
            trackedSetTimeout(connectLogWebSocket, 60000);
        }
    };
    logWebSocket.onerror = (error) => {
        console.error('Log WebSocket error:', error);
    };
}

// --- 初始化 ---
document.addEventListener('DOMContentLoaded', () => {
    console.debug('App Initialized');
    refreshComPorts();
    loadUsers();
    loadSettings();
    loadAllPrompts();
    loadGpuStatus();
    loadASRModels();  // 加载 ASR 模型列表
    loadVoiceprintModels(); // 加载声纹模型列表
    refreshAmbientStatus(); // 环境音状态 (注册/增强数据增强用)
    refreshModelStates(); // 模型内存管理按钮状态
    applyVadParams();     // VAD 断句参数以服务端为准
    connectLogWebSocket(); // WebSocket 实时接收结果
    refreshBrowserMics();  // 浏览器麦克风列表（授权后显示名称）
    refreshServerMics();   // 服务器录音设备列表
    // 定时获取日志
    logFetchInterval = trackedSetInterval(fetchLogs, 1000);
});

// Cleanup on page unload
window.addEventListener('beforeunload', () => {
    cleanupAllTimers();
    if (logWebSocket) logWebSocket.close();
    if (audioWebSocket) audioWebSocket.close();
});

// --- GPU 状态 ---
async function loadGpuStatus() {
    try {
        const data = await getJSON('/api/gpu_status');
        if (!data) return;
        const el = document.getElementById('gpu-status');

        if (!el) return;

        let badgeText = '';
        let badgeClass = '';

        if (data.cuda_available && data.cuda_device) {
            badgeText = `GPU (${data.cuda_device})`;
            badgeClass = 'gpu';
        } else if (data.asr_gpu && data.asr_gpu.onnx_gpu) {
            badgeText = `GPU (${data.asr_gpu.onnx_provider || 'ONNX'})`;
            badgeClass = 'gpu';
        } else {
            badgeText = 'CPU';
            badgeClass = 'cpu';
        }

        el.textContent = badgeText;
        el.className = 'model-device-badge ' + badgeClass;

        // Update voiceprint device badge
        updateVpDeviceBadge();
        // Retry once after model loading finishes
        if (!data.voiceprint_loaded) {
            trackedSetTimeout(updateVpDeviceBadge, 5000);
        }

        // 显示详细信息
        console.debug('GPU Status:', data);
    } catch (e) {
        console.error('Failed to load GPU status:', e);
        const el = document.getElementById('gpu-status');
        if (el) {
            el.textContent = 'CPU';
            el.className = 'model-device-badge cpu';
        }
    }
}

// --- ASR 模型管理 ---
async function loadASRModels() {
    try {
        const data = await getJSON('/api/asr_models');
        if (!data) return;

        const select = document.getElementById('asr-model-select');
        const versionBadge = document.getElementById('model-version');
        const deviceBadge = document.getElementById('model-device');

        if (!select) return;

        select.innerHTML = '';

        const models = data.models || {};
        const current = data.current || {};

        // 填充模型选择下拉框
        for (const [modelId, info] of Object.entries(models)) {
            const opt = document.createElement('option');
            opt.value = modelId;

            // 显示模型名称和状态
            let label = info.name;
            if (!info.available) {
                label += ' (不可用)';
                opt.disabled = true;
            } else if (info.loaded) {
                label += ' ✓';
            }
            opt.innerText = label;

            // 选中当前模型
            if (modelId === current.model_id) {
                opt.selected = true;
            }

            select.appendChild(opt);
        }

        // 更新版本和设备徽章
        updateModelBadges(models, current.model_id);

        console.debug('ASR Models loaded:', data);
    } catch (e) {
        console.error('Failed to load ASR models:', e);
        const select = document.getElementById('asr-model-select');
        if (select) {
            select.innerHTML = '<option value="">加载失败</option>';
        }
    }
}

function updateModelBadges(models, currentModelId) {
    const versionBadge = document.getElementById('model-version');
    const deviceBadge = document.getElementById('model-device');

    if (!versionBadge || !deviceBadge) return;

    const currentModel = models[currentModelId];
    if (!currentModel) {
        versionBadge.innerText = '--';
        deviceBadge.innerText = '--';
        deviceBadge.className = 'model-device-badge';
        return;
    }

    // 版本徽章
    versionBadge.innerText = `v${currentModel.version}`;

    // 设备徽章：未加载时明确显示"未装载"，避免误解为仍在运行
    if (currentModel.loaded === false) {
        deviceBadge.innerText = '未装载';
        deviceBadge.className = 'model-device-badge loading';
        return;
    }

    // 设备徽章
    const device = currentModel.device || 'CPU';
    deviceBadge.innerText = device;

    if (device.toUpperCase().includes('GPU') || device.toUpperCase().includes('DML') || device.toUpperCase().includes('CUDA')) {
        deviceBadge.className = 'model-device-badge gpu';
    } else {
        deviceBadge.className = 'model-device-badge cpu';
    }
}

async function switchASRModel(modelId) {
    if (!modelId) return;

    const select = document.getElementById('asr-model-select');
    const versionBadge = document.getElementById('model-version');
    const deviceBadge = document.getElementById('model-device');

    // 显示加载状态
    if (deviceBadge) {
        deviceBadge.innerText = '切换中...';
        deviceBadge.className = 'model-device-badge loading';
    }

    try {
        const res = await post('/api/set_asr_model', { model_id: modelId });

        if (res.status === 'success') {
            console.debug('Model switched:', res);
            // 重新加载模型列表以更新状态
            await loadASRModels();
        } else {
            showToast('切换失败: ' + (res.error || res.message || '未知错误'), 'error');
            // 刷新以恢复原状态
            await loadASRModels();
        }
    } catch (e) {
        console.error('Failed to switch model:', e);
        showToast('切换失败: ' + e.message, 'error');
        await loadASRModels();
    }
}

// --- 声纹模型相关 ---
// 填充模型下拉框（供切换模型选择器和注册目标模型选择器共用）
function fillModelSelect(select, models, current) {
    select.innerHTML = '';
    for (const [id, info] of Object.entries(models)) {
        const opt = document.createElement('option');
        opt.value = id;
        // 已加载的模型在名称后显示 ✓（与转录模型下拉框一致）
        opt.text = info.name + (info.loaded ? ' ✓' : '');
        if (id === current) opt.selected = true;
        select.appendChild(opt);
    }
}

async function loadVoiceprintModels() {
    try {
        const data = await getJSON('/api/voiceprint_models');
        if (!data) return;

        const select = document.getElementById('voiceprint-model-select');
        if (!select) return;

        const models = data.models;
        const current = data.current_model;
        fillModelSelect(select, models, current);

        // 声纹注册面板的目标模型选择器：默认跟随当前激活模型
        const regSelect = document.getElementById('vp-register-model');
        if (regSelect) {
            fillModelSelect(regSelect, models, current);
        }
        if (currentUser) loadVoiceprintStatus(); // 刷新"已注册"标注

        // Update vp-device badge from voiceprint model info
        updateVpDeviceBadge();
        refreshModelStates();

        console.debug('Voiceprint Models loaded:', data);
    } catch (e) {
        console.error('Failed to load Voiceprint models:', e);
    }
}

async function updateVpDeviceBadge() {
    try {
        const res = await fetch('/api/gpu_status');
        if (!res.ok) return;
        const data = await res.json();
        const vpBadge = document.getElementById('vp-device');
        if (!vpBadge) return;
        if (data.voiceprint_loaded) {
            vpBadge.textContent = data.voiceprint_device === 'cuda' ? 'GPU' : 'CPU';
            vpBadge.className = 'model-device-badge ' + (data.voiceprint_device === 'cuda' ? 'gpu' : 'cpu');
        } else {
            vpBadge.textContent = '未装载';
            vpBadge.className = 'model-device-badge loading';
        }
    } catch (e) {}
}

// --- 录音设备选择 ---
// 浏览器麦克风：localStorage 记住选择；服务器麦克风：后端 settings 表
async function refreshBrowserMics() {
    const sel = document.getElementById('browser-mic-select');
    if (!sel || !navigator.mediaDevices?.enumerateDevices) return;
    try {
        const devices = await navigator.mediaDevices.enumerateDevices();
        const mics = devices.filter(d => d.kind === 'audioinput');
        const savedId = localStorage.getItem('browserMicId') || '';
        sel.innerHTML = '<option value="">系统默认</option>';
        mics.forEach((d, i) => {
            const opt = document.createElement('option');
            opt.value = d.deviceId;
            // 未授予麦克风权限前 label 为空
            opt.innerText = d.label || `麦克风 ${i + 1}`;
            if (d.deviceId === savedId) opt.selected = true;
            sel.appendChild(opt);
        });
    } catch (e) {
        console.error('Failed to enumerate browser mics:', e);
    }
}

function saveBrowserMic(deviceId) {
    localStorage.setItem('browserMicId', deviceId || '');
    console.debug('[录音设备] 浏览器麦克风:', deviceId || '系统默认');
    refreshBrowserMics();
    // 监听进行中麦克风流不会热切换，明确告知生效时机
    if (isListening && !isServerListening) {
        showToast('浏览器麦克风已切换，重启「开始监听」后生效', 5000);
    }
}

// 在媒体约束里附加设备选择（正式录音的 getUserMedia 统一走这里）
function micMediaConstraints(base) {
    const id = localStorage.getItem('browserMicId');
    const c = Object.assign({}, base);
    if (id) c.deviceId = { exact: id };
    return c;
}

// 服务器麦克风：默认只显示真实麦克风（过滤虚拟映射器），「全部」显示所有，
// 交互对齐 COM 口（绑定/解绑 + 状态行）
let _serverMicShowAll = false;

// 试音（流式）：实时音量，说完（静音600ms）自动结束，最长 8 秒
async function testBrowserMic() {
    const btn = document.getElementById('mic-test-btn');
    const meter = document.getElementById('mic-test-meter');
    const meterWrap = document.getElementById('mic-test-meter-wrap');
    const result = document.getElementById('mic-test-result');
    if (!btn || !meter) return;
    btn.disabled = true;
    btn.innerText = '试音中...';
    meter.style.width = '0%';
    if (meterWrap) meterWrap.style.display = 'inline-block';
    if (result) result.innerText = '请对着麦克风说话...';

    let stream, ctx;
    try {
        stream = await navigator.mediaDevices.getUserMedia(micMediaConstraints({ audio: true }));
        ctx = new (window.AudioContext || window.webkitAudioContext)();
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 512;
        ctx.createMediaStreamSource(stream).connect(analyser);
        const data = new Uint8Array(analyser.frequencyBinCount);

        const VAD_TH = 12, MAX_MS = 8000;
        let spoke = false, silence = 0, peak = 0, sum = 0, n = 0;
        const t0 = Date.now();
        await new Promise(resolve => {
            const loop = () => {
                analyser.getByteFrequencyData(data);
                let s = 0;
                for (let i = 0; i < data.length; i++) s += data[i];
                const avg = s / data.length;
                peak = Math.max(peak, avg);
                sum += avg; n++;
                meter.style.width = Math.min(100, avg * 2.5) + '%';
                if (avg > VAD_TH) { spoke = true; silence = 0; }
                else if (spoke) silence += 100;
                if ((spoke && silence >= 600) || Date.now() - t0 >= MAX_MS) resolve();
                else setTimeout(loop, 100);
            };
            loop();
        });

        const avgLevel = sum / Math.max(n, 1);
        let verdict, color;
        if (!spoke) { verdict = '❌ 未检测到声音——请检查麦克风选择和物理连接'; color = 'var(--danger)'; }
        else if (avgLevel < 8) { verdict = '⚠️ 音量偏小——建议靠近麦克风或调高系统输入音量'; color = 'var(--warn)'; }
        else { verdict = '✅ 声音清晰（平均 ' + avgLevel.toFixed(1) + '，峰值 ' + peak.toFixed(1) + '）'; color = 'var(--success)'; }
        if (result) {
            result.innerText = verdict;
            result.style.color = color;
        }
    } catch (e) {
        if (result) { result.innerText = '试音失败: ' + e.message; result.style.color = 'var(--danger)'; }
    } finally {
        stream?.getTracks().forEach(t => t.stop());
        ctx?.close().catch(() => {});
        meter.style.width = '0%';
        if (meterWrap) meterWrap.style.display = 'none';
        btn.disabled = false;
        btn.innerText = '试音';
        refreshBrowserMics();  // 授权后刷新设备真名
    }
}

