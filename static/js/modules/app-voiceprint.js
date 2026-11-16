// --- 声纹训练 ---
async function loadVoiceprintStatus() {
    const el = document.getElementById('voiceprint-status');
    if (!el) return;
    if (!currentUser) {
        el.innerText = '未知';
        el.style.color = 'var(--text-tertiary)';
        return;
    }
    try {
        const data = await getJSON(`/api/voiceprint_status/${currentUser}`);
        if (!data) return;
        const registered = data.registered_models || [];
        // 每个已注册模型一枚可删除的标签
        const chipsEl = document.getElementById('vp-model-chips');
        if (chipsEl) {
            chipsEl.innerHTML = '';
            for (const m of registered) {
                const chip = document.createElement('span');
                chip.style.cssText = 'display:inline-block;margin:2px 6px 2px 0;padding:2px 8px;' +
                    'border-radius:12px;background:var(--success-bg);color:var(--success);font-size:12px;';
                chip.innerHTML = `${escapeHtml(m)} <a href="javascript:void(0)" ` +
                    `onclick="deleteVoiceprintModel('${currentUser}','${m}')" ` +
                    `title="删除此模型的声纹" style="color:var(--danger);margin-left:4px;font-weight:bold;">✕</a>`;
                chipsEl.appendChild(chip);
            }
        }
        // 在注册面板的目标模型下拉框上标注哪些模型已有声纹
        const regSelect = document.getElementById('vp-register-model');
        if (regSelect) {
            for (const opt of regSelect.options) {
                opt.text = opt.text.replace(' (已注册)', '');
                if (registered.includes(opt.value)) opt.text += ' (已注册)';
            }
        }
        if (data.status && data.status.status === 'active') {
            el.innerText = `已注册 (v${data.status.version}, 质量:${data.status.quality_score})` +
                (registered.length ? ` | 模型: ${registered.join(', ')}` : '');
            el.style.color = 'var(--success)';
        } else if (registered.length) {
            // 当前模型未注册但其他模型有（元数据是最后一次注册的）
            el.innerText = `已注册模型: ${registered.join(', ')}`;
            el.style.color = 'var(--success)';
        } else {
            el.innerText = '未注册';
            el.style.color = 'var(--text-tertiary)';
        }
    } catch (e) {
        console.error('Failed to load voiceprint status:', e);
        el.innerText = '加载失败';
        el.style.color = 'var(--danger)';
    }
}

async function startRecordingSamples() {
    if (!currentUser) {
        showToast('请先选择用户', 'warn');
        return;
    }

    // 检查浏览器兼容性
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        showToast('❌ 浏览器不支持麦克风访问！\n\n请使用以下浏览器：\n• Google Chrome（推荐）\n• Microsoft Edge\n• Firefox', 'error');
        return;
    }

    // 检查麦克风权限
    try {
        console.debug('检查麦克风权限...');
        const testStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        testStream.getTracks().forEach(t => t.stop());
        console.debug('麦克风权限检查通过');
    } catch (e) {
        console.error('麦克风权限检查失败:', e);

        let errorMsg = '❌ 无法访问麦克风！\n\n';

        if (e.name === 'NotFoundError' || e.name === 'DevicesNotFoundError') {
            errorMsg += '原因：未找到麦克风设备\n\n请检查：\n' +
                '1. 电脑是否连接了麦克风\n' +
                '2. 右键任务栏音量图标 → 声音设置 → 输入\n' +
                '3. 确认有麦克风设备且正常工作\n' +
                '4. 如果使用耳机麦克风，确保已正确插入';
        } else if (e.name === 'NotAllowedError' || e.name === 'PermissionDeniedError') {
            errorMsg += '原因：麦克风权限被拒绝\n\n请检查：\n' +
                '1. 点击地址栏左侧的 🔒 或 ⓘ 图标\n' +
                '2. 找到"麦克风"权限设置\n' +
                '3. 将其改为"允许"\n' +
                '4. 刷新页面后重试';
        } else if (e.name === 'NotReadableError' || e.name === 'TrackStartError') {
            errorMsg += '原因：麦克风被占用或无法读取\n\n请检查：\n' +
                '1. 关闭其他使用麦克风的应用（微信、腾讯会议、Zoom等）\n' +
                '2. 检查系统音量混合器中麦克风是否静音\n' +
                '3. 重启浏览器后重试';
        } else if (e.name === 'SecurityError') {
            errorMsg += '原因：安全限制\n\n请检查：\n' +
                '1. 确保使用 HTTPS 或 localhost 访问\n' +
                '2. 不要在 iframe 中运行';
        } else {
            errorMsg += '错误详情: ' + e.name + ' - ' + e.message;
        }

        showToast(errorMsg, 'error');
        return;
    }

    // 打开录制弹窗: 15s/段可提前结束, 随时"录制完成"保留已录样本,
    // 替代原 confirm 链(取消即清空全部已录样本的问题)
    vpRecOpen('register');
}

