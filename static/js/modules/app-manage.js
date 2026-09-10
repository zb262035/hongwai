// --- HTML 演示播放控制 ---
let _hctrlTimer = null;

// 嵌入片段跟随当前协议/域名: https(nginx) 访问时演示页必须引用同源 https 脚本,
// 否则被混合内容拦截; http/局域网IP/域名/端口变化也都自动适配
(function initHctrlSnippet() {
    const el = document.getElementById('hctrl-snippet');
    if (!el) return;
    el.textContent = '<script src="' + location.protocol + '//' + location.host
        + '/static/ppt-bridge.js?v=20260908a"><\/script>';
})();

async function refreshHtmlCtrl() {
    const dot = document.getElementById('hctrl-dot');
    const text = document.getElementById('hctrl-text');
    const pos = document.getElementById('hctrl-pos');
    try {
        const d = await getJSON('/api/html_ppt/status');
        if (!d) { if (text) text.innerText = '状态查询失败'; return; }
        if (d.connected) {
            if (dot) dot.className = 'status-dot online';
            if (text) text.innerText = '演示页已连接';
            if (pos) pos.innerText = d.page != null
                ? `第 ${d.page}${d.total_pages ? '/' + d.total_pages : ''} 页 · 第 ${d.step || 0} 步` : '';
        } else {
            if (dot) dot.className = 'status-dot offline';
            if (text) text.innerText = '演示页未连接';
            if (pos) pos.innerText = '';
        }
        // 页面停留期间 2s 轮询
        if (!_hctrlTimer) _hctrlTimer = trackedSetInterval(() => {
            if (document.getElementById('htmlctrl-page')?.style.display === 'none') {
                trackedClearInterval(_hctrlTimer); _hctrlTimer = null; return;
            }
            refreshHtmlCtrl();
        }, 2000);
    } catch (e) { console.error(e); }
}

async function hctrlStep(dir) {
    try {
        const res = await post('/api/html_ppt/step', { direction: dir });
        if (res.status !== 'success') showToast(res.error || res.detail || res.message || '操作失败', 'warn');
    } catch (e) { showToast('操作失败: ' + e.message, 'error'); }
    setTimeout(refreshHtmlCtrl, 400);
}

async function hctrlGoto() {
    const page = parseInt(document.getElementById('hctrl-page')?.value);
    const click = parseInt(document.getElementById('hctrl-click')?.value) || 0;
    if (isNaN(page) || page < 1) { showToast('请输入有效页码', 'warn'); return; }
    try {
        const res = await post('/api/html_ppt/goto', { page, click });
        if (res.status === 'success') showToast(res.message, 'success');
        else showToast(res.error || res.detail || '跳转失败', 'warn');
    } catch (e) { showToast('跳转失败: ' + e.message, 'error'); }
    setTimeout(refreshHtmlCtrl, 400);
}

function hctrlCopySnippet() {
    const el = document.getElementById('hctrl-snippet');
    if (!el) return;
    const text = el.innerText;
    if (navigator.clipboard?.writeText) {
        navigator.clipboard.writeText(text).then(() => showToast('已复制', 'success', 2000));
    } else {
        const ta = document.createElement('textarea');
        ta.value = text; document.body.appendChild(ta);
        ta.select(); document.execCommand('copy'); ta.remove();
        showToast('已复制', 'success', 2000);
    }
}

// --- 演示模式: 台词驱动帧级同步 ---
let _presPollTimer = null;

// --- 演示模式台词表格（可增删行、行内编辑、上下移序） ---
let _presRows = [];   // [{anchor,page,click}]

// 阈值 → 可容忍错字数估算: 相似度≈(字数-错字)/字数 → 错字≈字数×(1-阈值)
function presUpdateTolerance(i) {
    const tolEl = document.getElementById(`pres-tol-${i}`);
    const anchor = document.getElementById(`pres-anchor-${i}`)?.value || '';
    const th = parseFloat(document.getElementById(`pres-th-${i}`)?.value);
    if (!tolEl) return;
    // 归一化后的有效字数(与后端口径一致: 只留中英文和数字)
    const n = (anchor.replace(/[^一-龥a-zA-Z0-9]/g, '')).length;
    if (!n || isNaN(th)) { tolEl.innerText = ''; return; }
    const wrong = Math.floor(n * (1 - th));
    tolEl.innerText = wrong <= 0 ? `${n}字·需基本准确` : `${n}字·可错${wrong}字`;
}

function _presRenderTable() {
    const tbody = document.getElementById('pres-script-body');
    if (!tbody) return;
    tbody.innerHTML = '';
    if (!_presRows.length) {
        const tr = document.createElement('tr');
        tr.innerHTML = '<td colspan="5" style="color:var(--text-secondary)">暂无段落，点击下方「+ 添加一段」</td>';
        tbody.appendChild(tr);
        return;
    }
    _presRows.forEach((row, i) => {
        const tr = document.createElement('tr');
        tr.innerHTML =
            `<td><div style="display:flex;align-items:center;gap:6px"><span style="color:var(--text-tertiary);font-size:0.8rem;min-width:16px;text-align:right">${i + 1}</span>` +
            `<input type="text" id="pres-anchor-${i}" value="${escapeHtml(row.anchor)}" placeholder="如：系统架构分为三层"></div></td>` +
            `<td><input type="number" id="pres-page-${i}" value="${row.page}" min="1"></td>` +
            `<td><input type="number" id="pres-click-${i}" value="${row.click || 0}" min="0" title="动画步数，0=到页即止"></td>` +
            `<td><input type="number" id="pres-th-${i}" value="${row.threshold || 0.65}" min="0.3" max="1" step="0.05" title="该段独立匹配阈值，越低越容易命中">` +
            `<div id="pres-tol-${i}" style="font-size:0.72em;color:var(--text-secondary);margin-top:2px;white-space:nowrap"></div></td>` +
            `<td style="white-space:nowrap;text-align:right">` +
            `<a href="javascript:void(0)" onclick="presRowMove(${i},-1)" title="上移" style="text-decoration:none;padding:0 3px">↑</a>` +
            `<a href="javascript:void(0)" onclick="presRowMove(${i},1)" title="下移" style="text-decoration:none;padding:0 3px">↓</a>` +
            `<a href="javascript:void(0)" onclick="presRowDel(${i})" title="删除" style="color:var(--danger);padding:0 3px">✕</a>` +
            `</td>`;
        tbody.appendChild(tr);
        // 阈值/锚点变化时实时重算容差字数
        [`pres-anchor-${i}`, `pres-th-${i}`].forEach(id => {
            document.getElementById(id)?.addEventListener('input', () => presUpdateTolerance(i));
        });
        presUpdateTolerance(i);
    });
}

