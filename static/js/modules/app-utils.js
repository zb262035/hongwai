// --- 录音函数 (WAV格式) ---
function recordAudioWav(duration) {
    return recordSegmentController(duration).promise;
}

// 可提前结束的分段录音控制器: 到 maxMs 自动停, stop() 立即停, 均产出 WAV blob
function recordSegmentController(maxMs) {
    let stopRequested = false;
    let stopFn = null;
    const ctrl = {
        promise: null,
        stop() { stopRequested = true; if (stopFn) stopFn(); },
        discarded: false,   // 放弃全部时置位, 抑制后续"无有效音频"提示
    };
    ctrl.promise = (async () => {
    // 兼容性检查
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        throw new Error('浏览器不支持麦克风访问，请使用 Chrome、Edge 或 Firefox');
    }

    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    if (!AudioContextClass) {
        throw new Error('浏览器不支持 AudioContext');
    }

    // 获取麦克风权限和流 - 使用渐进式降级策略
    let stream;

    // 策略1: 尝试带音频处理约束（但不强制采样率）
    try {
        console.debug('尝试获取麦克风（带音频处理）...');
        stream = await navigator.mediaDevices.getUserMedia(micMediaConstraints({
            audio: {
                echoCancellation: true,
                noiseSuppression: true,
                autoGainControl: true
            }
        }));
        console.debug('麦克风获取成功（带音频处理）');
    } catch (e1) {
        console.warn('带约束请求失败:', e1.message);

        // 策略2: 使用最简单的音频请求
        try {
            console.debug('尝试获取麦克风（最简模式）...');
            stream = await navigator.mediaDevices.getUserMedia(micMediaConstraints({ audio: true }));
            console.debug('麦克风获取成功（最简模式）');
        } catch (e2) {
            console.error('麦克风获取失败:', e2);

            // 提供详细的错误信息
            if (e2.name === 'NotFoundError' || e2.name === 'DevicesNotFoundError') {
                throw new Error('未找到麦克风设备！\n\n请检查：\n' +
                    '1. 电脑是否连接了麦克风\n' +
                    '2. 麦克风是否被其他应用占用\n' +
                    '3. 系统声音设置中麦克风是否正常');
            } else if (e2.name === 'NotAllowedError' || e2.name === 'PermissionDeniedError') {
                throw new Error('麦克风权限被拒绝！\n\n请检查：\n' +
                    '1. 点击地址栏左侧的 🔒 图标\n' +
                    '2. 将麦克风权限设置为"允许"\n' +
                    '3. 刷新页面后重试');
            } else if (e2.name === 'NotReadableError' || e2.name === 'TrackStartError') {
                throw new Error('麦克风被占用或无法读取！\n\n请检查：\n' +
                    '1. 关闭其他可能使用麦克风的应用（如微信、腾讯会议等）\n' +
                    '2. 检查系统音量混合器中麦克风是否静音\n' +
                    '3. 重启浏览器后重试');
            } else if (e2.name === 'OverconstrainedError') {
                throw new Error('麦克风不支持所需的音频格式！\n\n请尝试使用其他麦克风设备');
            } else {
                throw new Error('无法访问麦克风: ' + e2.message);
            }
        }
    }

    // 创建音频上下文，某些浏览器可能不支持直接设置采样率
    let recAudioContext;
    try {
        recAudioContext = new AudioContextClass({ sampleRate: 16000 });
    } catch (e) {
        // 如果不支持指定采样率，使用默认值
        recAudioContext = new AudioContextClass();
    }

    const actualSampleRate = recAudioContext.sampleRate;
    console.debug('录音采样率:', actualSampleRate);

    const source = recAudioContext.createMediaStreamSource(stream);
    const processor = recAudioContext.createScriptProcessor(4096, 1, 1);

    const chunks = [];

    return new Promise((resolve, reject) => {
        processor.onaudioprocess = (e) => {
            const channelData = e.inputBuffer.getChannelData(0);
            chunks.push(new Float32Array(channelData));
        };

        source.connect(processor);
        processor.connect(recAudioContext.destination);

        const finish = () => {
            try {
                processor.disconnect();
                source.disconnect();
                stream.getTracks().forEach(t => t.stop());
                recAudioContext.close();

                // 合并所有 chunks
                const totalLength = chunks.reduce((acc, chunk) => acc + chunk.length, 0);

                if (totalLength === 0) {
                    reject(new Error('未录制到音频数据'));
                    return;
                }

                const result = new Float32Array(totalLength);
                let offset = 0;
                for (const chunk of chunks) {
                    result.set(chunk, offset);
                    offset += chunk.length;
                }

                // 如果实际采样率不是16000，进行重采样（简单的降采样）
                let finalSamples = result;
                let finalSampleRate = actualSampleRate;

                if (actualSampleRate !== 16000) {
                    // 简单重采样到 16000Hz
                    const ratio = actualSampleRate / 16000;
                    const newLength = Math.floor(result.length / ratio);
                    finalSamples = new Float32Array(newLength);
                    for (let i = 0; i < newLength; i++) {
                        finalSamples[i] = result[Math.floor(i * ratio)];
                    }
                    finalSampleRate = 16000;
                }

                // 转换为 WAV blob
                const wavBlob = encodeWav(finalSamples, finalSampleRate);
                resolve(wavBlob);
            } catch (e) {
                reject(e);
            }
        };
        const timer = setTimeout(finish, maxMs);
        stopFn = () => { clearTimeout(timer); finish(); };
        if (stopRequested) stopFn();   // stop() 早于录音就绪: 立即收尾
        });
    })();
    return ctrl;
}