// --- 声纹录制弹窗状态机 (注册/增强共用) ---
// 每段最长自动停, 可随时提前结束本段; 「录制完成」保留全部已录样本,
// 「放弃全部」需二次确认才清空 (修复原 confirm 链取消即清空的问题)
// 注册段 15s (长段素材), 增强段 3.5s (短口令域, < VP_ROW_DOMAIN_SHORT_S=4s
// 的服务端分界, 录一句口令自动成段)
const VP_REC_SEGMENT_MS = 15000;
const VP_REC_ENHANCE_SEGMENT_MS = 3500;
const VP_REC_MIN_SEGMENT_MS = 3000;
const VP_REC = {
    kind: 'register',      // 'register' | 'enhance'
    recording: false,
    ctrl: null,            // 当前段控制器 {promise, stop}
    startTs: 0,
    tickInt: null,
};

function vpRecSamples() { return VP_REC.kind === 'enhance' ? enhanceSamples : audioSamples; }
function vpRecMin() { return VP_REC.kind === 'enhance' ? 2 : 3; }
function vpRecLabel() { return VP_REC.kind === 'enhance' ? '增强样本' : '声纹样本'; }
function vpRecSegmentMs() {
    return VP_REC.kind === 'enhance' ? VP_REC_ENHANCE_SEGMENT_MS : VP_REC_SEGMENT_MS;
}

function vpRecOpen(kind) {
    VP_REC.kind = kind;
    VP_REC.recording = false;
    VP_REC.ctrl = null;
    document.getElementById('vp-rec-title').innerText =
        kind === 'enhance' ? '录制增强样本' : '录制声纹样本';
    document.getElementById('vp-rec-hint').innerHTML = kind === 'enhance'
        ? `每段说<b>一句实际口令</b>（约 2~3 秒），说完自动成段——短口令样本单独归入「短指令域」，用于现场短指令的识别。`
        : `每段最长 15 秒（可提前结束）。建议念自然长句——长段样本归入「长段域」。`;
    document.getElementById('vp-rec-overlay').style.display = 'flex';
    vpRecRefresh();
}

function vpRecRefresh() {
    const n = vpRecSamples().length;
    const timer = document.getElementById('vp-rec-timer');
    const bar = document.getElementById('vp-rec-bar');
    const segBtn = document.getElementById('vp-rec-seg-btn');
    const doneBtn = document.getElementById('vp-rec-done-btn');
    const count = document.getElementById('vp-rec-count');
    if (VP_REC.recording) {
        segBtn.innerText = '⏹ 结束本段';
        segBtn.classList.remove('primary');
        count.innerText = `正在录制第 ${n + 1} 段…（已录 ${n} 段）`;
    } else {
        timer.innerText = `00.0s / ${vpRecSegmentMs() / 1000}s`;
        bar.style.width = '0%';
        segBtn.innerText = `🎙 ${n >= vpRecMin() ? '再录一段' : '开始录制'}`;
        segBtn.classList.add('primary');
        count.innerText = `已录 ${n} 段（最少 ${vpRecMin()} 段，上限 ${SAMPLE_HARD_MAX} 段）`;
    }
    // 有 1 段即可完成(不足最少段数时提示可用上传补足), 0 段只能放弃
    doneBtn.disabled = n === 0 && !VP_REC.recording;
    doneBtn.innerText = `✅ 录制完成 (${n})`;
}

