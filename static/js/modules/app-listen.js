// --- VAD 和 相似度阈值 ---
const debouncedSetVad = debounce(async (value) => {
    await post('/api/set_vad_threshold', { value: parseInt(value) });
}, 300);
const debouncedSetSimilarity = debounce(async (value) => {
    await post('/api/set_similarity_threshold', { value: parseInt(value) });
}, 300);
const debouncedSetFuzzyMatch = debounce(async (value) => {
    await post('/api/set_fuzzy_match_threshold', { value: parseInt(value) });
}, 300);

async function updateVad(value) {
    document.getElementById('vad-value').innerText = value;
    // 更新前端 VAD 阈值（非线性映射，0-100 映射到 0-0.1）
    vadThreshold = Math.pow(value / 100, 2) * 0.1;
    console.debug(`VAD threshold updated: ${vadThreshold.toFixed(4)}`);
    debouncedSetVad(value);
}

async function updateSimilarity(value) {
    document.getElementById('similarity-value').innerText = value;
    debouncedSetSimilarity(value);
}

async function updateFuzzyMatch(value) {
    document.getElementById('fuzzy-value').innerText = value;
    debouncedSetFuzzyMatch(value);
}

// --- 清空转录 ---
async function clearTranscript() {
    await post('/api/clear_transcript', {});
    document.getElementById('transcript-content').innerHTML = '';
}

// --- 清空发射日志 ---
async function clearEmitLog() {
    await post('/api/clear_emit_log', {});
    document.getElementById('emit-log-content').innerHTML = '';
}

// --- 自动滚动到底部 ---
function scrollToBottom(elementId) {
    const el = document.getElementById(elementId);
    if (el) {
        el.scrollTop = el.scrollHeight;
    }
}

// --- 添加发射日志条目 ---
function addEmitLogEntry(data) {
    const box = document.getElementById('emit-log-content');
    if (!box) return;

    const entry = document.createElement('div');
    entry.className = `emit-entry ${data.success ? 'success' : 'failed'}`;

    const timestamp = new Date().toLocaleTimeString();
    const statusIcon = data.success ? '✅' : '❌';

    // 判断 TV2 切源与 PPT 动作
    const isTV2 = data.prompt && data.prompt.startsWith('[TV2]');
    const isPPT = data.prompt && data.prompt.startsWith('[PPT]');
    let statusText, actionInfo, labelName, cleanPrompt;

    if (isTV2) {
        statusText = data.success ? (data.prompt.includes('影子') ? 'TV2 影子测试（仅记日志）' : 'TV2 已切换') : 'TV2 切屏未执行';
        actionInfo = '';
        labelName = '动作';
        cleanPrompt = data.prompt.replace('[TV2] ', '');
    } else if (isPPT) {
        statusText = data.success ? 'PPT 已跳转' : 'PPT 跳转未执行';
        actionInfo = data.ir_bytes ? `<div>切换到: 第 ${escapeHtml(String(data.ir_bytes))} 页</div>` : '';
        labelName = '指令';
        cleanPrompt = data.prompt.replace('[PPT] ', '');
    } else {
        statusText = data.success ? '动作已执行' : '动作未执行';
        actionInfo = '';
        labelName = '关键词';
        cleanPrompt = data.prompt || '-';
    }

    entry.innerHTML = `
        <div>
            <span class="emit-time">[${timestamp}]</span>
            <span class="emit-status">${statusIcon} ${statusText}</span>
        </div>
        <div>
            讲者: <span class="emit-user">${escapeHtml(data.user || '-')}</span>
        </div>
        <div>
            ${labelName}: <span class="emit-prompt">${escapeHtml(cleanPrompt)}</span>
        </div>
        ${actionInfo}
        ${data.error ? `<div style="color:red">原因: ${escapeHtml(data.error)}</div>` : ''}
    `;

    // 插入到最前面（最新的在最上面）
    box.insertBefore(entry, box.firstChild);

    // 滚动到顶部显示最新日志
    box.scrollTop = 0;

    // 限制显示条目数量
    while (box.children.length > 30) {
        box.removeChild(box.lastChild);
    }
}