// --- WAV 编码 ---
function encodeWav(samples, sampleRate) {
    const buffer = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(buffer);

    // WAV header
    writeString(view, 0, 'RIFF');
    view.setUint32(4, 36 + samples.length * 2, true);
    writeString(view, 8, 'WAVE');
    writeString(view, 12, 'fmt ');
    view.setUint32(16, 16, true); // subchunk1 size
    view.setUint16(20, 1, true); // PCM format
    view.setUint16(22, 1, true); // mono channel
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true); // byte rate
    view.setUint16(32, 2, true); // block align
    view.setUint16(34, 16, true); // bits per sample
    writeString(view, 36, 'data');
    view.setUint32(40, samples.length * 2, true);

    // PCM data
    let offset = 44;
    for (let i = 0; i < samples.length; i++) {
        const s = Math.max(-1, Math.min(1, samples[i]));
        view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7FFF, true);
        offset += 2;
    }

    return new Blob([buffer], { type: 'audio/wav' });
}

function writeString(view, offset, string) {
    for (let i = 0; i < string.length; i++) {
        view.setUint8(offset + i, string.charCodeAt(i));
    }
}

// --- 绑定列表 ---

// --- 日志 ---
let lastLogSeq = null;  // /api/logs 增量拉取游标 (null = 尚未建立, 首次全量)