function vpRecTick() {
    const elapsed = Date.now() - VP_REC.startTs;
    const segMs = vpRecSegmentMs();
    const secs = Math.min(elapsed, segMs) / 1000;
    document.getElementById('vp-rec-timer').innerText =
        `${secs.toFixed(1)}s / ${segMs / 1000}s`;
    document.getElementById('vp-rec-bar').style.width =
        Math.min(100, elapsed / segMs * 100) + '%';
}

async function vpRecSegmentBtn() {
    if (VP_REC.recording) {
        // 提前结束当前段 (>=3s 保留, 过短丢弃)
        if (Date.now() - VP_REC.startTs < VP_REC_MIN_SEGMENT_MS) {
            showToast(`本段不足 ${VP_REC_MIN_SEGMENT_MS / 1000}s，请再多说一会儿`, 'warn');
            return;
        }
        VP_REC.ctrl?.stop();
        return;
    }
    if (vpRecSamples().length >= SAMPLE_HARD_MAX) {
        showToast(`已达上限 ${SAMPLE_HARD_MAX} 段`, 'warn');
        return;
    }
    await vpRecStartSegment();
}

async function vpRecStartSegment() {
    let ctrl;
    try {
        ctrl = recordSegmentController(vpRecSegmentMs());
    } catch (e) {
        showToast('无法启动录音: ' + e.message, 'error');
        return;
    }
    // 捕获当前样本数组引用: 放弃全部会替换数组, 旧引用写入无害且不污染新会话
    const arr = vpRecSamples();
    VP_REC.ctrl = ctrl;
    VP_REC.recording = true;
    VP_REC.startTs = Date.now();
    vpRecRefresh();
    vpRecTick();
    VP_REC.tickInt = setInterval(vpRecTick, 100);
    let aborted = false;
    try {
        const blob = await ctrl.promise;
        if (blob && blob.size > 2000) {
            arr.push(await blobToBase64(blob));
        } else if (!ctrl.discarded) {
            showToast('本段无有效音频，已跳过', 'warn');
        }
    } catch (e) {
        showToast('录音失败: ' + e.message, 'error');
    } finally {
        clearInterval(VP_REC.tickInt);
        VP_REC.tickInt = null;
        VP_REC.recording = false;
        VP_REC.ctrl = null;
        // 弹窗已被放弃/关闭则不再刷新 (overlay display 检查)
        const visible = document.getElementById('vp-rec-overlay').style.display !== 'none';
        if (visible) {
            if (VP_REC.kind === 'enhance') updateEnhanceStatus(); else updateRecStatus();
            vpRecRefresh();
            if (arr.length >= SAMPLE_HARD_MAX) vpRecFinish(true);
        }
    }
}

function vpRecFinish(auto = false) {
    // 录制中点完成: 先结束当前段(足够长则保留)再收尾
    if (VP_REC.recording) {
        if (Date.now() - VP_REC.startTs >= VP_REC_MIN_SEGMENT_MS) {
            VP_REC.ctrl?.stop();  // 段结果经 vpRecStartSegment 入列, finish 由其后逻辑触发
            showToast('本段已结束，请再点一次「录制完成」', 'info', 2500);
            return;
        }
        VP_REC.ctrl?.stop();  // 过短段: 丢弃后同样回到此状态
        return;
    }
    const n = vpRecSamples().length;
    if (n === 0) {
        showToast('尚未录制任何样本（要退出不保留请点「放弃全部」）', 'warn');
        return;
    }
    document.getElementById('vp-rec-overlay').style.display = 'none';
    if (n < vpRecMin()) {
        showToast(`已录 ${n} 段${vpRecLabel()}，不足最少 ${vpRecMin()} 段——可继续用「上传样本」补足后再训练`, 'warn', 5000);
    } else {
        showToast(`已录 ${n} 段${vpRecLabel()}${auto ? '（达上限自动完成）' : ''}，` +
            `可继续上传补足，或点击${VP_REC.kind === 'enhance' ? '「二次增强」' : '「注册声纹」'}训练`, 'success', 4000);
    }
    if (VP_REC.kind === 'enhance') updateEnhanceStatus(); else updateRecStatus();
}