// --- 监听 ---
async function toggleListen() {
    const btn = document.getElementById('listen-btn');

    // 服务器录音模式也会置 isListening=true，因此仅凭 isListening 无法区分
    // "未监听"和"服务器录音中"——后者必须走启动分支（先停服务器录音），
    // 否则会误走停止分支把后端 is_listening 关掉，服务器录音被静默丢弃。
    if (!isListening || isServerListening) {
        // Stop server listening if active
        if (isServerListening) {
            document.getElementById('server-listen-btn').click();
            // 后端 stop_server_listen 要等采集线程结束（最长 ~3s），
            // 固定 300ms 可能没停完，start_listen 会被后置的停止覆盖
            const deadline = Date.now() + 5000;
            while (isServerListening && Date.now() < deadline) {
                await new Promise(r => setTimeout(r, 100));
            }
        }
        // Start listening
        btn.disabled = true;
        btn.innerText = '启动中...';

        try {
            // 先请求麦克风权限并初始化音频
            await initAudioStream();

            const res = await post('/api/start_listen', {});

            if (res.error) {
                throw new Error(res.error);
            }

            isListening = true;
            btn.innerText = '停止监听';
            btn.classList.add('danger');

            // 启动 VAD 处理循环
            startProcessingLoop();
        } catch (e) {
            console.error('启动监听失败:', e);

            let errorMsg = '无法启动监听: ' + e.message;

            if (e.name === 'NotFoundError') {
                errorMsg = '❌ 未找到麦克风设备！\n\n请检查：\n' +
                    '1. 电脑是否连接了麦克风\n' +
                    '2. 右键任务栏音量图标 → 声音设置 → 输入\n' +
                    '3. 确认有麦克风设备且正常工作\n' +
                    '4. 如果使用耳机麦克风，确保已插好\n' +
                    '5. 关闭其他可能占用麦克风的应用';
            } else if (e.name === 'NotAllowedError' || e.name === 'PermissionDeniedError') {
                errorMsg = '❌ 麦克风权限被拒绝！\n\n请检查：\n' +
                    '1. 点击地址栏左侧 🔒 图标\n' +
                    '2. 将麦克风设置为"允许"\n' +
                    '3. 刷新页面重试';
            }

            showToast(errorMsg, 'error');
            stopAudio();
            btn.innerText = '开始监听';
        } finally {
            btn.disabled = false;
        }
    } else {
        // Stop listening
        btn.disabled = true;
        isListening = false;

        // 停止处理循环
        if (processingInterval) {
            trackedClearInterval(processingInterval);
            processingInterval = null;
        }

        try {
            await post('/api/stop_listen', {});
        } catch (e) {
            console.error('Failed to notify server:', e);
        }

        stopAudio();
        btn.innerText = '开始监听';
        btn.classList.remove('danger', 'btn-state-on', 'btn-state-live');
        btn.disabled = false;
    }
}

// 服务器端录音模式（不受浏览器最小化影响）
let isServerListening = false;
let serverVolumeInterval = null;

async function toggleServerListen() {
    const btn = document.getElementById('server-listen-btn');
    if (!isServerListening) {
        // Stop browser listening if active
        if (isListening) {
            const browserBtn = document.getElementById('listen-btn');
            if (browserBtn) { browserBtn.click(); await new Promise(r => setTimeout(r, 300)); }
        }
        btn.disabled = true;
        btn.innerText = '启动中...';
        try {
            const res = await post('/api/start_server_listen', {});
            if (res.error) throw new Error(res.error);
            isServerListening = true;
            isListening = true;
            btn.innerText = '● 正在收音（点此停止）';
            btn.classList.remove('danger');
            btn.classList.add('btn-state-live');
            if (logFetchInterval) trackedClearInterval(logFetchInterval);
            logFetchInterval = trackedSetInterval(fetchLogs, 300);
            serverVolumeInterval = trackedSetInterval(async () => {
                try {
                    const r = await fetch('/api/server_volume');
                    if (r.ok) {
                        const d = await r.json();
                        const meter = document.getElementById('mic-meter');
                        if (meter) meter.style.width = d.volume + '%';
                    }
                } catch (e) {}
            }, 200);
        } catch (e) {
            showToast('服务器录音启动失败: ' + e.message + '（需安装 sounddevice）', 'error');
            btn.innerText = '🎙 开始收音';
            btn.classList.remove('danger', 'btn-state-on', 'btn-state-live');
        } finally {
            btn.disabled = false;
        }
    } else {
        btn.disabled = true;
        if (serverVolumeInterval) {
            trackedClearInterval(serverVolumeInterval);
            serverVolumeInterval = null;
        }
        // Restore normal log polling speed
        if (logFetchInterval) {
            trackedClearInterval(logFetchInterval);
            logFetchInterval = null;
        }
        logFetchInterval = trackedSetInterval(fetchLogs, 1000);
        const meter = document.getElementById('mic-meter');
        if (meter) meter.style.width = '0%';
        try {
            await post('/api/stop_server_listen', {});
        } catch (e) { }
        isServerListening = false;
        isListening = false;
        btn.innerText = '服务器录音';
        btn.classList.remove('danger', 'btn-state-on', 'btn-state-live');
        btn.disabled = false;
    }
}

// 初始化音频流（获取麦克风权限）
async function initAudioStream() {
    // 兼容性检查
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        throw new Error('浏览器不支持麦克风访问，请使用 Chrome 或 Edge');
    }

    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    if (!AudioContextClass) {
        throw new Error('浏览器不支持 AudioContext');
    }

    // 请求麦克风权限 - 使用宽松参数以兼容更多设备
    console.debug('请求麦克风权限...');

    // 先尝试获取设备列表
    try {
        const devices = await navigator.mediaDevices.enumerateDevices();
        const audioInputs = devices.filter(d => d.kind === 'audioinput');
        console.debug('可用麦克风设备:', audioInputs.length);
        audioInputs.forEach((d, i) => console.debug(`  ${i}: ${d.label || '未知设备'}`));

        if (audioInputs.length === 0) {
            throw new Error('未检测到麦克风设备，请检查麦克风是否连接');
        }
    } catch (e) {
        console.warn('无法枚举设备:', e);
    }

    // 使用最基本的音频约束，让浏览器自动选择
    try {
        continuousStream = await navigator.mediaDevices.getUserMedia(micMediaConstraints({
            audio: {
                echoCancellation: true,
                noiseSuppression: true,
                autoGainControl: true
            }
        }));
    } catch (e) {
        console.warn('带约束请求失败，尝试最简模式:', e);
        // 如果失败，使用最简单的请求
        continuousStream = await navigator.mediaDevices.getUserMedia(micMediaConstraints({ audio: true }));
    }

    console.debug('麦克风权限已获取');

    // 创建音频上下文 - 不强制指定采样率
    continuousContext = new AudioContextClass();

    console.debug('音频上下文已创建，采样率:', continuousContext.sampleRate);
}