// 把当前各行输入框的值收进 _presRows（切行/保存前调用）
function _presCollect() {
    _presRows = _presRows.map((row, i) => ({
        anchor: (document.getElementById(`pres-anchor-${i}`)?.value ?? row.anchor).trim(),
        page: parseInt(document.getElementById(`pres-page-${i}`)?.value) || row.page,
        click: parseInt(document.getElementById(`pres-click-${i}`)?.value) || 0,
        threshold: parseFloat(document.getElementById(`pres-th-${i}`)?.value) || row.threshold || 0.65,
    }));
}

function addPresRow() {
    _presCollect();
    const last = _presRows[_presRows.length - 1];
    _presRows.push({ anchor: '', page: last ? last.page : 1, click: 0, threshold: last ? last.threshold : 0.65 });
    _presRenderTable();
    // 聚焦新行锚点输入
    const el = document.getElementById(`pres-anchor-${_presRows.length - 1}`);
    el?.focus();
}

function presRowDel(i) {
    _presCollect();
    _presRows.splice(i, 1);
    _presRenderTable();
}

function presRowMove(i, dir) {
    _presCollect();
    const j = i + dir;
    if (j < 0 || j >= _presRows.length) return;
    [_presRows[i], _presRows[j]] = [_presRows[j], _presRows[i]];
    _presRenderTable();
}

// 导入完整台词: 每行一段, "台词, 页码" 可选带页码, 不带则接序编号
function importPresLines() {
    const ta = document.getElementById('pres-import');
    if (!ta || !ta.value.trim()) { showToast('请先粘贴台词', 'warn'); return; }
    _presCollect();
    let nextPage = _presRows.length ? Math.max(..._presRows.map(r => r.page || 1)) : 0;
    let added = 0;
    for (const raw of ta.value.split('\n')) {
        const line = raw.trim();
        if (!line) continue;
        const parts = line.split(/[,，]/).map(s => s.trim());
        const anchor = parts[0];
        let page = parts.length > 1 ? parseInt(parts[1]) : NaN;
        if (isNaN(page)) page = ++nextPage; else nextPage = Math.max(nextPage, page);
        const click = parts.length > 2 ? (parseInt(parts[2]) || 0) : 0;
        if (!anchor) continue;
        _presRows.push({ anchor, page, click, threshold: 0.65 });
        added++;
    }
    ta.value = '';
    _presRenderTable();
    showToast(`已导入 ${added} 段（未保存，请点「保存」）`, 'success');
}

async function loadPresentationScript() {
    const user = document.getElementById('ppt-user-select')?.value;
    if (!user) {
        _presRows = [];
        _presRenderTable();
        return;
    }
    try {
        const d = await getJSON(`/api/presentation/script?username=${encodeURIComponent(user)}`);
        if (!d) return;
        _presRows = (d.segments || []).map(s => ({
            anchor: s.anchor, page: s.page, click: s.click,
            threshold: s.threshold || 0.65 }));
        _presRenderTable();
        const n = _presRows.length;
        showToast(n ? `已载入 ${n} 段台词` : '台词脚本为空，点击「+ 添加一段」开始', n ? 'info' : 'warn');
    } catch (e) { console.error(e); }
}

async function savePresentationScript() {
    _presCollect();
    const segments = [];
    for (let i = 0; i < _presRows.length; i++) {
        const r = _presRows[i];
        if (!r.anchor) { showToast(`第 ${i + 1} 段锚点台词为空`, 'error'); return; }
        if (isNaN(r.page) || r.page < 1) { showToast(`第 ${i + 1} 段页码无效`, 'error'); return; }
        if (!(r.threshold >= 0.3 && r.threshold <= 1.0)) { showToast(`第 ${i + 1} 段阈值须在 0.3~1.0`, 'error'); return; }
        segments.push(r);
    }
    if (!segments.length) { showToast('脚本为空', 'warn'); return; }
    const user = document.getElementById('ppt-user-select')?.value;
    if (!user) { showToast('请先选择用户', 'warn'); return; }
    try {
        const res = await post('/api/presentation/script', { username: user, segments });
        if (res.status === 'success') {
            showToast(res.message, 'success');
            refreshPresStatus();
        } else {
            showToast('保存失败: ' + (res.error || res.detail || ''), 'error');
        }
    } catch (e) { showToast('保存失败: ' + e.message, 'error'); }
}

async function startPresentation() {
    const user = document.getElementById('ppt-user-select')?.value || null;  // 空=多角色模式
    const window = parseInt(document.getElementById('pres-window')?.value ?? '2');
    const forwardOnly = document.getElementById('pres-forward')?.checked ?? true;
    try {
        const res = await post('/api/presentation/start',
            { username: user, position: 0, window, forward_only: forwardOnly });
        if (res.status === 'success') {
            showToast(res.message, 'success');
            refreshPresStatus();
        } else {
            showToast(res.error || res.detail || res.message || '启动失败', 'error');
        }
    } catch (e) { showToast('启动失败: ' + e.message, 'error'); }
}

async function stopPresentation() {
    try {
        await post('/api/presentation/stop', {});
        showToast('演示模式已结束', 'info');
        refreshPresStatus();
    } catch (e) { showToast('结束失败: ' + e.message, 'error'); }
}

// --- 排练生成脚本：转录流 + 翻页事件对齐，自动产出段落提案 ---
let _rehearsalTimer = null;