function vpRecAbort() {
    const n = vpRecSamples().length;
    if (VP_REC.recording) {
        VP_REC.ctrl.discarded = true;
        VP_REC.ctrl?.stop();
    }
    if (!n || confirm(`确定放弃全部 ${n} 段已录${vpRecLabel()}？`)) {
        if (VP_REC.kind === 'enhance') { enhanceSamples = []; updateEnhanceStatus(); }
        else { audioSamples = []; updateRecStatus(); }
        document.getElementById('vp-rec-overlay').style.display = 'none';
    }
}

// --- 采集环境噪声: 识别环境安静时录 5 秒, 注册数据增强用真实噪声 ---
async function captureAmbientNoise() {
    const btn = document.getElementById('ambient-btn');
    const oldText = btn?.innerText;
    if (!navigator.mediaDevices?.getUserMedia) {
        showToast('浏览器不支持麦克风访问', 'error');
        return;
    }
    try {
        if (btn) { btn.disabled = true; btn.innerText = '🔊 录制中(保持安静)...'; }
        const blob = await recordAudioWav(5000);
        const base64 = await blobToBase64(blob);
        if (btn) btn.innerText = '保存中...';
        const res = await post('/api/save_ambient', { audio: base64 }, 30000);
        if (res.status === 'success') {
            showToast(res.message || '环境噪声已保存', 'success', 5000);
            refreshAmbientStatus();
        } else {
            showToast('保存失败: ' + (res.error || res.detail || '未知错误'), 'error');
        }
    } catch (e) {
        showToast('噪声采集失败: ' + e.message, 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.innerText = oldText || '🔊 采集环境噪声 (5s)'; }
    }
}

// --- 服务端麦克风采底噪: 与运行时识别同一采集通道, 底噪谱系最准 ---
async function captureServerAmbient() {
    const btn = document.getElementById('server-ambient-btn');
    const oldText = btn?.innerText;
    if (btn) { btn.disabled = true; btn.innerText = '🔊 服务端录音中(保持安静)...'; }
    try {
        showToast('服务端采音 5 秒中，请保持环境安静…', 'info', 4000);
        const res = await post('/api/capture_server_ambient', {}, 30000);
        if (res.status === 'success') {
            showToast(res.message || '服务端底噪已保存', 'success', 6000);
            refreshAmbientStatus();
        } else {
            showToast('保存失败: ' + (res.error || res.detail || '未知错误'), 'error');
        }
    } catch (e) {
        showToast('服务端底噪采集失败: ' + e.message, 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.innerText = oldText || '🔊 服务端采底噪 (5s)'; }
    }
}

// --- 环境音: 上传文件 / 删除 / 状态 (注册与增强的数据增强共用同一份环境音) ---
async function refreshAmbientStatus() {
    try {
        const d = await getJSON('/api/ambient_status');
        const el = document.getElementById('ambient-status');
        if (!el) return;
        el.innerText = d && d.exists
            ? `环境音: 已采集 ${d.duration_s ?? '?'}s（注册与增强的数据增强都使用）`
            : '环境音: 未采集（注册/增强将用合成噪声）';
    } catch (e) { /* 状态刷新失败不打扰 */ }
}