function stopAudio() {
    try {
        // 停止旧的音频处理器（如果有）
        if (scriptProcessor) {
            scriptProcessor.disconnect();
            scriptProcessor = null;
        }
        if (mediaStream) {
            mediaStream.getTracks().forEach(t => t.stop());
            mediaStream = null;
        }
        if (audioContext && audioContext.state !== 'closed') {
            audioContext.close();
        }
        audioContext = null;

        if (wavDecodeContext && wavDecodeContext.state !== 'closed') {
            wavDecodeContext.close();
        }
        wavDecodeContext = null;

        // 停止 VAD 连续录音
        stopContinuousRecording();
    } catch (e) {
        console.error('Error stopping audio:', e);
    }

    // 重置音量条
    const meter = document.getElementById('mic-meter');
    if (meter) {
        meter.style.width = '0%';
    }
}

// --- VAD 智能分段录音相关变量 ---
let continuousStream = null;
let continuousContext = null;
let continuousProcessor = null;
let isProcessing = false;
let consecutiveErrors = 0;
let processingInterval;
let backgroundMode = false;
let backgroundRecorder = null;

// 注: VAD 状态变量定义在下方 MediaRecorder 区域（isCurrentlySpeaking等）
let vadThreshold = 0.01;        // VAD 阈值（可通过滑块调节）

// --- 静音保活：防止浏览器节流后台标签页 ---
let keepAliveAudio = null;

function startKeepAlive() {
    if (keepAliveAudio) return;
    // 生成 1 秒"不可感噪音"WAV：纯静音(恒定128)会被 Edge/Chrome 视为无音频输出，
    // 标签页因此不豁免休眠/冻结；低幅噪声(-36dBFS)人耳不可闻但能让浏览器
    // 将标签页标记为"正在播放音频"，从而豁免标签页休眠
    const sr = 8000, n = sr;
    const buf = new ArrayBuffer(44 + n);
    const d = new DataView(buf);
    const s = (o, v) => { for (let i = 0; i < v.length; i++) d.setUint8(o + i, v.charCodeAt(i)); };
    s(0, 'RIFF'); d.setUint32(4, 36 + n, true); s(8, 'WAVE');
    s(12, 'fmt '); d.setUint32(16, 16, true); d.setUint16(20, 1, true);
    d.setUint16(22, 1, true); d.setUint32(24, sr, true);
    d.setUint32(28, sr, true); d.setUint16(32, 1, true); d.setUint16(34, 8, true);
    s(36, 'data'); d.setUint32(40, n, true);
    for (let i = 0; i < n; i++) d.setUint8(44 + i, 128 + Math.round(Math.random() * 6 - 3));
    const url = URL.createObjectURL(new Blob([buf], { type: 'audio/wav' }));
    keepAliveAudio = new Audio(url);
    keepAliveAudio.loop = true;
    keepAliveAudio.volume = 0.05;
    keepAliveAudio.play().catch(() => {});
}

// 轻量提示条（不打断操作，用于后台冻结等异步事件告知）
function showToast(message, type = 'info', duration = 5000) {
    const colors = { info: '#1e3a5f', success: '#14532d', warn: '#78350f', error: '#7a1f1f' };
    const t = document.createElement('div');
    t.textContent = message;
    t.style.cssText = 'position:fixed;bottom:24px;left:50%;transform:translateX(-50%);' +
        'z-index:99999;max-width:80vw;padding:10px 18px;border-radius:8px;' +
        `background:${colors[type] || colors.info};color:#fff;font-size:13px;line-height:1.6;` +
        'box-shadow:0 4px 16px rgba(0,0,0,.4);opacity:0;transition:opacity .3s;';
    document.body.appendChild(t);
    requestAnimationFrame(() => { t.style.opacity = '1'; });
    setTimeout(() => {
        t.style.opacity = '0';
        setTimeout(() => t.remove(), 400);
    }, duration);
}

function stopKeepAlive() {
    if (keepAliveAudio) {
        keepAliveAudio.pause();
        URL.revokeObjectURL(keepAliveAudio.src);
        keepAliveAudio = null;
    }
}