async function rehearsalStart() {
    const user = document.getElementById('ppt-user-select')?.value || null;
    try {
        const res = await post('/api/presentation/rehearsal/start', { username: user });
        if (res.status === 'success') {
            showToast(res.message, 'success');
            const sb = document.getElementById('rehearsal-start-btn');
            const eb = document.getElementById('rehearsal-stop-btn');
            if (sb) sb.disabled = true;
            if (eb) eb.disabled = false;
            if (!_rehearsalTimer) _rehearsalTimer = trackedSetInterval(rehearsalTick, 2000);
            rehearsalTick();
        } else {
            showToast(res.error || res.detail || res.message || '启动失败', 'error');
        }
    } catch (e) { showToast('启动失败: ' + e.message, 'error'); }
}

async function rehearsalTick() {
    const el = document.getElementById('rehearsal-status');
    try {
        const d = await getJSON('/api/presentation/rehearsal/status');
        if (!d || !d.active) {
            if (_rehearsalTimer) {
                trackedClearInterval(_rehearsalTimer);
                _rehearsalTimer = null;
            }
            const sb = document.getElementById('rehearsal-start-btn');
            const eb = document.getElementById('rehearsal-stop-btn');
            if (sb) sb.disabled = false;
            if (eb) eb.disabled = true;
            if (el) el.innerText = '未在排练';
            return;
        }
        if (el) el.innerHTML =
            `🎙 排练中 ${d.elapsed_s}s · 已捕获 <b>${d.events}</b> 次翻页 · ${d.utterances} 句` +
            (d.last_text ? ` · 最近: ${escapeHtml(d.last_text.slice(0, 14))}` : '');
    } catch (e) { console.error(e); }
}

async function rehearsalStop() {
    try {
        const res = await post('/api/presentation/rehearsal/stop', {});
        rehearsalTick();
        if (res.status !== 'success') {
            showToast(res.detail || '结束失败', 'error');
            return;
        }
        const segs = res.segments || [];
        if (!segs.length) {
            showToast('没有捕获到翻页事件——排练时请用鼠标/翻页器实际翻页', 'warn');
            return;
        }
        _presRows = segs.map(s => ({
            anchor: s.anchor || '', page: s.page, click: s.click || 0,
            threshold: s.threshold || 0.65 }));
        _presRenderTable();
        const empty = segs.filter(s => !s.anchor).length;
        showToast(`生成 ${segs.length} 段（捕获 ${res.events} 次翻页）。` +
            (empty ? `${empty} 段未捕获到台词，请补填锚点后保存` : '请检查锚点与页码后保存'), 'info');
    } catch (e) { showToast('结束失败: ' + e.message, 'error'); }
}

async function pptStep(dir) {
    try {
        const ep = dir > 0 ? '/api/ppt/next_step' : '/api/ppt/prev_step';
        const res = await post(ep, {});
        if (res.status !== 'success') {
            showToast(res.error || res.detail || res.message || '操作失败', 'warn');
        }
        refreshPPTStatus();
    } catch (e) { showToast('操作失败: ' + e.message, 'error'); }
}

async function refreshPresStatus() {
    const el = document.getElementById('pres-status');
    const startBtn = document.getElementById('pres-start-btn');
    const stopBtn = document.getElementById('pres-stop-btn');
    if (!el) return;
    try {
        const d = await getJSON('/api/presentation/status');
        if (!d) { el.innerText = '状态查询失败'; return; }
        if (d.active) {
            const t = d.waiting_target;
            const target = t ? `第${t.page}页${t.click ? ` 第${t.click}步` : ''}` : '（台词已播完）';
            const win = d.window ? ` · 前方${d.window}页` : ' · 不限页';
            const fwd = d.forward_only ? ' · 只前进' : ' · 可回退';
            const anchor = d.current_page ? ` · 进度:第${d.current_page}页` : '';
            el.innerHTML = `🟢 运行中 · ${escapeHtml(d.user || '多角色')}${win}${fwd}${anchor} · 已触发 <b>${Math.min(d.current + 1, d.total)}/${d.total}</b> 段` +
                (d.last_matched ? ` · 最近命中: <b>${escapeHtml(d.last_matched.slice(0, 12))}</b>` : '') +
                ` · 下一参考: ${escapeHtml(d.waiting_anchor || '—')} → ${target}` +
                ` <a href="javascript:void(0)" onclick="presResyncPrompt()" style="margin-left:8px">重置进度</a>`;
            el.style.color = 'var(--success)';
            if (startBtn) startBtn.disabled = true;
            if (stopBtn) stopBtn.disabled = false;
            if (!_presPollTimer) _presPollTimer = trackedSetInterval(refreshPresStatus, 2000);
        } else {
            el.innerText = d.total ? `未激活（脚本 ${d.total} 段就绪）` : '未激活（脚本为空）';
            el.style.color = '';
            if (startBtn) startBtn.disabled = false;
            if (stopBtn) stopBtn.disabled = true;
            if (_presPollTimer) { trackedClearInterval(_presPollTimer); _presPollTimer = null; }
        }
        renderPresUsersProgress(d.users || []);
    } catch (e) { console.error(e); }
}

// 各用户台词进度条 (done/total, 只前进)
function renderPresUsersProgress(users) {
    const box = document.getElementById('pres-users-progress');
    if (!box) return;
    if (!users.length) { box.innerHTML = ''; return; }
    box.innerHTML = '';
    users.forEach(u => {
        const pct = u.total ? Math.round(u.done / u.total * 100) : 0;
        const row = document.createElement('div');
        row.style.cssText = 'display:flex;align-items:center;gap:10px;margin:6px 0';
        row.innerHTML =
            `<span style="min-width:90px;font-size:0.88rem">${escapeHtml(u.username)}</span>` +
            `<div style="flex:1;height:10px;background:rgba(128,128,128,.2);border-radius:5px;overflow:hidden">` +
            `<div style="height:100%;width:${pct}%;background:var(--success);transition:width .3s"></div></div>` +
            `<span style="min-width:70px;font-size:0.82rem;color:var(--text-secondary);text-align:right">${u.done}/${u.total} 段</span>`;
        box.appendChild(row);
    });
}