async function fetchLogs() {
    try {
        const logWsConnected = logWebSocket && logWebSocket.readyState === WebSocket.OPEN;
        const logsUrl = lastLogSeq != null ? `/api/logs?after=${lastLogSeq}` : '/api/logs';
        const requests = [fetch(logsUrl)];
        // Only poll transcript/emit logs via HTTP when WebSocket is disconnected (fallback)
        if (!logWsConnected) {
            requests.push(fetch('/api/get_transcript'));
            requests.push(fetch('/api/get_emit_logs'));
        }
        const responses = await Promise.all(requests);
        const logsRes = responses[0];
        const transcriptRes = logWsConnected ? null : responses[1];
        const emitRes = logWsConnected ? null : responses[2];

        // Update logs（seq 增量: 只传输新增条目; 无 seq 时退回顶部签名差量）
        if (logsRes.ok) {
            const data = await logsRes.json();
            const box = document.getElementById('log-content');
            const logs = data.logs || [];
            if (box && logs.length && logs[0].seq != null) {
                if (lastLogSeq == null) {
                    // 首次全量渲染, 上限 100 条控制 DOM 规模
                    box.innerHTML = '';
                    logs.slice(0, 100).forEach(log => {
                        const div = document.createElement('div');
                        div.innerText = `[${log.time || ''}] ${log.message || ''}`;
                        box.appendChild(div);
                    });
                } else {
                    // 增量前插 (logs 最新在前, 倒序 insertBefore 使最新保持在顶)
                    for (let k = logs.length - 1; k >= 0; k--) {
                        const div = document.createElement('div');
                        div.innerText = `[${logs[k].time || ''}] ${logs[k].message || ''}`;
                        box.insertBefore(div, box.firstChild);
                    }
                    while (box.children.length > 100) box.removeChild(box.lastChild);
                }
                if (data.last_seq != null) lastLogSeq = Math.max(lastLogSeq, data.last_seq);
                box.scrollTop = 0;
            } else if (box && logs.length) {
                // 旧服务端 (无 seq): 顶部签名差量回退
                const keyOf = l => `${l.time || ''}|${l.message || ''}`;
                const newTop = keyOf(logs[0]);
                if (box.dataset.lastTop !== newTop) {
                    const prevTop = box.dataset.lastTop;
                    let i = 0;
                    if (prevTop) {
                        while (i < logs.length && keyOf(logs[i]) !== prevTop) i++;
                    }
                    if (i > 0 && i <= 30) {
                        for (let k = i - 1; k >= 0; k--) {
                            const div = document.createElement('div');
                            div.innerText = `[${logs[k].time || ''}] ${logs[k].message || ''}`;
                            box.insertBefore(div, box.firstChild);
                        }
                    } else {
                        box.innerHTML = '';
                        logs.slice(0, 100).forEach(log => {
                            const div = document.createElement('div');
                            div.innerText = `[${log.time || ''}] ${log.message || ''}`;
                            box.appendChild(div);
                        });
                    }
                    while (box.children.length > 100) box.removeChild(box.lastChild);
                    box.dataset.lastTop = newTop;
                    box.scrollTop = 0;
                }
            }
        }
        // Update transcript (fallback when WebSocket is disconnected)
        if (transcriptRes && transcriptRes.ok) {
            const data = await transcriptRes.json();
            const entries = data.transcript || [];
            const box = document.getElementById('transcript-content');
            // entries 最新在前且服务端截断到固定条数，长度封顶后不再变化，
            // 因此用最新一条的签名做变更检测，而不是列表长度
            const signature = entries.length ? `${entries[0].time}|${entries[0].text || ''}` : '';
            if (box && entries.length > 0 && box.dataset.lastSig !== signature) {
                box.innerHTML = '';
                entries.forEach(entry => {
                    const div = document.createElement('div');
                    div.className = 'transcript-entry';
                    let displayText = entry.matched_prompt
                        ? highlightPrompt(entry.text, entry.matched_prompt)
                        : highlightAllPrompts(entry.text);
                    div.innerHTML = `<span class="time">[${entry.time || ''}]</span> ${displayText}`;

                    if (entry.status === 'executed') {
                        div.style.color = 'var(--success)';
                        const actions = entry.actions || [];
                        const actionTexts = [];
                        actions.forEach(action => {
                            if (action.type === 'IR' && action.success) actionTexts.push('红外发射');
                            if (action.type === 'PPT' && action.success) actionTexts.push(`PPT跳转第${action.page}页`);
                        });
                        if (actionTexts.length > 0) {
                            div.innerHTML += ` <strong>→ ${actionTexts.join(' + ')} (${escapeHtml(entry.user || '')})</strong>`;
                        } else {
                            div.innerHTML += ` <strong>→ 指令已执行 (${escapeHtml(entry.user || '')})</strong>`;
                        }
                    } else if (entry.status === 'no_binding') {
                        div.style.color = 'var(--warn)';
                        div.innerHTML += ` <strong>→ 未绑定红外码或PPT</strong>`;
                    } else if (entry.user) {
                        div.innerHTML += ` <span style="color:#888">(识别: ${escapeHtml(entry.user)})</span>`;
                    }
                    box.appendChild(div);
                });
                box.dataset.lastSig = signature;
            }
        }

        // Update emit logs (fallback when WebSocket is disconnected)
        if (emitRes && emitRes.ok) {
            const data = await emitRes.json();
            const entries = data.emit_logs || [];
            const box = document.getElementById('emit-log-content');
            const signature = entries.length ? `${entries[0].time}|${entries[0].prompt || ''}` : '';
            if (box && entries.length > 0 && box.dataset.lastSig !== signature) {
                box.innerHTML = '';
                // entries 最新在前；addEmitLogEntry 是插到顶部，所以按从旧到新
                // 的顺序渲染，最终最新的在最上面，与实时视图一致
                entries.slice().reverse().forEach(entry => {
                    if (entry.username && !entry.user) entry.user = entry.username;
                    addEmitLogEntry(entry);
                });
                box.dataset.lastSig = signature;
            }
        }
    } catch (e) {
        console.error('Failed to fetch logs:', e);
    }
}

// GET 请求统一助手: 返回 json 或 null(失败时 console.error)
async function getJSON(url, timeout = 10000) {
    try {
        const controller = new AbortController();
        const t = setTimeout(() => controller.abort(), timeout);
        const res = await fetch(url, { signal: controller.signal });
        clearTimeout(t);
        if (!res.ok) {
            console.error(`GET ${url} -> HTTP ${res.status}`);
            return null;
        }
        return await res.json();
    } catch (e) {
        console.error(`GET ${url} failed:`, e);
        return null;
    }
}