function startProcessingLoop() {
    // 静音保活：防止浏览器节流后台标签页
    startKeepAlive();

    // 连接 WebSocket 音频通道
    connectAudioWebSocket();

    // 清除之前的定时器
    if (processingInterval) {
        trackedClearInterval(processingInterval);
    }

    // 启动录音
    vadStarting = true;
    startVADRecording().catch(err => {
        console.error('Failed to start recording:', err);
        vadStarting = false;
    });

    // 心跳检查（每3秒）
    processingInterval = trackedSetInterval(() => {
        if (!isListening) {
            trackedClearInterval(processingInterval);
            processingInterval = null;
            stopContinuousRecording();
            return;
        }

        // 恢复 AudioContext
        if (continuousContext?.state === 'suspended') {
            continuousContext.resume().catch(() => { });
        }

        // 检查麦克风流
        if (continuousStream) {
            const tracks = continuousStream.getAudioTracks();
            if (tracks.length === 0 || tracks[0].readyState === 'ended') {
                console.warn('Microphone stream ended, restarting...');
                stopContinuousRecording();
                vadStarting = true;
                startVADRecording().catch(err => {
                    console.error('Restart failed:', err);
                    vadStarting = false;
                });
                return;
            }
        } else if (isListening) {
            // 流丢失，重新启动
            console.warn('Stream lost, restarting...');
            vadStarting = true;
            startVADRecording().catch(err => {
                console.error('Restart failed:', err);
                vadStarting = false;
            });
            return;
        }

        // 后台断流看门狗：后台录音块停滞超过15秒（非冻结的节流状态也会触发，
        // 只是频率降低），自动重建录音器；若是标签页被冻结则冻结期间无法运行，
        // 恢复后由此检测到并标记
        if (backgroundMode && isListening && lastBgChunkTime
            && Date.now() - lastBgChunkTime > 15000) {
            console.warn('[BG] Background audio stalled >15s, restarting recorder');
            bgFreezeDetected = true;
            if (backgroundRecorder) {
                try { if (backgroundRecorder.state !== 'inactive') backgroundRecorder.stop(); } catch (e) { }
                backgroundRecorder = null;
            }
            backgroundMode = false;  // 复位后 enterBackgroundMode 才会真正重建录音器
            enterBackgroundMode();
            lastBgChunkTime = Date.now();
        }

        // 确保 VAD 循环运行（后台模式下跳过，使用持续录音代替）
        if (!vadCheckInterval && isListening && !vadStarting && !backgroundMode) {
            console.warn('VAD loop stopped, restarting...');
            startVADLoop();
        }

        // 处理队列中的音频
        if (pendingAudioQueue.length > 0 && !isProcessingQueue) {
            processAudioQueue();
        }
    }, 3000);
}

// MediaRecorder 实例
let mediaRecorder = null;
let recordingChunks = [];
let lastRecordingDuration = 0;
let volumeAnalyser = null;
let volumeDataArray = null;
let volumeAnimationFrame = null;
let vadCheckInterval = null;
let vadStarting = false;
let audioSource = null;

// VAD 状态
let isCurrentlySpeaking = false;
let speechStartTime = 0;
let lastSpeechTime = 0;
let pendingAudioQueue = []; // 待处理音频队列
let isProcessingQueue = false;

// VAD 配置 - 默认值仅为兜底, 启动时从 /api/vad_params 拉取服务端配置覆盖
// (唯一来源在 app/config.py 的 BROWSER_VAD_*, 改参数去那里)
let VAD_SILENCE_THRESHOLD = 300;    // 静音持续多久后认为说话结束（毫秒）
let VAD_MIN_SPEECH_DURATION = 200;  // 最短语音时长（毫秒）
let VAD_MAX_SPEECH_DURATION = 8000; // 最长语音时长（毫秒）- 强制断句避免超长
const VAD_VOLUME_THRESHOLD = 8;     // 音量阈值（0-255）

// 拉取服务端 VAD 参数覆盖本地默认 (失败静默保留默认值)
async function applyVadParams() {
    try {
        const d = await getJSON('/api/vad_params');
        if (!d) return;
        if (d.silence_ms) VAD_SILENCE_THRESHOLD = d.silence_ms;
        if (d.min_speech_ms) VAD_MIN_SPEECH_DURATION = d.min_speech_ms;
        if (d.max_speech_ms) VAD_MAX_SPEECH_DURATION = d.max_speech_ms;
        console.debug('VAD 参数(服务端):', d.silence_ms, d.min_speech_ms, d.max_speech_ms);
    } catch (e) { /* 保留默认 */ }
}

// 启动稳定录音
async function startVADRecording() {
    try {
        // 获取麦克风
        if (!continuousStream) {
            continuousStream = await navigator.mediaDevices.getUserMedia(micMediaConstraints({
                audio: {
                    echoCancellation: true,
                    noiseSuppression: true,
                    autoGainControl: true
                }
            }));
        }

        // 创建 AudioContext
        if (!continuousContext || continuousContext.state === 'closed') {
            continuousContext = new (window.AudioContext || window.webkitAudioContext)();
        }

        if (continuousContext.state === 'suspended') {
            await continuousContext.resume();
        }

        // 设置音量分析
        audioSource = continuousContext.createMediaStreamSource(continuousStream);
        volumeAnalyser = continuousContext.createAnalyser();
        volumeAnalyser.fftSize = 512;
        volumeAnalyser.smoothingTimeConstant = 0.5;
        audioSource.connect(volumeAnalyser);
        volumeDataArray = new Uint8Array(volumeAnalyser.frequencyBinCount);

        // 开始音量显示
        updateVolumeMeter();

        // 创建 MediaRecorder
        const mimeType = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
            ? 'audio/webm;codecs=opus'
            : MediaRecorder.isTypeSupported('audio/webm')
                ? 'audio/webm'
                : 'audio/ogg';

        mediaRecorder = new MediaRecorder(continuousStream, {
            mimeType,
            audioBitsPerSecond: 128000
        });

        mediaRecorder.ondataavailable = (e) => {
            if (e.data.size > 0 && isListening) {
                recordingChunks.push(e.data);
            }
        };

        mediaRecorder.onstop = () => {
            if (recordingChunks.length > 0 && isListening) {
                if (lastRecordingDuration < VAD_MIN_SPEECH_DURATION) {
                    recordingChunks = [];
                    return;
                }
                const blob = new Blob(recordingChunks.slice(), { type: mimeType });
                recordingChunks = [];

                if (blob.size > 1000) {
                    // 队列封顶: 服务端停摆时防止每段 >100KB 的 blob 无限堆积
                    while (pendingAudioQueue.length >= 8) pendingAudioQueue.shift();
                    pendingAudioQueue.push(blob);
                    processAudioQueue();
                }
            } else {
                recordingChunks = [];
            }
        };

        mediaRecorder.onerror = (e) => {
            console.error('MediaRecorder error:', e);
        };

        console.debug('🎤 Recording system started:', mimeType);

        // 启动 VAD 循环
        startVADLoop();
        vadStarting = false;

    } catch (e) {
        console.error('Failed to start recording:', e);
        vadStarting = false;
        throw e;
    }
}