function presResyncPrompt() {
    const pos = prompt('重同步到第几段？（输入段序号，从 1 开始）', '');
    if (pos === null) return;
    const p = parseInt(pos);
    if (isNaN(p) || p < 1) { showToast('无效序号', 'warn'); return; }
    post('/api/presentation/resync', { position: p - 1 })
        .then(r => { showToast(r.message || '已重同步', 'success'); refreshPresStatus(); })
        .catch(e => showToast('重同步失败: ' + e.message, 'error'));
}

// 声纹测试（流式）：点击后直接说话，说完（静音500ms）自动送识别；
// 走纯识别接口 /api/identify_speaker，不触发任何动作
async function testVoiceprint() {
    const btn = document.getElementById('vp-test-btn');
    const el = document.getElementById('vp-test-result');
    const meter = document.getElementById('vp-test-meter');
    if (!btn) return;
    btn.disabled = true;
    btn.innerText = '请说话...';
    if (el) { el.innerText = ''; el.style.color = ''; }
    if (meter) meter.style.width = '0%';

    let stream, ctx;
    try {
        stream = await navigator.mediaDevices.getUserMedia(micMediaConstraints({ audio: true }));
        ctx = new (window.AudioContext || window.webkitAudioContext)();
        const analyser = ctx.createAnalyser();
        analyser.fftSize = 512;
        ctx.createMediaStreamSource(stream).connect(analyser);
        const data = new Uint8Array(analyser.frequencyBinCount);

        const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
            ? 'audio/webm;codecs=opus' : 'audio/webm';
        const chunks = [];
        const rec = new MediaRecorder(stream, { mimeType: mime, audioBitsPerSecond: 128000 });
        rec.ondataavailable = e => { if (e.data.size) chunks.push(e.data); };
        rec.start(200);

        // 客户端 VAD 断句：说完静音 500ms 自动结束，最长 8 秒
        const VAD_TH = 12, MAX_MS = 8000;
        let spoke = false, silence = 0;
        const t0 = Date.now();
        await new Promise(resolve => {
            const loop = () => {
                analyser.getByteFrequencyData(data);
                let s = 0;
                for (let i = 0; i < data.length; i++) s += data[i];
                const avg = s / data.length;
                if (meter) meter.style.width = Math.min(100, avg * 2.5) + '%';
                if (avg > VAD_TH) { spoke = true; silence = 0; }
                else if (spoke) silence += 100;
                if ((spoke && silence >= 500) || Date.now() - t0 >= MAX_MS) resolve();
                else setTimeout(loop, 100);
            };
            loop();
        });
        if (meter) meter.style.width = '0%';

        if (!spoke) {
            if (el) { el.innerText = '⚠️ 未检测到说话，请点击重试'; el.style.color = 'var(--warn)'; }
            return;
        }

        btn.innerText = '识别中...';
        const blob = await new Promise(r => {
            rec.onstop = () => r(new Blob(chunks, { type: mime }));
            rec.stop();
        });
        const base64 = await blobToBase64(blob);
        const res = await post('/api/identify_speaker', { audio: base64 }, 60000);
        if (res.status === 'success') {
            el.innerHTML = `✅ 识别为: <b>${escapeHtml(res.user)}</b>（相似度 ${res.score}）`;
            el.style.color = 'var(--success)';
        } else if (res.status === 'not_identified') {
            el.innerText = `❌ 未识别（最高相似度 ${res.score}，未达到阈值 50）`;
            el.style.color = 'var(--danger)';
        } else {
            el.innerText = '测试失败: ' + (res.error || res.detail || '未知错误');
            el.style.color = 'var(--danger)';
        }
    } catch (e) {
        if (el) { el.innerText = '测试失败: ' + e.message; el.style.color = 'var(--danger)'; }
    } finally {
        stream?.getTracks().forEach(t => t.stop());
        ctx?.close().catch(() => {});
        btn.disabled = false;
        btn.innerText = '开始测试';
    }
}

async function refreshServerMics(forceRefresh) {
    const sel = document.getElementById('server-mic-select');
    const statusEl = document.getElementById('server-mic-status');
    if (!sel) return;
    try {
        const params = [];
        if (_serverMicShowAll) params.push('all=true');
        if (forceRefresh) params.push('refresh=true');  // 重枚举热插拔设备
        const res = await fetch('/api/audio_devices' + (params.length ? '?' + params.join('&') : ''));
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const d = await res.json();
        sel.innerHTML = '';
        (d.devices || []).forEach(dev => {
            const opt = document.createElement('option');
            opt.value = dev.index;
            opt.innerText = dev.name + (dev.is_default ? '（默认）' : '');
            if (d.current === dev.index) opt.selected = true;
            sel.appendChild(opt);
        });
        if (!sel.options.length) {
            sel.innerHTML = '<option value="">无设备</option>';
        }
        const allBtn = document.getElementById('server-mic-all-btn');
        if (allBtn) allBtn.innerText = _serverMicShowAll ? '仅麦克风' : '全部';
        if (statusEl) {
            statusEl.innerText = d.current != null
                ? `已绑定：${d.current_name || ('设备 ' + d.current)}`
                : '未绑定（使用系统默认麦克风）';
            statusEl.style.color = d.current != null ? 'var(--success)' : '';
        }
    } catch (e) {
        console.error('Failed to load server mics:', e);
        sel.innerHTML = '<option value="">查询失败</option>';
        if (statusEl) statusEl.innerText = '设备查询失败';
    }
}

function toggleAllServerMics() {
    _serverMicShowAll = !_serverMicShowAll;
    refreshServerMics();
}