async function uploadAmbientNoise(input) {
    const file = input.files && input.files[0];
    input.value = '';
    if (!file) return;
    const btn = document.getElementById('ambient-upload-btn');
    const oldText = btn?.innerText;
    try {
        if (btn) { btn.disabled = true; btn.innerText = '转码中…'; }
        const wavBlob = await convertToWav(file);
        if (wavBlob.size < 64000) {
            showToast('文件过短（需至少 2 秒有效音频）', 'warn');
            return;
        }
        const base64 = await blobToBase64(wavBlob);
        if (btn) btn.innerText = '保存中...';
        const res = await post('/api/save_ambient', { audio: base64 }, 60000);
        if (res.status === 'success') {
            showToast(res.message || '环境音已保存', 'success', 5000);
            refreshAmbientStatus();
        } else {
            showToast('保存失败: ' + (res.error || res.detail || '未知错误'), 'error');
        }
    } catch (e) {
        showToast('环境音上传失败: ' + e.message, 'error');
    } finally {
        if (btn) { btn.disabled = false; btn.innerText = oldText || '上传环境音'; }
    }
}

async function deleteAmbientNoise() {
    const btn = document.getElementById('ambient-delete-btn');
    if (btn) btn.disabled = true;
    try {
        const res = await post('/api/delete_ambient', {});
        if (res.status === 'success') {
            showToast(res.message || '环境音已删除', 'info', 5000);
            refreshAmbientStatus();
        } else {
            showToast('删除失败: ' + (res.error || res.detail || '未知错误'), 'error');
        }
    } catch (e) {
        showToast('删除失败: ' + e.message, 'error');
    } finally {
        if (btn) btn.disabled = false;
    }
}

// 样本条数: 显示引导目标 6 条, 硬上限 8 条 (与后端 MAX_VOICEPRINT_SAMPLES 一致)
const SAMPLE_TARGET = 6;
const SAMPLE_HARD_MAX = 8;

function updateRecStatus() {
    const n = audioSamples.length;
    const btn = document.getElementById('record-btn');
    if (btn) btn.innerText = `录制样本 (${n}/${SAMPLE_TARGET})`;
    // 上传按钮同步显示同样的总条数（录制+上传混合计数）
    const upBtn = document.getElementById('sample-upload-btn');
    if (upBtn) upBtn.innerText = `上传样本 (${n}/${SAMPLE_TARGET})`;
    const train = document.getElementById('train-btn');
    if (train) train.disabled = n < 3;
}

// --- 上传录音作为训练/增强样本 ---
// 上传文件经 convertToWav 统一转为 16kHz 单声道 WAV 后进入与现场录音
// 完全相同的管道（后端 register/update_voiceprint 接收同样的 base64 数组）
async function uploadSamples(input) {
    const added = await _uploadIntoSamples(input, audioSamples, '训练');
    if (added > 0) {
        updateRecStatus();
        console.debug(`[上传] 训练样本 +${added}（当前 ${audioSamples.length} 条）`);
    }
}

async function uploadEnhanceSamples(input) {
    if (!currentUser) { showToast('请先选择用户', 'warn'); input.value = ''; return; }
    // 增强要求已有声纹，与现场增强录制同规则
    try {
        const res = await fetch(`/api/voiceprint_status/${currentUser}`);
        const d = await res.json();
        if (!d.registered_models || !d.registered_models.length) {
            showToast('请先注册声纹，再上传增强样本', 'warn');
            input.value = '';
            return;
        }
    } catch (e) { /* 状态检查失败不阻塞，交给后端校验 */ }
    const added = await _uploadIntoSamples(input, enhanceSamples, '增强');
    if (added > 0) {
        updateEnhanceStatus();
        console.debug(`[上传] 增强样本 +${added}（当前 ${enhanceSamples.length} 条）`);
    }
}

// --- 完整稿件增强: 单文件整段上传, 服务端 VAD 切分 → 增强 → 切片留档 ---
const MANUSCRIPT_MAX_WAV_BYTES = 32 * 1024 * 1024;  // 32MB ≈ 17 分钟 (服务端 48MB base64)