// 处理音频队列（串行处理，避免并发）
let processingQueuePromise = null;

async function processAudioQueue() {
    if (processingQueuePromise) {
        // Already processing, wait for it to finish
        return processingQueuePromise;
    }

    if (pendingAudioQueue.length === 0) {
        return;
    }

    processingQueuePromise = (async () => {
        try {
            while (pendingAudioQueue.length > 0 && isListening) {
                const blob = pendingAudioQueue.shift();
                try {
                    await processRecordedAudio(blob);
                } catch (e) {
                    console.error('Queue processing error:', e);
                }
                // 短暂延迟，避免请求过快
                await new Promise(r => setTimeout(r, 50));
            }
        } finally {
            processingQueuePromise = null;
        }
    })();

    return processingQueuePromise;
}

// VAD 检测循环
function startVADLoop() {
    // 防止重复调用时泄漏旧定时器
    if (vadCheckInterval) {
        trackedClearInterval(vadCheckInterval);
        vadCheckInterval = null;
    }
    isCurrentlySpeaking = false;
    speechStartTime = 0;
    lastSpeechTime = 0;

    // 获取 VAD 阈值
    let volumeThreshold = VAD_VOLUME_THRESHOLD;
    const vadSlider = document.getElementById('vad-slider');
    if (vadSlider) {
        volumeThreshold = 8 + (vadSlider.value / 100) * 40;
    }

    vadCheckInterval = trackedSetInterval(() => {
        if (!isListening || !volumeAnalyser) return;

        // 恢复被暂停的 AudioContext
        if (continuousContext?.state === 'suspended') {
            continuousContext.resume().catch(() => { });
            return;
        }

        // 获取音量
        volumeAnalyser.getByteFrequencyData(volumeDataArray);
        let sum = 0;
        for (let i = 0; i < volumeDataArray.length; i++) {
            sum += volumeDataArray[i];
        }
        const avgVolume = sum / volumeDataArray.length;
        const now = Date.now();

        // 最长语音强制断句: 必须每 tick 检查。原先放在"音量低于阈值"分支里,
        // 连续说话(音量始终超阈值)时永不进入该分支 → 长句从不断句, 直到
        // 说话人自己停顿才整段送出
        if (isCurrentlySpeaking && speechStartTime
                && now - speechStartTime > VAD_MAX_SPEECH_DURATION) {
            isCurrentlySpeaking = false;
            if (mediaRecorder?.state === 'recording') {
                try {
                    lastRecordingDuration = now - speechStartTime;
                    mediaRecorder.stop();
                    console.debug(`⏱ Speech max duration reached, forced break (${lastRecordingDuration}ms)`);
                } catch (e) {
                    console.error('Stop recording failed:', e);
                }
            }
            speechStartTime = 0;
            return;
        }

        if (avgVolume > volumeThreshold) {
            // 检测到声音
            lastSpeechTime = now;

            if (!isCurrentlySpeaking) {
                isCurrentlySpeaking = true;
                speechStartTime = now;

                // 开始录音
                if (mediaRecorder?.state === 'inactive') {
                    try {
                        mediaRecorder.start(200);
                        console.debug('🎤 Speech started');
                    } catch (e) {
                        console.error('Start recording failed:', e);
                    }
                }
            }
        } else if (isCurrentlySpeaking) {
            // 静音期间
            const silenceDuration = now - lastSpeechTime;
            const speechDuration = now - speechStartTime;

            if (silenceDuration > VAD_SILENCE_THRESHOLD || speechDuration > VAD_MAX_SPEECH_DURATION) {
                isCurrentlySpeaking = false;

                // 停止录音
                if (mediaRecorder?.state === 'recording') {
                    try {
                        lastRecordingDuration = speechDuration;
                        mediaRecorder.stop();
                        console.debug(`🔇 Speech ended (${speechDuration}ms)`);
                    } catch (e) {
                        console.error('Stop recording failed:', e);
                    }
                }
                speechStartTime = 0;
            }
        }
    }, 60);
}

// 更新音量显示
function updateVolumeMeter() {
    if (!volumeAnalyser || !isListening) {
        volumeAnimationFrame = null;
        return;
    }

    volumeAnalyser.getByteFrequencyData(volumeDataArray);

    let sum = 0;
    for (let i = 0; i < volumeDataArray.length; i++) {
        sum += volumeDataArray[i];
    }
    const average = sum / volumeDataArray.length;

    const meter = document.getElementById('mic-meter');
    if (meter) {
        meter.style.width = Math.min(100, average / 128 * 100) + '%';
    }

    volumeAnimationFrame = requestAnimationFrame(updateVolumeMeter);
}