async function bindServerMic() {
    const sel = document.getElementById('server-mic-select');
    const statusEl = document.getElementById('server-mic-status');
    const idx = parseInt(sel?.value);
    if (isNaN(idx)) {
        if (statusEl) statusEl.innerText = '请先选择设备';
        return;
    }
    const wasListening = isServerListening;
    if (statusEl) { statusEl.innerText = '绑定中...'; statusEl.style.color = ''; }
    try {
        // 录音运行中先停流，绑定后自动用新设备重启
        if (wasListening) await post('/api/stop_server_listen', {});
        const res = await post('/api/set_audio_device', { device_index: idx });
        if (res.status !== 'success') {
            if (statusEl) {
                statusEl.innerText = '绑定失败: ' + (res.error || res.detail || res.message || '未知错误');
                statusEl.style.color = 'var(--danger)';
            }
            if (wasListening) await post('/api/start_server_listen', {});
            return;
        }
        if (wasListening) await post('/api/start_server_listen', {});
    } catch (e) {
        if (statusEl) {
            statusEl.innerText = '绑定失败: ' + e.message;
            statusEl.style.color = 'var(--danger)';
        }
        if (wasListening) { try { await post('/api/start_server_listen', {}); } catch (e2) {} }
        return;
    }
    await refreshServerMics();
    // 生效方式在状态行追加说明（不弹窗）
    if (statusEl) {
        statusEl.innerText += wasListening ? '（已重启录音）' : '（启动录音时生效）';
    }
}

async function unbindServerMic() {
    const statusEl = document.getElementById('server-mic-status');
    const wasListening = isServerListening;
    if (statusEl) { statusEl.innerText = '解绑中...'; statusEl.style.color = ''; }
    try {
        if (wasListening) await post('/api/stop_server_listen', {});
        await post('/api/set_audio_device', { device_index: null });
        if (wasListening) await post('/api/start_server_listen', {});
    } catch (e) {
        if (statusEl) {
            statusEl.innerText = '解绑失败: ' + e.message;
            statusEl.style.color = 'var(--danger)';
        }
        return;
    }
    await refreshServerMics();
}

// --- 模型内存管理：手动装载/卸载 ASR 与声纹模型 ---
async function refreshModelStates() {
    try {
        const res = await fetch('/api/model_states');
        if (!res.ok) return;
        const d = await res.json();
        const asrBtn = document.getElementById('asr-mem-btn');
        const vpBtn = document.getElementById('vp-mem-btn');
        // 按钮保持短文字（当前模型名已在旁边下拉框显示），
        // 过长的按钮会把顶栏挤出换行
        if (asrBtn) asrBtn.innerText = d.asr.loaded ? '卸载 ASR' : '装载 ASR';
        if (vpBtn) vpBtn.innerText = d.voiceprint.loaded ? '卸载声纹' : '装载声纹';
        asrBtn?.setAttribute('title', `当前: ${d.asr.current}`);
        vpBtn?.setAttribute('title', `当前: ${d.voiceprint.current}`);
    } catch (e) { /* 静默 */ }
}

async function toggleAsrMemory() {
    try {
        const d = await (await fetch('/api/model_states')).json();
        const ep = d.asr.loaded ? '/api/unload_asr_model' : '/api/load_asr_model';
        await post(ep, {});
        loadASRModels();
        loadGpuStatus();
        refreshModelStates();
    } catch (e) {
        showToast('操作失败: ' + e.message, 'error');
    }
}

async function toggleVpMemory() {
    try {
        const d = await (await fetch('/api/model_states')).json();
        const ep = d.voiceprint.loaded ? '/api/unload_voiceprint_model' : '/api/load_voiceprint_model';
        await post(ep, {});
        loadVoiceprintModels();
        loadGpuStatus();
        refreshModelStates();
    } catch (e) {
        showToast('操作失败: ' + e.message, 'error');
    }
}

async function switchVoiceprintModel(modelId) {
    try {
        const res = await fetch('/api/set_voiceprint_model', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ model_id: modelId })
        });

        const data = await res.json();
        if (res.ok && data.status === 'success') {
            console.debug('Switched voiceprint model to:', modelId);
            // 重新加载以确认状态
            loadVoiceprintModels();
        } else {
            // 后端 HTTPException 返回 {"detail": msg}，没有 message 字段
            showToast('切换模型失败: ' + (data.detail || data.message || `HTTP ${res.status}`), 'error');
            loadVoiceprintModels(); // 回滚
        }
    } catch (e) {
        console.error('Failed to switch voiceprint model:', e);
        showToast('切换模型失败: ' + e.message, 'error');
        loadVoiceprintModels();
    }
}

function showPage(pageId, evt) {
    console.debug('showPage called with:', pageId);

    const mainPage = document.getElementById('main-page');
    const pptPage = document.getElementById('ppt-page');
    const vpPage = document.getElementById('voiceprint-page');
    const umPage = document.getElementById('usermanage-page');
    const hcPage = document.getElementById('htmlctrl-page');

    if (mainPage) mainPage.style.display = pageId === 'main' ? 'block' : 'none';
    if (pptPage) pptPage.style.display = pageId === 'ppt' ? 'block' : 'none';
    if (vpPage) vpPage.style.display = pageId === 'voiceprint' ? 'block' : 'none';
    if (umPage) umPage.style.display = pageId === 'usermanage' ? 'block' : 'none';
    if (hcPage) hcPage.style.display = pageId === 'htmlctrl' ? 'block' : 'none';

    document.querySelectorAll('.nav-btn').forEach(btn => btn.classList.remove('active'));
    // 使用传入的事件对象或全局event
    const target = evt ? evt.target : (window.event ? window.event.target : null);
    if (target) target.classList.add('active');

    if (pageId === 'usermanage' && currentUser) loadPromptIrTable();
    if (pageId === 'voiceprint') loadVoiceprintPage();
    if (pageId === 'htmlctrl') refreshHtmlCtrl();

    if (pageId === 'ppt') {
        console.debug('Loading PPT page...');
        loadPPTUsers();
        refreshPPTStatus();
        loadPresentationScript();
        refreshPresStatus();
        fetch('/api/presentation/status').then(r => r.json())
            .then(d => renderPresUsersProgress(d.users || [])).catch(() => {});
    }
}