// --- Utils ---
async function post(url, data, timeout = 30000) {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), timeout);

    try {
        const res = await fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data),
            signal: controller.signal
        });
        clearTimeout(timeoutId);
        const json = await res.json();
        if (!res.ok) {
            return { error: json.detail || json.message || `HTTP ${res.status}` };
        }
        return json;
    } catch (e) {
        clearTimeout(timeoutId);
        if (e.name === 'AbortError') {
            console.error('Request timeout:', url);
            return { error: '请求超时' };
        }
        return { error: e.message };
    }
}

function blobToBase64(blob) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onloadend = () => {
            try {
                const base64 = reader.result.split(',')[1];
                resolve(base64);
            } catch (e) {
                reject(new Error('Failed to parse base64 data'));
            }
        };
        reader.onerror = () => reject(new Error('FileReader error: ' + reader.error));
        reader.readAsDataURL(blob);
    });
}

// ========== PPT 绑定功能 ==========

// 加载用户列表到 PPT 页面
async function loadPPTUsers() {
    console.debug('loadPPTUsers called');
    const select = document.getElementById('ppt-user-select');
    if (!select) {
        console.error('ppt-user-select element not found!');
        return;
    }

    try {
        const data = await getJSON('/api/users');
        if (!data) return;
        console.debug('Users data:', data);

        select.innerHTML = '<option value="">请选择用户...</option>';
        const users = data.users || [];
        users.forEach(user => {
            const opt = document.createElement('option');
            opt.value = user;
            opt.innerText = user;
            select.appendChild(opt);
        });
        console.debug('Users loaded successfully:', users.length);
    } catch (e) {
        console.error('Failed to load users for PPT:', e);
    }
}

// 刷新 PPT 状态
async function refreshPPTStatus() {
    try {
        const data = await getJSON('/api/ppt_status');
        if (!data) return;

        const indicator = document.getElementById('ppt-status-indicator');
        const text = document.getElementById('ppt-status-text');

        if (data.running) {
            if (data.slideshow_active) {
                indicator.className = 'status-dot slideshow';
                const clickInfo = (data.click_count != null) ? ` · 第${data.click_index || 0}/${data.click_count}步` : '';
                text.textContent = `放映中: ${data.presentation_name || 'PPT'} 第${data.current_slide || '?'}/${data.total_slides || '?'}页${clickInfo}`;
            } else if (data.presentation_name) {
                indicator.className = 'status-dot online';
                const page = data.current_slide ? ` 第${data.current_slide}/${data.total_slides || '?'}页` : '';
                text.textContent = `编辑模式: ${data.presentation_name} (${data.total_slides || '?'} 页)${page}`;
            } else if (data.error) {
                indicator.className = 'status-dot online';
                text.textContent = data.error;
            } else {
                indicator.className = 'status-dot online';
                text.textContent = `PPT 已运行，请打开演示文稿`;
            }
        } else {
            indicator.className = 'status-dot offline';
            if (data.error) {
                text.textContent = `⚪ PPT 未运行: ${data.error}`;
            } else {
                text.innerHTML = '⚪ PPT 未运行 - 请打开 PowerPoint/WPS 演示并加载文稿';
            }
        }
    } catch (e) {
        console.error('Failed to get PPT status:', e);
        const indicator = document.getElementById('ppt-status-indicator');
        const text = document.getElementById('ppt-status-text');
        if (indicator) indicator.className = 'status-dot offline';
        if (text) text.innerHTML = '❌ 无法获取 PPT 状态 - 请检查服务器连接';
    }
}

// 加载 PPT 绑定列表
let _pptBindRows = [];

// 关键词绑定表格（行内编辑，与用户管理页风格一致）
function onPPTUserChanged() {
    loadPresentationScript();
}

async function loadPPTBindings() {
    const tbody = document.getElementById('ppt-binding-list');
    const noBindings = document.getElementById('ppt-no-bindings');
    if (!tbody) return;
    const user = document.getElementById('ppt-user-select')?.value;
    if (!user) {
        tbody.innerHTML = '';
        if (noBindings) { noBindings.style.display = 'block'; noBindings.innerText = '请先选择用户'; }
        return;
    }
    try {
        const d = await getJSON(`/api/ppt_bindings/${user}`);
        if (!d) return;
        _pptBindRows = d.bindings || [];
        renderPPTBindings();
    } catch (e) { console.error(e); }
}