async function uploadManuscriptEnhance(input) {
    const file = input.files && input.files[0];
    input.value = '';
    if (!file) return;
    if (!currentUser) { showToast('请先选择用户', 'warn'); return; }
    const btn = document.getElementById('manuscript-btn');
    const oldText = btn?.innerText;
    try {
        // 前置: 已有声纹才能增强
        try {
            const res = await fetch(`/api/voiceprint_status/${currentUser}`);
            const d = await res.json();
            if (!d.registered_models || !d.registered_models.length) {
                showToast('请先注册声纹，再使用完整稿件增强', 'warn');
                return;
            }
        } catch (e) { /* 交给后端校验 */ }

        if (btn) { btn.disabled = true; btn.innerText = '📄 转码中…'; }
        const wavBlob = await convertToWav(file);
        if (wavBlob.size < 2000) {
            showToast('文件内容过短或不是有效音频', 'warn');
            return;
        }
        if (wavBlob.size > MANUSCRIPT_MAX_WAV_BYTES) {
            const mins = (wavBlob.size / 32000 / 60).toFixed(1);
            showToast(`转换后 ${mins} 分钟，超过 17 分钟上限，请剪辑后重试`, 'warn', 6000);
            return;
        }
        const base64 = await blobToBase64(wavBlob);
        if (btn) btn.innerText = '📄 切分增强中（约半分钟）…';
        const res = await post('/api/enhance_from_manuscript',
            { username: currentUser, audio: base64, source_name: file.name }, 180000);
        if (res.status === 'success') {
            showToast(res.message || '稿件增强完成', 'success', 6000);
            loadVoiceprintStatus();
        } else {
            showToast('稿件增强失败: ' + (res.error || res.detail || '未知错误'), 'error', 6000);
        }
    } catch (e) {
        showToast('稿件增强失败: ' + e.message, 'error', 6000);
    } finally {
        if (btn) { btn.disabled = false; btn.innerText = oldText || '📄 完整稿件增强'; }
    }
}

// --- 长录音导入注册: 与稿件增强同一套服务端切分管线, 免逐条录制的首次注册 ---
async function uploadManuscriptRegister(input) {
    const file = input.files && input.files[0];
    input.value = '';
    if (!file) return;
    if (!currentUser) { showToast('请先选择用户', 'warn'); return; }
    const btn = document.getElementById('register-manuscript-btn');
    const oldText = btn?.innerText;
    try {
        // 前置: 未注册才能注册 (已有声纹引导走稿件增强, 注册会整体覆盖)
        try {
            const res = await fetch(`/api/voiceprint_status/${currentUser}`);
            const d = await res.json();
            if (d.registered_models && d.registered_models.length) {
                showToast('该用户已有声纹，请使用「完整稿件增强」追加训练', 'warn');
                return;
            }
        } catch (e) { /* 交给后端校验 */ }

        if (btn) { btn.disabled = true; btn.innerText = '📄 转码中…'; }
        const wavBlob = await convertToWav(file);
        if (wavBlob.size < 2000) {
            showToast('文件内容过短或不是有效音频', 'warn');
            return;
        }
        if (wavBlob.size > MANUSCRIPT_MAX_WAV_BYTES) {
            const mins = (wavBlob.size / 32000 / 60).toFixed(1);
            showToast(`转换后 ${mins} 分钟，超过 17 分钟上限，请剪辑后重试`, 'warn', 6000);
            return;
        }
        const base64 = await blobToBase64(wavBlob);
        if (btn) btn.innerText = '📄 切分注册中（约半分钟）…';
        const res = await post('/api/register_from_manuscript',
            { username: currentUser, audio: base64, source_name: file.name }, 180000);
        if (res.status === 'success') {
            showToast(res.message || '长录音注册完成', 'success', 6000);
            loadVoiceprintStatus();
        } else {
            showToast('长录音注册失败: ' + (res.error || res.detail || '未知错误'), 'error', 6000);
        }
    } catch (e) {
        showToast('长录音注册失败: ' + e.message, 'error', 6000);
    } finally {
        if (btn) { btn.disabled = false; btn.innerText = oldText || '📄 长录音导入注册'; }
    }
}