// --- 设置加载 ---
async function loadSettings() {
    try {
        const [vadRes, simRes, fuzzyRes] = await Promise.all([
            fetch('/api/get_vad_threshold'),
            fetch('/api/get_similarity_threshold'),
            fetch('/api/get_fuzzy_match_threshold')
        ]);

        if (!vadRes.ok || !simRes.ok || !fuzzyRes.ok) throw new Error('Settings fetch failed');

        const vadData = await vadRes.json();
        const simData = await simRes.json();
        const fuzzyData = await fuzzyRes.json();

        if (vadData.vad_threshold !== undefined) {
            const vadSlider = document.getElementById('vad-slider');
            const vadValue = document.getElementById('vad-value');
            if (vadSlider) { vadSlider.value = vadData.vad_threshold; updateSliderFill(vadSlider); }
            if (vadValue) vadValue.innerText = vadData.vad_threshold;
        }

        if (simData.similarity_threshold !== undefined) {
            const simSlider = document.getElementById('similarity-slider');
            const simValue = document.getElementById('similarity-value');
            if (simSlider) { simSlider.value = simData.similarity_threshold; updateSliderFill(simSlider); }
            if (simValue) simValue.innerText = simData.similarity_threshold;
        }

        if (fuzzyData.fuzzy_match_threshold !== undefined) {
            const fuzzySlider = document.getElementById('fuzzy-slider');
            const fuzzyValue = document.getElementById('fuzzy-value');
            if (fuzzySlider) { fuzzySlider.value = fuzzyData.fuzzy_match_threshold; updateSliderFill(fuzzySlider); }
            if (fuzzyValue) fuzzyValue.innerText = fuzzyData.fuzzy_match_threshold;
        }
    } catch (e) {
        console.error('Failed to load settings:', e);
    }
}

// --- 加载所有提示词 ---
async function loadAllPrompts() {
    try {
        const res = await fetch('/api/get_all_prompts');
        if (!res.ok) {
            throw new Error(`HTTP ${res.status}`);
        }
        const data = await res.json();
        allPrompts = data.prompts || [];
    } catch (e) {
        console.error('Failed to load all prompts:', e);
        allPrompts = [];
    }
}

// --- COM 口 ---
async function refreshComPorts(showAll = false) {
    try {
        const url = showAll ? '/api/com_ports_all' : '/api/com_ports';
        const res = await fetch(url);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        const select = document.getElementById('com-select');
        if (!select) return;
        select.innerHTML = '';

        const ports = showAll
            ? (data.ports || []).map(p => p.device)
            : (data.ports || []);

        if (ports.length === 0) {
            const opt = document.createElement('option');
            opt.value = '';
            opt.innerText = showAll ? '无可用COM口' : '未检测到红外设备，点击"全部"查看';
            select.appendChild(opt);
        } else {
            ports.forEach(port => {
                const opt = document.createElement('option');
                opt.value = port;
                opt.innerText = port;
                select.appendChild(opt);
            });
        }

        if (data.status) {
            updateComStatus(data.status);
        }
    } catch (e) {
        console.error('Failed to load COM ports:', e);
        const select = document.getElementById('com-select');
        if (select) select.innerHTML = '<option value="">加载失败</option>';
    }
}

function updateComStatus(status) {
    const el = document.getElementById('com-status');
    if (!el) return;
    if (status.is_bound) {
        el.innerText = `已连接: ${status.current_port}`;
        el.style.color = 'var(--success)';
    } else {
        el.innerText = '未连接';
        el.style.color = 'var(--text-tertiary)';
    }
}

async function bindCom() {
    const port = document.getElementById('com-select').value;
    if (!port) return showToast('请选择COM口', 'warn');
    const res = await post('/api/bind_com', { port });
    if (res.status === 'success') {
        updateComStatus({ is_bound: true, current_port: port });
        refreshComPorts();
    } else {
        showToast(res.error || res.message || '绑定失败', 'error');
    }
}

async function unbindCom() {
    const res = await post('/api/unbind_com', {});
    if (res.status === 'success') {
        updateComStatus({ is_bound: false, current_port: null });
        refreshComPorts();
    }
}

// --- 用户管理 ---
async function loadUsers() {
    const select = document.getElementById('user-select');
    if (!select) return;
    try {
        const data = await getJSON('/api/users');
        if (!data) return;
        select.innerHTML = '<option value="">选择用户...</option>';

        const users = data.users || [];
        users.forEach(user => {
            const opt = document.createElement('option');
            opt.value = user;
            opt.innerText = user;
            select.appendChild(opt);
        });
        // 同步声纹管理页的用户下拉框
        refreshVpUserSelect(users);
    } catch (e) {
        console.error('Failed to load users:', e);
        select.innerHTML = '<option value="">加载失败</option>';
    }
}

// --- 声纹管理页 ---
async function refreshVpUserSelect(users) {
    const sel = document.getElementById('vp-user-select');
    if (!sel) return;
    if (!users) {
        try {
            const res = await fetch('/api/users');
            if (!res.ok) return;
            users = (await res.json()).users || [];
        } catch (e) { return; }
    }
    sel.innerHTML = '<option value="">请选择用户...</option>';
    users.forEach(u => {
        const opt = document.createElement('option');
        opt.value = u;
        opt.innerText = u;
        if (u === currentUser) opt.selected = true;
        sel.appendChild(opt);
    });
}

function vpUserChanged(username) {
    currentUser = username || null;
    audioSamples = [];
    enhanceSamples = [];
    updateRecStatus();
    loadVoiceprintStatus();
}

const VP_MATRIX_MODELS = ['eres2netv2', 'campplus', 'wespeaker'];
const VP_MODEL_NAMES = {
    eres2netv2: 'ERes2NetV2', campplus: 'CAM++', wespeaker: 'WeSpeaker'
};