// 处理录制的音频
async function processRecordedAudio(blob, alreadyWav = false) {
    // Wait if still processing previous audio instead of dropping the blob
    while (isProcessing && isListening) {
        await new Promise(r => setTimeout(r, 50));
    }
    if (!isListening) return;

    isProcessing = true;

    try {
        const wavBlob = alreadyWav ? blob : await convertToWav(blob);
        console.debug(`Processing audio segment (${(wavBlob.size / 1024).toFixed(1)} KB WAV)`);

        // WebSocket 优先传输（无需 base64 编解码，延迟更低）
        if (useWebSocket) {
            const sent = await sendAudioViaWebSocket(wavBlob);
            if (sent) {
                isProcessing = false;
                return; // 响应通过 WS onmessage 回调处理
            }
            console.debug('WebSocket send failed, falling back to HTTP');
        }

        // HTTP 回退
        const base64 = await blobToBase64Raw(wavBlob);
        const res = await post('/api/process_audio', { audio: base64 }, 15000);

        if (res.error) {
            console.error('API error:', res.error);
            consecutiveErrors++;
            return;
        }

        consecutiveErrors = 0;

        // Transcript display is handled by logWebSocket via _ws_push("transcript").
        // Don't call handleTranscriptResult here to avoid duplicates.

    } catch (e) {
        console.error('Processing error:', e);
        consecutiveErrors++;
    } finally {
        isProcessing = false;
    }
}

// 解码任意音频 Blob 为 16kHz 单声道 PCM（Float32Array）
async function decodeBlobToPcm(blob) {
    // Reuse a single AudioContext for decoding (avoid browser limit)
    if (!wavDecodeContext || wavDecodeContext.state === 'closed') {
        wavDecodeContext = new (window.AudioContext || window.webkitAudioContext)();
    }
    const ctx = wavDecodeContext;
    if (ctx.state === 'suspended') {
        await ctx.resume().catch(() => {});
    }

    const arrayBuffer = await blob.arrayBuffer();
    const audioBuffer = await ctx.decodeAudioData(arrayBuffer);

    // 重采样到 16kHz
    const targetSampleRate = 16000;
    const offlineContext = new OfflineAudioContext(
        1, // 单声道
        Math.ceil(audioBuffer.duration * targetSampleRate),
        targetSampleRate
    );

    const source = offlineContext.createBufferSource();
    source.buffer = audioBuffer;
    source.connect(offlineContext.destination);
    source.start();

    const renderedBuffer = await offlineContext.startRendering();

    // Close OfflineAudioContext to free resources
    try {
        await offlineContext.close();
    } catch (e) {
        // Ignore close errors (some browsers don't support closing OfflineAudioContext)
    }

    return renderedBuffer.getChannelData(0);
}

// 将音频 Blob 转换为 WAV 格式
async function convertToWav(blob) {
    const samples = await decodeBlobToPcm(blob);
    return encodeWav(samples, 16000);
}

// Blob 转 base64（不去除前缀）
function blobToBase64Raw(blob) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onloadend = () => {
            const base64 = reader.result.split(',')[1];
            resolve(base64);
        };
        reader.onerror = reject;
        reader.readAsDataURL(blob);
    });
}

// --- 后台模式：浏览器标签页在后台时使用持续录音 + 服务端 VAD ---
// 冻结检测：Edge"标签页休眠/效率模式"会整体冻结标签页，所有 JS 停转，
// 录音静默中断。通过追踪最近一次音频块时间，在恢复运行后检测并告知用户。
let lastBgChunkTime = 0;
let bgFreezeDetected = false;

// --- 后台整句累积：1秒分片先解码为 PCM 做能量 VAD，语音段拼成整句再发送 ---
// 后台 setInterval 被节流无法跑常规 VAD 循环，但 MediaRecorder 分片回调
// 仍按 1 秒节奏触发，正好以分片为粒度断句。整句发送让服务端拿到完整
// 语段（声纹嵌入对 1 秒碎片的相似度远低于整句，ASR 也更准）。
let bgUtteranceParts = [];      // 累积中的 16kHz PCM 分片 (Float32Array)
let bgUtteranceSamples = 0;     // 累积总样本数
let bgSpeaking = false;         // 当前句是否已出现语音分片
let bgSilenceChunks = 0;        // 句尾连续静音分片数

const BG_PCM_RATE = 16000;
const BG_SPEECH_RMS = 0.01;        // 分片 RMS 高于此值视为语音（浏览器有 AGC）
const BG_FLUSH_SILENCE_CHUNKS = 2; // 连续 2 个静音分片（约2秒）判定说话结束
const BG_MAX_UTTERANCE_MS = 10000; // 整句最长 10s 强制发送
const BG_MIN_UTTERANCE_MS = 500;   // 短于此的累积直接丢弃（服务端也会过滤）

function bgChunkRms(samples) {
    let sum = 0;
    for (let i = 0; i < samples.length; i++) sum += samples[i] * samples[i];
    return Math.sqrt(sum / Math.max(1, samples.length));
}