async function _uploadIntoSamples(input, arr, label) {
    if (!currentUser) { showToast('请先选择用户', 'warn'); input.value = ''; return 0; }
    const files = Array.from(input.files || []);
    if (!files.length) return 0;

    // 预检报告：类型/大小一次性给出，而不是逐个失败逐个提示
    const AUDIO_EXT = /\.(wav|mp3|m4a|ogg|flac|webm|aac|opus)$/i;
    const invalid = files.filter(f => !f.type.startsWith('audio/') && !AUDIO_EXT.test(f.name));
    const oversize = files.filter(f => f.size > 50 * 1024 * 1024);
    if (invalid.length) {
        showToast(`非音频格式已跳过: ${invalid.map(f => f.name).join('、')}`, 'warn', 8000);
    }
    if (oversize.length) {
        showToast(`超过 50MB（解码可能失败）: ${oversize.map(f => f.name).join('、')}`, 'warn', 8000);
    }
    const candidates = files.filter(f => !invalid.includes(f));

    let ok = 0;
    for (const f of candidates) {
        // 后端单次注册/增强最多接受 10 条样本，前端提前拦截避免 422 报错
        if (arr.length >= SAMPLE_HARD_MAX) {
            showToast(`样本已达上限 ${SAMPLE_HARD_MAX} 条，多余的 ${label}文件已忽略`, 'warn');
            break;
        }
        try {
            const wavBlob = await convertToWav(f);
            // 后端单样本上限 8MB base64，转换后 6MB 以内视为安全
            if (wavBlob.size > 6 * 1024 * 1024) {
                showToast(`${f.name} 转换后超过 6MB，已跳过\n建议剪辑到 1 分钟以内`, 'warn');
                continue;
            }
            if (wavBlob.size < 2000) {
                showToast(`${f.name} 内容过短或无法解码为音频，已跳过`, 'warn');
                continue;
            }
            arr.push(await blobToBase64(wavBlob));
            ok++;
        } catch (e) {
            showToast(`无法解析 ${f.name}: ${e.message}`, 'info');
        }
    }
    input.value = '';
    if (ok) showToast(`已添加 ${ok} 个上传${label}样本`, 'success', 3000);
    return ok;
}

// 删除某用户在指定模型上的声纹（不影响其他模型的注册）
async function deleteVoiceprintModel(username, modelId) {
    if (!confirm(`确定删除用户 ${username} 在 ${modelId} 模型上的声纹？\n（其他模型的声纹不受影响）`)) return;
    try {
        const res = await post('/api/delete_voiceprint', { username, model_id: modelId });
        if (res.status === 'success') {
            loadVoiceprintStatus();
            loadVoiceprintModels(); // 刷新"已注册"标注
            loadVpMatrix();         // 刷新矩阵
        } else {
            showToast('删除失败: ' + (res.error || res.detail || res.message || '未知错误'), 'error');
        }
    } catch (e) {
        showToast('删除失败: ' + e.message, 'error');
    }
}