// 用户 × 模型注册矩阵
async function loadVpMatrix() {
    const tbody = document.querySelector('#vp-matrix tbody');
    if (!tbody) return;
    tbody.innerHTML = '<tr><td colspan="5">加载中...</td></tr>';
    try {
        const [usersRes, modelsRes] = await Promise.all([
            fetch('/api/users').then(r => r.json()),
            fetch('/api/voiceprint_models').then(r => r.json()),
        ]);
        const users = usersRes.users || [];
        const currentModel = modelsRes.current_model;

        const statuses = await Promise.all(users.map(u =>
            fetch(`/api/voiceprint_status/${u}`).then(r => r.json()).catch(() => null)));

        let total = 0;
        tbody.innerHTML = '';
        users.forEach((user, i) => {
            const st = statuses[i] || {};
            const registered = st.registered_models || [];
            const meta = st.status || {};
            total += registered.length;
            const tr = document.createElement('tr');
            let cells = `<td><strong>${escapeHtml(user)}</strong></td>`;
            VP_MATRIX_MODELS.forEach(m => {
                if (registered.includes(m)) {
                    const score = (meta.voiceprint_model === m && meta.quality_score != null)
                        ? ` <span style="color:var(--success)">(${meta.quality_score}分)</span>` : '';
                    cells += `<td style="color:var(--success)">✓ 已注册${score} ` +
                        `<a href="javascript:void(0)" style="color:var(--danger)" ` +
                        `onclick="deleteVoiceprintModel('${user}','${m}')" title="删除此模型声纹">✕</a></td>`;
                } else {
                    cells += `<td style="color:var(--text-tertiary)">—</td>`;
                }
            });
            cells += `<td><button onclick="vpMatrixTrain('${user}')" class="secondary">去注册</button></td>`;
            tr.innerHTML = cells;
            tbody.appendChild(tr);
        });
        if (!users.length) {
            tbody.innerHTML = '<tr><td colspan="5">暂无用户，请先在主控制台添加用户</td></tr>';
        }

        const su = document.getElementById('vp-stat-users');
        const st2 = document.getElementById('vp-stat-total');
        const sm = document.getElementById('vp-stat-model');
        if (su) su.innerText = users.length;
        if (st2) st2.innerText = total;
        if (sm) sm.innerText = VP_MODEL_NAMES[currentModel] || currentModel;
    } catch (e) {
        console.error('Failed to load voiceprint matrix:', e);
        tbody.innerHTML = '<tr><td colspan="5">加载失败</td></tr>';
    }
}

// 从矩阵"去注册"：选中用户并滚动到训练卡片
function vpMatrixTrain(user) {
    const sel = document.getElementById('vp-user-select');
    if (sel) sel.value = user;
    vpUserChanged(user);
    document.querySelector('#voiceprint-page .card:last-of-type')?.scrollIntoView({ behavior: 'smooth' });
}

async function loadVoiceprintPage() {
    await refreshVpUserSelect();
    loadVpMatrix();
    loadVoiceprintModels();     // 填充注册目标模型下拉框
    loadVoiceprintStatus();
    refreshModelStates();
}

async function addUser() {
    const username = document.getElementById('new-username').value.trim();
    if (!username) {
        showToast('请输入用户名', 'warn');
        return;
    }
    const res = await post('/api/add_user', { username });
    if (res.status === 'success') {
        document.getElementById('new-username').value = '';
        loadUsers();
        loadAllPrompts();
    } else {
        showToast('添加失败: ' + (res.error || res.message || '未知错误'), 'error');
    }
}

async function deleteUser() {
    const username = document.getElementById('user-select').value;
    if (!username || !confirm(`确定删除 ${username}?`)) return;
    const res = await post('/api/delete_user', { username });
    if (res.status === 'success') {
        loadUsers();
        currentUser = null;
        loadUserContext();
        loadAllPrompts(); // 更新提示词列表
    }
}

// 改名: 声纹文件/提示词/红外绑定/PPT绑定/演示台词随用户名一并迁移
async function renameUser() {
    const username = document.getElementById('user-select').value;
    if (!username) { showToast('请先选择用户', 'warn'); return; }
    const newName = prompt(`将用户「${username}」改名为：`, username)?.trim();
    if (!newName || newName === username) return;
    try {
        const res = await post('/api/rename_user',
            { username, new_username: newName });
        if (res.status === 'success') {
            showToast(res.message || `已改名: ${username} → ${newName}`, 'success', 4000);
            currentUser = newName;
            loadUsers();
            const sel = document.getElementById('user-select');
            if (sel) sel.value = newName;
            loadUserContext();
            loadAllPrompts();
            loadVoiceprintStatus();
        } else {
            showToast('改名失败: ' + (res.error || res.detail || '未知错误'), 'error');
        }
    } catch (e) {
        showToast('改名失败: ' + e.message, 'error');
    }
}

function loadUserContext() {
    currentUser = document.getElementById('user-select').value;
    const display = document.getElementById('current-user-display');

    if (!currentUser) {
        if (display) display.innerText = '请先选择用户';
        loadPromptIrTable();
        return;
    }

    if (display) display.innerText = `当前操作用户: ${currentUser}`;
    loadPromptIrTable();
    loadVoiceprintStatus();
}

// --- 提示词与红外编码（可编辑表格） ---
// 每行: 提示词 | 红外编码(行内可改) | 保存 / 测试 / 删除
// 后端 bind_ir_code 是 UPSERT 语义，重复绑定即编辑，无需先删后绑
let _promptIrRows = [];  // [{prompt, irCode}]

async function loadPrompts() { loadPromptIrTable(); }  // 兼容旧调用名

async function loadPromptIrTable() {
    const tbody = document.querySelector('#prompt-ir-table tbody');
    if (!tbody) return;
    if (!currentUser) {
        tbody.innerHTML = '<tr><td colspan="3">请先选择用户</td></tr>';
        return;
    }
    tbody.innerHTML = '<tr><td colspan="3">加载中...</td></tr>';
    try {
        const [promptsRes, irRes] = await Promise.all([
            fetch(`/api/prompts/${currentUser}`).then(r => r.json()),
            fetch(`/api/ir_codes/${currentUser}`).then(r => r.json()),
        ]);
        const prompts = promptsRes.prompts || [];
        const irCodes = irRes.ir_codes || {};
        // irCode 不再直接显示在表格里，通过 查看/编辑 按钮访问
        _promptIrRows = prompts.map(p => ({
            prompt: p, irCode: irCodes[p] || '', editing: false, expanded: false
        }));
        renderPromptIrTable();
    } catch (e) {
        console.error('Failed to load prompt IR table:', e);
        tbody.innerHTML = '<tr><td colspan="3">加载失败</td></tr>';
    }
}