function renderPPTBindings() {
    const tbody = document.getElementById('ppt-binding-list');
    const noBindings = document.getElementById('ppt-no-bindings');
    if (!tbody) return;
    if (!_pptBindRows.length) {
        tbody.innerHTML = '';
        if (noBindings) { noBindings.style.display = 'block'; noBindings.innerText = '暂无绑定，请在上方添加'; }
        return;
    }
    if (noBindings) noBindings.style.display = 'none';
    const user = document.getElementById('ppt-user-select')?.value;
    tbody.innerHTML = '';
    _pptBindRows.forEach((row, i) => {
        const tr = document.createElement('tr');
        tr.innerHTML =
            `<td><strong>${escapeHtml(row.prompt)}</strong></td>` +
            `<td><input type="number" id="ppt-page-${i}" value="${row.page}" min="1" style="width:64px"></td>` +
            `<td><input type="number" id="ppt-click-${i}" value="${row.click || 0}" min="0" style="width:56px" title="动画步数，0=到页即止"></td>` +
            `<td style="white-space:nowrap">` +
            `<button onclick="savePPTBinding(${i})" class="primary small-btn">保存</button> ` +
            `<button onclick="testPPTBinding(${i})" class="secondary small-btn">测试</button> ` +
            `<button onclick="deletePPTBindingByIndex(${i})" class="danger small-btn" title="删除">✕</button>` +
            `</td>`;
        tbody.appendChild(tr);
    });
}

async function savePPTBinding(idx) {
    const row = _pptBindRows[idx];
    const user = document.getElementById('ppt-user-select')?.value;
    if (!row || !user) return;
    const page = parseInt(document.getElementById(`ppt-page-${idx}`)?.value);
    const click = parseInt(document.getElementById(`ppt-click-${idx}`)?.value) || 0;
    if (isNaN(page) || page < 1) { showToast('页码无效', 'warn'); return; }
    try {
        const res = await post('/api/add_ppt_binding', {
            username: user, prompt: row.prompt, page, click });
        if (res.status === 'success') {
            row.page = page; row.click = click;
            showToast(`「${row.prompt}」已保存`, 'success');
        } else {
            showToast('保存失败: ' + (res.error || res.detail || ''), 'error');
        }
    } catch (e) { showToast('保存失败: ' + e.message, 'error'); }
}

async function testPPTBinding(idx) {
    const row = _pptBindRows[idx];
    if (!row) return;
    try {
        const res = await post('/api/test_ppt_jump', {
            username: 'x', prompt: row.prompt, page: row.page, click: row.click || 0 });
        if (res.status === 'success') {
            showToast(`已跳到第 ${row.page} 页`, 'success');
        } else {
            showToast(res.error || res.detail || '跳转失败（需 PPT 放映中）', 'warn');
        }
    } catch (e) {
        showToast('跳转失败: ' + (e.message || '') + '（需 PPT 放映中）', 'warn');
    }
}

async function deletePPTBindingByIndex(idx) {
    const row = _pptBindRows[idx];
    const user = document.getElementById('ppt-user-select')?.value;
    if (!row || !user) return;
    if (!confirm(`删除绑定「${row.prompt}」？`)) return;
    try {
        const res = await post('/api/delete_ppt_binding', { username: user, prompt: row.prompt });
        if (res.status === 'success') loadPPTBindings();
        else showToast('删除失败', 'error');
    } catch (e) { showToast('删除失败: ' + e.message, 'error'); }
}

async function addPPTBinding() {
    const user = document.getElementById('ppt-user-select')?.value;
    const prompt = document.getElementById('ppt-new-prompt')?.value.trim();
    const page = parseInt(document.getElementById('ppt-new-page')?.value);
    const click = parseInt(document.getElementById('ppt-new-click')?.value) || 0;
    if (!user) { showToast('请先选择用户', 'warn'); return; }
    if (!prompt) { showToast('请输入提示词', 'warn'); return; }
    if (isNaN(page) || page < 1) { showToast('页码无效', 'warn'); return; }
    try {
        const res = await post('/api/add_ppt_binding', { username: user, prompt, page, click });
        if (res.status === 'success') {
            document.getElementById('ppt-new-prompt').value = '';
            document.getElementById('ppt-new-page').value = '';
            document.getElementById('ppt-new-click').value = '';
            showToast('绑定已添加', 'success');
            loadPPTBindings();
        } else {
            showToast('添加失败: ' + (res.error || res.detail || ''), 'error');
        }
    } catch (e) { showToast('添加失败: ' + e.message, 'error'); }
}