// 同步取走累积缓冲后异步编码发送，避免与重置逻辑竞态
function bgFlushUtterance() {
    const parts = bgUtteranceParts;
    const total = bgUtteranceSamples;
    bgUtteranceParts = [];
    bgUtteranceSamples = 0;
    bgSpeaking = false;
    bgSilenceChunks = 0;
    if (total * 1000 / BG_PCM_RATE < BG_MIN_UTTERANCE_MS || !parts.length) return;
    const merged = new Float32Array(total);
    let off = 0;
    for (const seg of parts) { merged.set(seg, off); off += seg.length; }
    const wav = encodeWav(merged, BG_PCM_RATE);
    console.debug(`[BG] Utterance flushed: ${(total / BG_PCM_RATE).toFixed(1)}s`);
    processRecordedAudio(wav, true).catch(err => console.error('[BG] Flush error:', err));
}

function enterBackgroundMode() {
    // 上一次后台会话可能残留未发送的整句（如看门狗重建录音器），先发出去
    if (bgUtteranceSamples > 0 && isListening) bgFlushUtterance();
    if (backgroundMode || !isListening) return;
    backgroundMode = true;
    console.debug('[BG] Entering background mode - continuous recording');

    // 补一次保活播放（若此前被自动播放策略拦截，此时域名已有交互记录，通常可放行）
    if (keepAliveAudio && keepAliveAudio.paused) {
        keepAliveAudio.play().catch(() => {});
    }

    // 停止 VAD 循环（后台 setInterval 被节流，VAD 无效）
    if (vadCheckInterval) {
        trackedClearInterval(vadCheckInterval);
        vadCheckInterval = null;
    }

    // 停止 VAD 的 MediaRecorder（释放 stream 给后台录音器）
    if (mediaRecorder && mediaRecorder.state === 'recording') {
        try { mediaRecorder.stop(); } catch (e) { }
    }
    recordingChunks = [];

    // 启动持续 MediaRecorder，每1秒发一段音频给服务端
    try {
        const mimeType = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
            ? 'audio/webm;codecs=opus'
            : MediaRecorder.isTypeSupported('audio/webm')
                ? 'audio/webm'
                : 'audio/ogg';

        if (continuousStream && backgroundRecorder === null) {
            backgroundRecorder = new MediaRecorder(continuousStream, {
                mimeType,
                audioBitsPerSecond: 128000
            });

            backgroundRecorder.ondataavailable = async (e) => {
                if (!(e.data.size > 100) || !isListening || !backgroundMode) return;
                lastBgChunkTime = Date.now();
                try {
                    // 解码为 16kHz PCM，按分片粒度做能量 VAD 并累积整句
                    const samples = await decodeBlobToPcm(e.data);
                    if (!samples || !samples.length) return;
                    if (bgChunkRms(samples) >= BG_SPEECH_RMS) {
                        bgSpeaking = true;
                        bgSilenceChunks = 0;
                        bgUtteranceParts.push(samples);
                        bgUtteranceSamples += samples.length;
                    } else if (bgSpeaking) {
                        // 静音分片保留在句尾，贴近自然停顿（服务端/嵌入前 VAD 会再修剪）
                        bgSilenceChunks++;
                        bgUtteranceParts.push(samples);
                        bgUtteranceSamples += samples.length;
                        if (bgSilenceChunks >= BG_FLUSH_SILENCE_CHUNKS) {
                            bgFlushUtterance();
                        }
                    } // 未开口时的纯静音分片直接丢弃
                    if (bgUtteranceSamples
                            >= BG_MAX_UTTERANCE_MS * BG_PCM_RATE / 1000) {
                        bgFlushUtterance();
                    }
                } catch (err) {
                    console.error('[BG] Chunk assemble error:', err);
                }
            };

            backgroundRecorder.start(1000); // 每秒发送一段
            lastBgChunkTime = Date.now();
            console.debug('[BG] Background recorder started');
        }
    } catch (e) {
        console.error('[BG] Failed to start background recorder:', e);
    }
}

function exitBackgroundMode() {
    if (!backgroundMode) return;
    backgroundMode = false;
    console.debug('[BG] Exiting background mode - resuming VAD');

    // 回到前台前把累积中的整句发出去，避免丢尾
    bgFlushUtterance();

    // 停止后台持续录音
    if (backgroundRecorder) {
        try {
            if (backgroundRecorder.state !== 'inactive') {
                backgroundRecorder.stop();
            }
        } catch (e) { }
        backgroundRecorder = null;
    }

    // 恢复 AudioContext
    if (continuousContext?.state === 'suspended') {
        continuousContext.resume().catch(() => { });
    }

    // 重新启动客户端 VAD 循环（服务器录音模式没有 volumeAnalyser，跳过）
    if (isListening && !isServerListening && !vadCheckInterval) {
        startVADLoop();
    }

    // 回到前台：若检测到后台冻结中断，明确告知用户解决方案
    if (bgFreezeDetected) {
        bgFreezeDetected = false;
        showToast('⚠ 检测到浏览器在后台冻结了本页面，期间录音已中断。' +
            '解决：Edge 设置 → 系统和性能 → 将本站加入"永不休眠这些网站"，' +
            '或改用【服务器录音】（不受浏览器影响）', 10000);
    }
}

// 监听页面可见性变化
document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
        enterBackgroundMode();
    } else {
        exitBackgroundMode();
    }
});