function renderPromptIrTable() {
    const tbody = document.querySelector('#prompt-ir-table tbody');
    if (!tbody) return;
    if (!_promptIrRows.length) {
        tbody.innerHTML = '<tr><td colspan="3">暂无提示词，请在上方添加</td></tr>';
        return;
    }
    tbody.innerHTML = '';
    _promptIrRows.forEach((row, i) => {
        const bytes = row.irCode ? row.irCode.replace(/\s/g, '').length / 2 : 0;
        const tr = document.createElement('tr');

        // 红外码列：默认只显示绑定状态，不显示码本身
        let irCell;
        if (row.editing) {
            irCell = `<input type="text" id="ir-edit-input" value="${escapeHtml(row.irCode)}" ` +
                     `placeholder="粘贴或输入 HEX 编码" style="width:100%">`;
        } else {
            irCell = bytes
                ? `<span style="color:var(--success)">● 已绑定（${bytes} 字节）</span>`
                : `<span style="color:var(--warn)">○ 未绑定</span>`;
        }

        // 操作列：编辑态显示 保存/取消；常规态显示 查看/编辑/测试/删除
        let actions;
        if (row.editing) {
            actions =
                `<button onclick="saveIrCode(${i})" class="primary">保存</button> ` +
                `<button onclick="cancelIrEdit(${i})" class="secondary">取消</button>`;
        } else {
            actions =
                `<button onclick="viewIrCode(${i})" class="secondary" ${bytes ? '' : 'disabled'}>查看</button> ` +
                `<button onclick="editIrCode(${i})">编辑</button> ` +
                `<button onclick="testIrForRow(${i})" class="secondary" ${bytes ? '' : 'disabled'}>测试</button> ` +
                `<button onclick="deletePromptByIndex(${i})" class="danger" title="删除提示词">✕</button>`;
        }

        tr.innerHTML =
            `<td><strong>${escapeHtml(row.prompt)}</strong></td>` +
            `<td style="min-width:180px">${irCell}</td>` +
            `<td style="white-space:nowrap">${actions}</td>`;
        tbody.appendChild(tr);

        // 查看态：在下方展开一行显示完整编码
        if (row.expanded && row.irCode) {
            const detail = document.createElement('tr');
            const pretty = row.irCode.replace(/\s/g, '').replace(/(..)/g, '$1 ').trim();
            detail.innerHTML =
                `<td colspan="3" style="background:rgba(59,130,246,.05)">` +
                `<div style="font-size:0.8rem;color:var(--text-secondary,#888);margin-bottom:4px">` +
                `共 ${bytes} 字节（点击「查看」收起）</div>` +
                `<div style="max-height:120px;overflow:auto;word-break:break-all;` +
                `font-family:monospace;font-size:0.8rem;user-select:all">${escapeHtml(pretty)}</div>` +
                `</td>`;
            tbody.appendChild(detail);
        }
    });
}

// 查看：展开/收起完整编码
function viewIrCode(i) {
    const row = _promptIrRows[i];
    if (!row) return;
    row.expanded = !row.expanded;
    renderPromptIrTable();
}

// 编辑：进入编辑态（同时只允许一行编辑）
function editIrCode(i) {
    _promptIrRows.forEach(r => { r.editing = false; r.expanded = false; });
    if (_promptIrRows[i]) _promptIrRows[i].editing = true;
    renderPromptIrTable();
    document.getElementById('ir-edit-input')?.focus();
}

function cancelIrEdit(i) {
    if (_promptIrRows[i]) _promptIrRows[i].editing = false;
    renderPromptIrTable();
}

function deletePromptByIndex(i) {
    const row = _promptIrRows[i];
    if (row) deletePrompt(row.prompt);
}

async function saveIrCode(idx) {
    const row = _promptIrRows[idx];
    if (!row || !currentUser) return;
    const input = document.getElementById('ir-edit-input');
    const code = input ? input.value.trim() : '';
    if (!code) return showToast('请填写红外编码', 'warn');
    try {
        const res = await post('/api/bind_ir_code', {
            username: currentUser, prompt: row.prompt, ir_code: code
        });
        if (res.status === 'success') {
            await loadPromptIrTable();  // 重新加载（显示新的绑定状态）
            showToast(`「${row.prompt}」红外编码已保存`, 'success', 3000);
        } else {
            showToast('保存失败: ' + (res.error || res.detail || '未知错误'), 'error');
        }
    } catch (e) {
        showToast('保存失败: ' + e.message, 'error');
    }
}

async function testIrForRow(idx) {
    const row = _promptIrRows[idx];
    if (!row || !row.irCode) return;
    try {
        const res = await post('/api/test_ir', { ir_code: row.irCode });
        if (res.status !== 'success') {
            showToast('发送失败: ' + (res.error || res.detail || '请确认已绑定 COM 口'), 'error');
        } else {
            showToast(`已发射「${row.prompt}」的编码 (${row.irCode.replace(/\s/g,'').length/2} 字节)`, 'success', 3000);
        }
    } catch (e) {
        showToast('发送失败: ' + e.message, 'error');
    }
}

// --- 提示词（渲染逻辑见 loadPromptIrTable） ---

async function addPrompt() {
    if (!currentUser) {
        showToast('请先选择用户', 'warn');
        return;
    }
    const prompt = document.getElementById('new-prompt').value.trim();
    if (!prompt) {
        showToast('请输入提示词', 'warn');
        return;
    }

    const res = await post('/api/add_prompt', { username: currentUser, prompt });
    if (res.status === 'success') {
        document.getElementById('new-prompt').value = '';
        loadPrompts();
        loadAllPrompts(); // 更新全局提示词列表
    } else {
        showToast('添加失败: ' + (res.error || res.message || '未知错误'), 'error');
    }
}

async function deletePrompt(prompt) {
    if (!currentUser) return;
    if (!confirm(`确定删除提示词「${prompt}」？\n关联的红外码绑定也会一并删除。`)) return;
    try {
        const res = await post('/api/delete_prompt', { username: currentUser, prompt });
        if (res.status === 'success') {
            loadPrompts();
            loadAllPrompts();
        } else {
            showToast('删除失败: ' + (res.message || '未知错误'), 'error');
        }
    } catch (e) {
        showToast('删除失败: ' + e.message, 'error');
    }
}