async function registerVoiceprint() {
    if (!currentUser) {
        showToast('请先选择用户', 'warn');
        return;
    }
    if (audioSamples.length < 3) {
        showToast('需要先准备3个音频样本（录制或上传均可）', 'warn');
        return;
    }

    // 目标模型：为非当前模型注册时，先切换过去训练，完成后切回
    const regSelect = document.getElementById('vp-register-model');
    const targetModel = regSelect ? regSelect.value : null;
    let prevModel = null;
    try {
        if (targetModel) {
            const cur = await fetch('/api/voiceprint_models').then(r => r.json());
            prevModel = cur.current_model;
            if (targetModel !== prevModel) {
                const sw = await post('/api/set_voiceprint_model', { model_id: targetModel });
                if (sw.error) throw new Error('切换模型失败: ' + sw.error);
            }
        }
    } catch (e) {
        showToast('无法切换到目标模型: ' + e.message, 'error');
        return;
    }

    const trainBtn = document.getElementById('train-btn');
    trainBtn.innerText = '正在训练...';
    trainBtn.disabled = true;

    try {
        const res = await post('/api/register_voiceprint', {
            username: currentUser,
            audio_samples: audioSamples
        });

        if (res.status === 'success') {
            showToast('声纹注册成功！\n质量分数: ' + (res.metadata?.quality_score || 'N/A') + (res.metadata?.voiceprint_model ? '\n模型: ' + res.metadata.voiceprint_model : ''), 'success', 3500);
            // 混淆预警: 与已有用户声纹过近时提示 (不阻断)
            if (res.metadata?.confusion_warning) {
                showToast('⚠ ' + res.metadata.confusion_warning, 'warn', 9000);
            }
            loadVoiceprintStatus();
            loadVpMatrix();
            audioSamples = [];
            updateRecStatus();
        } else {
            showToast('注册失败: ' + (res.error || res.message || '未知错误'), 'error');
        }
    } catch (e) {
        showToast('注册失败: ' + e.message, 'error');
    } finally {
        // 切回原模型，保持用户原本的识别配置不变
        if (prevModel && targetModel && targetModel !== prevModel) {
            try { await post('/api/set_voiceprint_model', { model_id: prevModel }); }
            catch (e) { console.error('恢复模型失败:', e); }
        }
        trainBtn.innerText = '注册声纹';
        trainBtn.disabled = audioSamples.length < 3;
    }
}

// --- 声纹二次增强 ---
let enhanceSamples = []; // 用于增强的样本

async function startEnhancementRecording() {
    if (!currentUser) {
        showToast('请先选择用户', 'warn');
        return;
    }

    // 检查是否已注册声纹
    try {
        const data = await getJSON(`/api/voiceprint_status/${currentUser}`);
        if (!data) return;
        if (!data.status || data.status.status !== 'active') {
            showToast('请先注册声纹，再进行二次增强', 'warn');
            return;
        }
    } catch (e) {
        showToast('检查声纹状态失败: ' + e.message, 'error');
        return;
    }

    // 检查麦克风权限
    try {
        const testStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        testStream.getTracks().forEach(t => t.stop());
    } catch (e) {
        showToast('无法访问麦克风: ' + e.message, 'error');
        return;
    }

    // 打开录制弹窗(增强): 与注册同一弹窗, 最少 2 段
    vpRecOpen('enhance');
}

function updateEnhanceStatus() {
    const n = enhanceSamples.length;
    const btn = document.getElementById('enhance-record-btn');
    if (btn) btn.innerText = `增强录制 (${n}/${SAMPLE_TARGET})`;
    const upBtn = document.getElementById('enhance-upload-btn');
    if (upBtn) upBtn.innerText = `上传增强 (${n}/${SAMPLE_TARGET})`;
    const enhance = document.getElementById('enhance-btn');
    if (enhance) enhance.disabled = n < 2;
}

async function enhanceVoiceprint() {
    if (!currentUser) {
        showToast('请先选择用户', 'warn');
        return;
    }
    if (enhanceSamples.length < 2) {
        showToast('需要先准备2个增强样本（录制或上传均可）', 'warn');
        return;
    }

    const enhanceBtn = document.getElementById('enhance-btn');
    enhanceBtn.innerText = '正在增强...';
    enhanceBtn.disabled = true;

    try {
        const res = await post('/api/update_voiceprint', {
            username: currentUser,
            audio_samples: enhanceSamples
        });

        if (res.status === 'success') {
            showToast('声纹增强成功！\n' + '版本: ' + (res.metadata?.version || 'N/A') + '\n' + '累计样本数: ' + (res.metadata?.training_samples || 'N/A'), 'success', 3500);
            loadVoiceprintStatus();
            loadVpMatrix();
            enhanceSamples = [];
            updateEnhanceStatus();
        } else {
            showToast('增强失败: ' + (res.error || res.message || '未知错误'), 'error');
        }
    } catch (e) {
        showToast('增强失败: ' + e.message, 'error');
    } finally {
        enhanceBtn.innerText = '二次增强';
        enhanceBtn.disabled = enhanceSamples.length < 2;
    }
}