// 停止连续录音
function stopContinuousRecording() {
    // 断开 WebSocket 音频通道
    disconnectAudioWebSocket();

    try {
        // 停止静音保活
        stopKeepAlive();

        // 停止 VAD 循环
        if (vadCheckInterval) {
            trackedClearInterval(vadCheckInterval);
            vadCheckInterval = null;
        }

        // 停止心跳检查
        if (processingInterval) {
            trackedClearInterval(processingInterval);
            processingInterval = null;
        }

        // 停止音量动画
        if (volumeAnimationFrame) {
            cancelAnimationFrame(volumeAnimationFrame);
            volumeAnimationFrame = null;
        }

        // 停止后台录音器（先发掉累积中的整句）
        backgroundMode = false;
        bgFlushUtterance();
        if (backgroundRecorder) {
            if (backgroundRecorder.state !== 'inactive') {
                try { backgroundRecorder.stop(); } catch (e) { }
            }
            backgroundRecorder = null;
        }

        // 停止 MediaRecorder
        if (mediaRecorder) {
            if (mediaRecorder.state !== 'inactive') {
                try { mediaRecorder.stop(); } catch (e) { }
            }
            mediaRecorder = null;
        }

        // 清空数据
        recordingChunks = [];
        pendingAudioQueue = [];
        isProcessingQueue = false;

        // 断开音频源
        if (audioSource) {
            try { audioSource.disconnect(); } catch (e) { }
            audioSource = null;
        }

        // 停止旧的 ScriptProcessor
        if (continuousProcessor) {
            try { continuousProcessor.disconnect(); } catch (e) { }
            continuousProcessor = null;
        }

        // 停止麦克风流
        if (continuousStream) {
            continuousStream.getTracks().forEach(t => t.stop());
            continuousStream = null;
        }

        // 关闭 AudioContext
        if (continuousContext && continuousContext.state !== 'closed') {
            try { continuousContext.close(); } catch (e) { }
        }
        continuousContext = null;

        // 重置状态
        volumeAnalyser = null;
        volumeDataArray = null;
        isCurrentlySpeaking = false;
        speechStartTime = 0;
        lastSpeechTime = 0;

        console.debug('Recording stopped');
    } catch (e) {
        console.error('Error stopping recording:', e);
    }
}

// 处理转录结果
function handleTranscriptResult(res) {
    if (res.text && res.text.trim() !== '') {
        const box = document.getElementById('transcript-content');
        if (!box) return;

        const p = document.createElement('div');
        p.className = 'transcript-entry';

        // 高亮匹配的提示词
        let displayText = res.text;
        if (res.matched_prompt) {
            displayText = highlightPrompt(res.text, res.matched_prompt);
        } else {
            displayText = highlightAllPrompts(res.text);
        }

        const timestamp = new Date().toLocaleTimeString();
        p.innerHTML = `<span class="time">[${timestamp}]</span> ${displayText}`;

        if (res.status === 'executed') {
            p.style.color = 'var(--success)';

            // 检查执行了哪些动作
            // 注意：发射日志由 /ws/logs 的 emit_log 推送渲染（后端 add_emit_log
            // 对每个动作都会推送），这里只生成内联摘要，否则会显示两条重复日志。
            const actions = res.actions || [];
            const actionTexts = [];

            actions.forEach(action => {
                if (action.type === 'TV2' && action.success) {
                    actionTexts.push(action.action === 'shadow' ? 'TV2 影子测试（仅记日志）' : 'TV2 已切换');
                }
                if (action.type === 'PPT' && action.success) {
                    actionTexts.push(`PPT跳转第${action.page}页`);
                }
            });

            if (actionTexts.length > 0) {
                p.innerHTML += ` <strong>→ ${actionTexts.join(' + ')} (${escapeHtml(res.user)})</strong>`;
            } else {
                p.innerHTML += ` <strong>→ 指令已执行 (${escapeHtml(res.user)})</strong>`;
            }
        } else if (res.status === 'tv2_off') {
            p.innerHTML += ' <strong>→ TV2 自动切屏已关闭</strong>';
        } else if (res.status === 'no_binding') {
            p.style.color = 'var(--warn)';
            p.innerHTML += ` <strong>→ 未绑定 TV2 视频源或 PPT</strong>`;
        } else if (res.user) {
            p.innerHTML += ` <span style="color:#888">(识别: ${escapeHtml(res.user)})</span>`;
        }

        box.prepend(p);

        // 滚动到顶部显示最新转录
        box.scrollTop = 0;

        // 限制显示条目数量
        while (box.children.length > 50) {
            box.removeChild(box.lastChild);
        }
    }
}

// --- 高亮提示词 ---
function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML.replace(/'/g, '&#39;').replace(/"/g, '&quot;');
}

function highlightPrompt(text, prompt) {
    if (!prompt) return escapeHtml(text);
    // 先转义 HTML，再进行高亮替换
    const safeText = escapeHtml(text);
    const safePrompt = escapeHtml(prompt);
    const regex = new RegExp(`(${escapeRegex(safePrompt)})`, 'gi');
    return safeText.replace(regex, '<span class="highlight-prompt">$1</span>');
}

function highlightAllPrompts(text) {
    // 先转义 HTML
    let result = escapeHtml(text);
    for (const prompt of allPrompts) {
        const safePrompt = escapeHtml(prompt);
        const regex = new RegExp(`(${escapeRegex(safePrompt)})`, 'gi');
        result = result.replace(regex, '<span class="highlight-prompt">$1</span>');
    }
    return result;
}

function escapeRegex(string) {
    return string.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

