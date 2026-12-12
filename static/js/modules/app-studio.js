'use strict';
// 声纹智能导播一体台 — 统一导播与总览前端控制器 (v20261207b)
// 严格遵守安全契约：不读写令牌到本地存储、不使用 innerHTML 渲染远端数据、区分 401 与 403、写操作不自动重试。

(function () {
    const $ = id => document.getElementById(id);

    const STATE = {
        mode: 'standalone',
        directorConfigured: false,
        directorReachable: false,
        operatorState: 'locked',
        armed: false,
        bootEpoch: null,
        sources: [],
        activeLayout: null,
        draftLayout: null,
        layoutRevision: 0,
        activeLayoutSourceIds: new Set(),
        tv2SourceId: null,
        physical: [],
        bindings: [],
        outputDrafts: {},
        speakerBindings: [],
        outputStatus: null,
        presentation: null,
        credentials: { available: false, refs: [] },
        overlays: {},
        overlayRevision: 0,
        cast: null,
        tv3Windows: [],
        tv3Placed: null,
        tv3RestoreCount: 0,
        panelMeta: {},
        livePollBusy: false,
        heavyPollBusy: false,
        currentTab: 'main',
    };

    const PREVIEWS = new Map();
    let hotkeys = null;
    const reconnectSources = new Map();
    function preference(key, fallback) {
        try { return localStorage.getItem(key) ?? fallback; } catch { return fallback; }
    }
    function savePreference(key, value) {
        try { localStorage.setItem(key, value); } catch { /* Storage may be disabled. */ }
    }
    let castPanelOpen = preference('hongwai_cast_panel_open', 'false') === 'true';
    let autoReconnect = preference('hongwai_auto_reconnect', 'true') !== 'false';
    function sourceIsCasting(id) { return (STATE.cast?.slots || []).some(s => s.source_id === id && s.active); }
    function reconnectState(id) {
        if (!reconnectSources.has(id)) reconnectSources.set(id, { received: false, manual: false, attempts: 0, nextAt: 0, busy: false });
        return reconnectSources.get(id);
    }
    function manualSourceAction(source, disconnect) {
        const r = reconnectState(source.source_id);
        r.manual = disconnect;
        r.nextAt = 0;
        if (!disconnect) r.attempts = 0;
        return runDirectorWrite(`/api/director/sources/${encodeURIComponent(source.source_id)}/${disconnect ? 'disconnect' : 'connect'}`, 'POST', {}, disconnect ? `已断开「${source.alias}」` : `正在连接「${source.alias}」`);
    }
    function inspectReconnectSources() {
        const ids = new Set(STATE.sources.map(s => s.source_id));
        for (const id of reconnectSources.keys()) if (!ids.has(id)) reconnectSources.delete(id);
        for (const s of STATE.sources) {
            const r = reconnectState(s.source_id);
            const casting = sourceIsCasting(s.source_id);
            if (panelIsStale('sources') || panelIsStale('cast')) { r.nextAt = 0; continue; }
            if (casting) { r.received = false; r.nextAt = 0; continue; }
            if (s.status === 'receiving') {
                if (!casting) r.received = true;
                r.attempts = 0; r.nextAt = 0;
                continue;
            }
            if (!autoReconnect || !r.received || r.manual || r.busy || r.attempts >= 5
                || STATE.operatorState !== 'unlocked' || panelIsStale('sources') || panelIsStale('cast')
                || ['auth_failed', 'password_required', 'session_disconnected', 'cast_stream_closed'].includes(s.last_error)) {
                r.nextAt = 0; continue;
            }
            if (!['disconnected', 'stale', 'failed', 'error'].includes(s.status)) continue;
            if (!r.nextAt) r.nextAt = Date.now() + [8000, 16000, 30000][Math.min(r.attempts, 2)];
            if (Date.now() < r.nextAt) continue;
            r.attempts++; r.busy = true;
            r.nextAt = Date.now() + [8000, 16000, 30000][Math.min(r.attempts, 2)];
            runDirectorWrite(`/api/director/sources/${encodeURIComponent(s.source_id)}/connect`, 'POST', {}, `正在温和重连「${s.alias}」`)
                .catch(() => {}).finally(() => { r.busy = false; });
        }
    }
    function renderConfigurationWarnings() {
        const ids = new Set(STATE.sources.map(s => s.source_id));
        const messages = [];
        for (const b of [...STATE.bindings, ...STATE.speakerBindings]) {
            if (b.source_id && !ids.has(b.source_id)) messages.push(`讲者『${b.username || b.speaker || b.role || '未知讲者'}』绑定的画面已不存在，声纹切屏会失败，请到『声纹与讲者』重新绑定。`);
        }
        if ((STATE.activeLayout?.regions || []).some(r => r.source_id && !ids.has(r.source_id))) messages.push('布局分区引用的画面已不存在，请到画面排版重新选择来源并应用布局。');
        for (const s of STATE.sources) if (['password_required', 'auth_failed'].includes(s.last_error || s.status)) messages.push(`来源『${s.alias || s.source_id}』需要补选或核对连接密码。`);
        for (const id of ['studio-warnings-main', 'studio-warnings-video']) {
            const box = $(id);
            if (!box) continue;
            box.replaceChildren(); box.hidden = !messages.length;
            for (const message of messages) box.append(el('div', message));
        }
    }
    let previewFps = 5;
    let previewTimer = null;
    let livePollTimer = null;

    const SOURCE_STATUS_TEXT = {
        receiving: ['接收中', 'ok'],
        connected: ['已连接待出图', 'warn'],
        connecting: ['连接中', 'warn'],
        stale: ['画面停滞', 'warn'],
        disconnected: ['未连接', 'err'],
    };

    const ERROR_CODE_CN = {
        password_required: '来源电脑需要连接密码，请先为此来源选择密码',
        cast_stream_closed: '高速投屏已停止',
        peer_restarting: '来源电脑正在重启连接',
        peer_rejected: '来源电脑拒绝了连接',
        auth_failed: '连接密码不正确',
        peer_disconnected: '来源电脑已断开连接',
        connection_refused: '无法连接来源电脑（请检查发送端是否已启动及端口）',
        connection_timeout: '连接来源电脑超时',
        remote_display_unavailable: '来源电脑的所选屏幕不可用',
        source_not_in_tv1_layout: '请先将该画面加入 TV1 布局',
        source_offline: '该画面尚未连接',
        receiver_error: '接收端连接异常',
        session_disconnected: '已手动断开',
    };

    const RECEIPT_TEXT = {
        submitted: ['已提交指令，等待确认', 'warn'],
        completed: ['执行完成', 'ok'],
        failed: ['执行未成功', 'err'],
        unknown: ['结果待确认，请刷新画面后核对，勿重复点击', 'warn'],
        rejected: ['未执行（当前控制状态不允许）', 'warn'],
    };

    const ROLE_META = [
        ['tv1_layout', 'TV1 总览电视', '显示多路电脑画面的总览排版'],
        ['tv2_program', 'TV2 主讲特写电视', '全屏显示当前发言讲者的电脑画面'],
        ['tv3_presentation', 'TV3 演示电视', '显示正在放映的 PPT / 网页演示画面'],
        ['operator_console', '操作员屏幕', '本机控制操作屏（仅做标识，不铺满覆盖）'],
    ];

    const PRESET_TEMPLATES = {
        single: {
            name: '单画面',
            labels: ['主画面'],
            rects: [[0, 0, 1, 1]],
        },
        split2: {
            name: '左右双分',
            labels: ['左侧画面', '右侧画面'],
            rects: [[0, 0, 0.5, 1], [0.5, 0, 0.5, 1]],
        },
        big1small3: {
            name: '一大三小',
            labels: ['主大画面', '右侧上格', '右侧中格', '右侧下格'],
            rects: [
                [0, 0, 0.75, 1],
                [0.75, 0, 0.25, 1 / 3],
                [0.75, 1 / 3, 0.25, 1 / 3],
                [0.75, 2 / 3, 0.25, 1 / 3],
            ],
        },
        grid2x2: {
            name: '四宫格',
            labels: ['左上格', '右上格', '左下格', '右下格'],
            rects: [
                [0, 0, 0.5, 0.5],
                [0.5, 0, 0.5, 0.5],
                [0, 0.5, 0.5, 0.5],
                [0.5, 0.5, 0.5, 0.5],
            ],
        },
    };

    function el(tag, text, className) {
        const node = document.createElement(tag);
        if (text !== undefined && text !== null) node.textContent = String(text);
        if (className) node.className = className;
        return node;
    }

    function makeUuid() {
        if (window.crypto && typeof window.crypto.randomUUID === 'function') {
            return window.crypto.randomUUID();
        }
        return 'req-' + Date.now() + '-' + Math.random().toString(16).slice(2, 10);
    }

    function feedback(text, tone) {
        const bar = $('studio-action-feedback');
        if (bar) {
            bar.textContent = text;
            bar.className = 'action-feedback-bar' + (tone ? ' ' + tone : '');
        }
        if (typeof showToast === 'function' && (tone === 'err' || tone === 'ok')) {
            showToast(text, tone === 'err' ? 'error' : 'success', 3200);
        }
    }

    function errorMessageFrom(payload, fallback) {
        const err = payload && (payload.error || payload.director_error);
        if (err && typeof err === 'object' && err.message) {
            return err.suggested_action ? `${err.message}（建议：${err.suggested_action}）` : err.message;
        }
        if (typeof err === 'string' && ERROR_CODE_CN[err]) return ERROR_CODE_CN[err];
        return fallback || '操作未完成，请稍后重试';
    }

    async function studioFetch(path, options) {
        const rawOpts = options || {};
        const stayOn401 = Boolean(rawOpts.stayOn401);
        const opts = Object.assign({ credentials: 'same-origin', cache: 'no-store' }, rawOpts);
        delete opts.stayOn401;
        if (opts.body !== undefined && typeof opts.body !== 'string') {
            opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
            opts.body = JSON.stringify(opts.body);
        }
        const res = await fetch(path, opts);
        const ct = (res.headers.get('content-type') || '').toLowerCase();
        const data = ct.includes('application/json') ? await res.json().catch(() => null) : null;
        if (res.status === 401) {
            if (stayOn401) {
                // 区分主登录失效与导播口令错误：先核对主会话是否仍有效
                try {
                    const chk = await fetch('/api/auth/session', { credentials: 'same-origin', cache: 'no-store' });
                    if (chk.status === 401) {
                        window.location.assign('/auth');
                        throw new Error('主登录已失效，正在返回登录页');
                    }
                } catch (chkErr) {
                    if (chkErr && chkErr.message && chkErr.message.includes('主登录已失效')) throw chkErr;
                }
                const err = new Error(errorMessageFrom(data, '导播口令不正确，请重新输入'));
                err.httpStatus = 401;
                err.payload = data;
                throw err;
            }
            window.location.assign('/auth');
            throw new Error('登录已失效，正在返回登录页');
        }
        if (res.status === 403) {
            if (data && data.error && (data.error.code === 'operator_locked' || data.error.code === 'operator_expired')) {
                STATE.operatorState = data.error.code === 'operator_expired' ? 'expired' : 'locked';
                renderUnlockBanner();
                renderGuideReadiness();
            }
            const err = new Error(errorMessageFrom(data, '当前未解锁导播控制权限'));
            err.httpStatus = 403;
            err.payload = data;
            throw err;
        }
        if (!res.ok) {
            const err = new Error(errorMessageFrom(data, `请求未成功（状态 ${res.status}）`));
            err.httpStatus = res.status;
            err.payload = data;
            throw err;
        }
        return data;
    }

    function clearPreviews() {
        for (const [id, st] of PREVIEWS) {
            if (st.controller) st.controller.abort();
            if (st.url) URL.revokeObjectURL(st.url);
            st.url = null;
            st.busy = false;
            const img = $(id);
            if (img) img.removeAttribute('src');
        }
    }

    function setPreviewPlaceholder(which, text, show) {
        const ph = $(`studio-${which}-placeholder`);
        if (!ph) return;
        ph.textContent = text;
        ph.style.display = show ? 'flex' : 'none';
    }

    async function fetchPreview(which) {
        if (document.hidden || STATE.currentTab !== 'main') return;
        if (STATE.mode !== 'stack' || STATE.operatorState !== 'unlocked') return;
        const imgId = `studio-${which}-img`;
        let st = PREVIEWS.get(imgId);
        if (!st) {
            st = { busy: false, url: null, controller: null };
            PREVIEWS.set(imgId, st);
        }
        if (st.busy) return;
        st.busy = true;
        st.controller = new AbortController();
        try {
            const res = await fetch(`/api/director/preview/${which}.bmp`, {
                credentials: 'same-origin',
                cache: 'no-store',
                signal: st.controller.signal,
            });
            if (res.status === 401) {
                window.location.assign('/auth');
                return;
            }
            if (res.status === 403) {
                STATE.operatorState = 'expired';
                clearPreviews();
                renderUnlockBanner();
                return;
            }
            if (!res.ok) {
                setPreviewPlaceholder(which, '等待画面信号…', true);
                return;
            }
            const blob = await res.blob();
            if (document.hidden || STATE.currentTab !== 'main') return;
            const url = URL.createObjectURL(blob);
            const img = $(imgId);
            if (img) img.src = url;
            if (st.url) URL.revokeObjectURL(st.url);
            st.url = url;
            setPreviewPlaceholder(which, '', false);
            const rateEl = $(`studio-${which}-rate`);
            if (rateEl) rateEl.textContent = `实时监看 · ${previewFps} 帧/秒`;
        } catch (_) {
            if (!document.hidden && STATE.operatorState === 'unlocked') {
                setPreviewPlaceholder(which, '预览暂时不可用', true);
            }
        } finally {
            st.busy = false;
            st.controller = null;
        }
    }

    function startPreviewLoop() {
        if (previewTimer) clearInterval(previewTimer);
        const sel = $('studio-preview-fps');
        const val = sel ? sel.value : '5';
        previewFps = ['1', '5', '10'].includes(val) ? Number(val) : 5;
        if (sel) sel.value = String(previewFps);
        previewTimer = setInterval(() => {
            if (!document.hidden && STATE.currentTab === 'main' && STATE.operatorState === 'unlocked') {
                fetchPreview('tv1');
                fetchPreview('tv2');
            }
        }, Math.round(1000 / previewFps));
    }

    function isDirectorPollable() {
        return STATE.mode === 'stack' && (STATE.operatorState === 'unlocked' || STATE.operatorState === 'unavailable');
    }

    function panelIsStale(name) {
        const meta = STATE.panelMeta[name];
        return Boolean(meta && (meta.stale || meta.error));
    }

    function panelStaleNote(name) {
        const meta = STATE.panelMeta[name];
        if (!meta || (!meta.stale && !meta.error)) return '';
        const msg = (meta.error && meta.error.message) ? meta.error.message : '数据已过期，等待重新同步';
        return `状态待确认（${msg}）`;
    }

    function renderUnlockBanner() {
        hotkeys?.sync();
        const banner = $('director-unlock-banner');
        const text = $('director-unlock-text');
        const form = $('director-unlock-form');
        const lockBtn = $('header-lock-director-btn');
        if (!banner) return;

        if (STATE.mode !== 'stack' || !STATE.directorConfigured) {
            banner.hidden = false;
            banner.className = 'unlock-banner';
            if (text) text.textContent = '当前以单机声控模式运行，未连接视频导播引擎；收音、声纹与脚本功能可正常使用。';
            if (form) form.hidden = true;
            if (lockBtn) lockBtn.hidden = true;
            return;
        }
        if (STATE.operatorState === 'unlocked') {
            banner.hidden = true;
            if (lockBtn) lockBtn.hidden = false;
            return;
        }
        closeCastPassphraseDrawer();
        banner.hidden = false;
        if (form) form.hidden = false;
        if (lockBtn) lockBtn.hidden = true;
        if (STATE.operatorState === 'expired') {
            banner.className = 'unlock-banner error-tone';
            if (text) text.textContent = '导播引擎会话已失效（可能因服务重启），请输入本次启动窗口里的导播口令重新连接。';
            return;
        }
        if (STATE.operatorState === 'unavailable') {
            banner.className = 'unlock-banner error-tone';
            if (text) text.textContent = '暂时无法联系导播引擎，正在自动重试恢复连接…';
            if (form) form.hidden = true;
            if (lockBtn) lockBtn.hidden = false;
            return;
        }
        banner.className = 'unlock-banner';
        if (text) text.textContent = '导播控制尚未连接，请输入导播口令解锁画面监看、切屏与电视绑定功能。';
    }

    function renderCommandBar() {
        const pill = $('studio-arm-pill');
        const armBtn = $('studio-arm-btn');
        const disarmBtn = $('studio-disarm-btn');
        const unlocked = STATE.mode === 'stack' && STATE.operatorState === 'unlocked';
        const statusStale = panelIsStale('status');

        if (pill) {
            if (!unlocked) {
                pill.textContent = STATE.operatorState === 'unavailable' ? '导播暂时不可达' : (STATE.mode === 'stack' ? '导播未连接' : '单机模式');
                pill.className = 'arm-pill';
            } else if (statusStale) {
                pill.textContent = '联动状态待确认';
                pill.className = 'arm-pill disarmed';
            } else if (STATE.armed) {
                pill.textContent = '已允许自动联动';
                pill.className = 'arm-pill armed';
            } else {
                pill.textContent = '已暂停自动联动';
                pill.className = 'arm-pill disarmed';
            }
        }
        if (armBtn) {
            armBtn.disabled = !unlocked || STATE.armed;
            armBtn.hidden = !unlocked;
            armBtn.textContent = STATE.armed ? '● 自动联动已开启' : '开启自动联动';
            armBtn.className = (STATE.armed ? 'btn-state-live' : 'primary') + ' small-btn';
        }
        if (disarmBtn) {
            disarmBtn.disabled = !unlocked || !STATE.armed;
            disarmBtn.className = 'btn-state-danger-outline small-btn';
            disarmBtn.textContent = '停止自动联动';
        }
    }

    function sourceDisplayName(sourceId) {
        if (!sourceId) return '未选择';
        const hit = STATE.sources.find(s => s.source_id === sourceId);
        return hit ? hit.alias : sourceId;
    }

    function renderTv2Switcher() {
        const grid = $('studio-tv2-grid');
        const manualWrap = $('studio-tv2-manual-row');
        const badge = $('studio-tv2-current-badge');
        if (badge) {
            badge.textContent = STATE.tv2SourceId
                ? `当前播出：${sourceDisplayName(STATE.tv2SourceId)}`
                : '当前未选定画面';
            badge.className = 'monitor-overlay-tag' + (STATE.tv2SourceId ? ' live' : '');
        }
        if (!grid) return;
        grid.replaceChildren();
        if (manualWrap) manualWrap.replaceChildren();

        if (STATE.mode !== 'stack' || STATE.operatorState !== 'unlocked') {
            grid.append(el('div', '连接导播引擎后即可一键切换画面', 'status-text'));
            return;
        }
        if (!STATE.sources.length) {
            grid.append(el('div', '尚未添加电脑画面，请先前往「画面与电视」添加', 'status-text'));
            return;
        }
        const staleSources = panelStaleNote('sources') || panelStaleNote('layout');
        if (staleSources) {
            grid.append(el('div', `⚠️ ${staleSources}`, 'status-text'));
        }

        const inTv1 = [];
        const outsideTv1 = [];
        for (const s of STATE.sources) {
            if (STATE.activeLayoutSourceIds.has(s.source_id)) inTv1.push(s);
            else outsideTv1.push(s);
        }

        const list = inTv1.length ? inTv1 : STATE.sources;
        for (const s of list) {
            const online = s.status === 'receiving';
            const onAir = STATE.tv2SourceId === s.source_id;
            const tile = document.createElement('button');
            tile.type = 'button';
            tile.className = 'switch-tile' + (onAir ? ' on-air btn-state-on' : '') + (!online ? ' offline' : '');
            tile.disabled = !online;
            tile.append(el('span', s.alias || s.source_id, 'tile-name'));
            const subText = onAir
                ? '● 正在 TV2 播出'
                : (online ? '点击切至 TV2' : (SOURCE_STATUS_TEXT[s.status] ? SOURCE_STATUS_TEXT[s.status][0] : '离线'));
            tile.append(el('span', subText, 'tile-sub'));
            tile.addEventListener('click', () => selectTv2Program(s.source_id, s.alias));
            grid.append(tile);
        }

        const otherOnline = outsideTv1.filter(s => s.status === 'receiving');
        if (manualWrap && inTv1.length && otherOnline.length) {
            manualWrap.hidden = false;
            manualWrap.append(el('span', '不在 TV1 宫格内（仅支持手动切换）：'));
            for (const s of otherOnline) {
                const btn = el('button', `${s.alias}（手动）`, 'secondary small-btn');
                btn.type = 'button';
                btn.addEventListener('click', () => selectTv2Program(s.source_id, s.alias));
                manualWrap.append(btn);
            }
        } else if (manualWrap) {
            manualWrap.hidden = true;
        }
    }

    function detectPresetKey(layout) {
        if (!layout || !Array.isArray(layout.regions)) return null;
        const n = layout.regions.length;
        if (n === 1) return 'single';
        if (n === 2) return 'split2';
        if (n === 4) {
            const firstW = layout.regions[0]?.rect?.w || 0;
            return firstW > 0.6 ? 'big1small3' : 'grid2x2';
        }
        return null;
    }

    function renderTv1LayoutEditor() {
        const slotGrid = $('studio-layout-slots');
        const applyBtn = $('studio-layout-apply-btn');
        const discardBtn = $('studio-layout-discard-btn');
        const revLabel = $('studio-layout-rev');
        const unlocked = STATE.mode === 'stack' && STATE.operatorState === 'unlocked';

        if (applyBtn) applyBtn.disabled = !unlocked || !STATE.draftLayout;
        if (discardBtn) discardBtn.disabled = !unlocked || !STATE.draftLayout;
        if (revLabel) revLabel.textContent = STATE.layoutRevision ? `当前版本 #${STATE.layoutRevision}` : '';

        const activePreset = detectPresetKey(STATE.draftLayout || STATE.activeLayout);
        document.querySelectorAll('.preset-chip[data-preset]').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.preset === activePreset);
            btn.disabled = !unlocked || !STATE.sources.length;
        });

        if (!slotGrid) return;
        slotGrid.replaceChildren();
        const layout = STATE.draftLayout || STATE.activeLayout;
        if (!unlocked || !layout || !Array.isArray(layout.regions) || !layout.regions.length) {
            slotGrid.append(el('div', unlocked ? '请先在上方选择一种排版样式' : '连接导播引擎后可编排 TV1 画面', 'status-text'));
            return;
        }

        const preset = activePreset ? PRESET_TEMPLATES[activePreset] : null;
        layout.regions.forEach((reg, idx) => {
            const box = el('div', undefined, 'slot-item');
            const title = (preset && preset.labels[idx]) ? preset.labels[idx] : `画面格 ${idx + 1}`;
            const lbl = el('label', title);
            const sel = document.createElement('select');
            const ids = new Set(STATE.sources.map(s => s.source_id));
            if (reg.source_id && !ids.has(reg.source_id)) {
                const o = el('option', reg.source_id);
                o.value = reg.source_id;
                sel.append(o);
            }
            for (const s of STATE.sources) {
                const statusLabel = s.status === 'receiving' ? '在线' : '未连';
                const o = el('option', `${s.alias}（${statusLabel}）`);
                o.value = s.source_id;
                sel.append(o);
            }
            sel.value = reg.source_id || '';
            sel.addEventListener('change', () => {
                if (!STATE.draftLayout) STATE.draftLayout = JSON.parse(JSON.stringify(layout));
                STATE.draftLayout.regions[idx].source_id = sel.value;
            });
            box.append(lbl, sel);
            slotGrid.append(box);
        });
    }

    function applyLayoutPreset(key) {
        const tpl = PRESET_TEMPLATES[key];
        if (!tpl || !STATE.sources.length) {
            feedback('请先在「画面与电视」中添加电脑画面', 'warn');
            return;
        }
        const ordered = STATE.sources.filter(s => s.status === 'receiving')
            .concat(STATE.sources.filter(s => s.status !== 'receiving'));
        STATE.draftLayout = {
            name: tpl.name,
            regions: tpl.rects.map((r, i) => ({
                region_id: makeUuid(),
                source_id: ordered[i % ordered.length].source_id,
                rect: { x: r[0], y: r[1], w: r[2], h: r[3] },
                fit: 'contain',
                z_order: i,
            })),
        };
        renderTv1LayoutEditor();
        feedback(`已选择「${tpl.name}」草稿，点击「应用到 TV1」立即生效`, 'warn');
    }

    function renderTv3Controls() {
        const p = STATE.presentation;
        const posEl = $('studio-tv3-pos');
        const stateEl = $('studio-tv3-state');
        const backendSel = $('studio-tv3-backend');
        const deckInput = $('studio-tv3-deck');

        if (!p || STATE.operatorState !== 'unlocked') {
            if (posEl) posEl.textContent = '第 -- 页';
            if (stateEl) stateEl.textContent = STATE.mode === 'stack' ? '未连接导播' : '单机模式';
            return;
        }
        const page = p.page != null ? p.page : '--';
        const total = p.total_pages != null ? ` / ${p.total_pages}` : '';
        const step = p.step ? ` · 步 ${p.step}` : '';
        if (posEl) posEl.textContent = `第 ${page}${total} 页${step}`;
        const backendLabel = p.backend === 'native' ? '本机 PPT / WPS' : (p.backend === 'html' ? '网页演示' : '未选择后端');
        const connLabel = p.connected ? '已连上文稿' : '未检测到放映';
        if (stateEl) stateEl.textContent = `${backendLabel} · ${connLabel}`;
        if (backendSel && (p.backend === 'native' || p.backend === 'html') && document.activeElement !== backendSel) {
            backendSel.value = p.backend;
        }
        if (deckInput && p.bound_deck_id && document.activeElement !== deckInput && !deckInput.value) {
            deckInput.value = p.bound_deck_id;
        }
    }

    function renderSourcesPage() {
        const list = $('studio-sources-grid');
        if (!list) return;
        list.replaceChildren();
        if (STATE.mode !== 'stack' || STATE.operatorState !== 'unlocked') {
            list.append(el('div', '连接导播引擎后即可查看和管理电脑画面源', 'status-text'));
            return;
        }
        if (!STATE.sources.length) {
            list.append(el('div', '暂无电脑画面，请点击右上角「＋ 添加电脑画面」', 'status-text'));
            return;
        }
        const srcStale = panelStaleNote('sources');
        if (srcStale) {
            list.append(el('div', `⚠️ ${srcStale}`, 'status-text'));
        }
        for (const s of STATE.sources) {
            const [stText, stTone] = SOURCE_STATUS_TEXT[s.status] || ['未知状态', 'warn'];
            const card = el('div', undefined, 'entity-card' + (stTone === 'ok' ? ' online' : (s.last_error ? ' warn' : '')));
            const slot = (STATE.cast?.slots || []).find(slot => slot.source_id === s.source_id);
            const fixed = /^win_[1-4]$/.test(s.source_id);
            const slotNumber = slot?.slot || (fixed ? Number(s.source_id.slice(4)) : null);
            const castPort = slot?.port || ((STATE.cast?.base_port || 22118) + slotNumber - 1);
            const casting = slot?.active === true;
            const head = el('div', undefined, 'entity-head');
            head.append(el('span', s.alias || s.source_id, 'entity-title'));
            head.append(el('span', stText, `pill-state ${stTone}`));
            if (casting) head.append(el('span', `高速投屏中 · 端口 ${castPort}`, 'cast-active-badge'));
            card.append(head);

            const metaLines = [
                ...(casting ? [`当前接入：新版高速投屏（来自 ${slot.peer_ip || '未知'} → 本机端口 ${castPort}，无需点连接）`]
                    : [fixed ? `可用方式：新版高速投屏（机位 ${slotNumber} · 本机端口 ${castPort}）或旧版直连` : '接入方式：旧版直连']),
                `旧版直连地址：${s.endpoint.host}:${s.endpoint.port}`,
                `远端屏幕编号：屏幕 ${s.endpoint.remote_display}`,
            ];
            if (s.status === 'receiving' && s.last_frame_age_ms != null) {
                metaLines.push(`画面活跃（已接收 ${s.last_frame_seq || 0} 帧）`);
            }
            const ov = STATE.overlays && STATE.overlays[s.source_id];
            if (ov && ov.enabled) {
                const scope = (ov.show_on_tv1 && ov.show_on_tv2) ? 'TV1 + TV2'
                    : (ov.show_on_tv1 ? '仅 TV1' : (ov.show_on_tv2 ? '仅 TV2' : '未勾选屏幕'));
                const ovLabel = ov.mode === 'image' ? '图片标签' : `文字「${ov.text || ''}」`;
                metaLines.push(`画面标签：${ovLabel}（${scope}）`);
            } else if (ov) {
                metaLines.push('画面标签：已关闭');
            }
            if (s.last_error) {
                const reason = ERROR_CODE_CN[s.last_error] || '连接异常，请检查发送端与密码';
                metaLines.push(`原因：${reason}`);
            }
            const meta = el('div', undefined, 'entity-meta');
            for (const line of metaLines) meta.append(el('div', line));
            card.append(meta);

            const acts = el('div', undefined, 'entity-actions');
            const isReceiving = s.status === 'receiving';
            const isConnecting = s.status === 'connecting';
            const connLabel = casting ? '改用旧版直连' : (isReceiving ? '✓ 已连接（重连）' : (isConnecting ? '连接中…' : '旧版连接'));
            const connClass = casting ? 'secondary small-btn' : (isReceiving ? 'btn-state-on small-btn' : (isConnecting ? 'secondary small-btn' : 'primary small-btn'));
            const connBtn = el('button', connLabel, connClass);
            connBtn.type = 'button';
            connBtn.addEventListener('click', () => manualSourceAction(s, false));
            const discBtn = el('button', '断开连接', 'btn-state-danger-outline small-btn');
            discBtn.type = 'button';
            discBtn.disabled = !casting && s.status === 'disconnected';
            discBtn.addEventListener('click', () => manualSourceAction(s, true));
            const ovBtn = el('button', '🏷 画面标签', 'secondary small-btn');
            ovBtn.type = 'button';
            ovBtn.addEventListener('click', () => openOverlayEditor(s.source_id, s.alias));
            const delBtn = el('button', '删除', 'danger small-btn');
            delBtn.type = 'button';
            delBtn.addEventListener('click', () => {
                if (confirm(`确定删除电脑画面「${s.alias}」？`)) {
                    runDirectorWrite(`/api/director/sources/${encodeURIComponent(s.source_id)}`, 'DELETE', undefined, `已删除「${s.alias}」`);
                }
            });
            const editBtn = el('button', '编辑', 'secondary small-btn');
            editBtn.type = 'button';
            editBtn.addEventListener('click', () => openSourceEditor(s));
            acts.append(connBtn, discBtn, editBtn, ovBtn, delBtn);
            card.append(acts);
            list.append(card);
        }
    }

    function renderCredentialsSection() {
        const list = $('studio-cred-list');
        const sel = $('src-cred-ref');
        if (sel) {
            const cur = sel.value;
            sel.replaceChildren();
            const noneOpt = el('option', '无需密码');
            noneOpt.value = '';
            sel.append(noneOpt);
            for (const ref of (STATE.credentials.refs || [])) {
                const opt = el('option', ref);
                opt.value = ref;
                sel.append(opt);
            }
            if ((STATE.credentials.refs || []).includes(cur)) sel.value = cur;
        }
        if (!list) return;
        list.replaceChildren();
        const refs = STATE.credentials.refs || [];
        if (!refs.length) {
            list.append(el('span', '暂无保存的连接密码组', 'status-text'));
            return;
        }
        for (const ref of refs) {
            const chip = el('div', undefined, 'entity-card');
            chip.style.padding = '10px 12px';
            const row = el('div', undefined, 'entity-head');
            row.append(el('span', `🔑 密码组：${ref}`, 'entity-title'));
            const del = el('button', '删除', 'danger small-btn');
            del.type = 'button';
            del.addEventListener('click', () => {
                if (confirm(`确定删除密码组「${ref}」？`)) {
                    runDirectorWrite(`/api/director/credentials/${encodeURIComponent(ref)}`, 'DELETE', undefined, `已删除密码组「${ref}」`);
                }
            });
            row.append(del);
            chip.append(row);
            list.append(chip);
        }
    }

    function formatDisplayLabel(p, idx) {
        const name = (p.friendly_name && p.friendly_name.trim()) ? p.friendly_name.trim() : `显示器 ${idx + 1}`;
        const dims = (p.bounds && p.bounds.width && p.bounds.height)
            ? `${p.bounds.width}×${p.bounds.height}` : '';
        const primary = p.is_primary ? ' · 主屏' : '';
        return `${name}${dims ? '（' + dims + '）' : ''}${primary}`;
    }

    function renderPhysicalOutputs() {
        const grid = $('studio-outputs-grid');
        const warnBanner = $('studio-outputs-pending-warn');
        if (!grid) return;

        if (STATE.mode !== 'stack' || STATE.operatorState !== 'unlocked') {
            if (warnBanner) warnBanner.hidden = true;
            STATE.outputDrafts = {};
            grid.replaceChildren(el('div', '连接导播引擎后即可绑定三台电视与操作员屏幕', 'status-text'));
            return;
        }

        const bindings = Array.isArray(STATE.bindings) ? STATE.bindings : [];
        const rolesMap = STATE.outputStatus && (
            (STATE.outputStatus.roles && typeof STATE.outputStatus.roles === 'object')
                ? STATE.outputStatus.roles
                : null
        );
        const outputMode = STATE.outputStatus && STATE.outputStatus.mode;
        const outputPanelStale = panelIsStale('output_status') || panelIsStale('bindings') || panelIsStale('physical');
        const hasPending = bindings.some(b => {
            const st = rolesMap ? rolesMap[b.role] : null;
            return b.pending_rebind
                || (st && st.binding_state === 'pending_rebind')
                || STATE.physical.filter(p => p.device_path === b.device_path).length !== 1;
        });
        if (warnBanner) warnBanner.hidden = !hasPending;

        // 复用卡片与下拉框 DOM，避免定时轮询销毁 <select> 导致菜单自动关闭或选中值被重置
        const hasRoleCards = Boolean(grid.querySelector('[data-output-role]'));
        if (!hasRoleCards) grid.replaceChildren();

        let staleEl = grid.querySelector('[data-output-stale]');
        if (outputPanelStale) {
            const note = panelStaleNote('output_status') || panelStaleNote('bindings') || panelStaleNote('physical');
            if (!staleEl) {
                staleEl = el('div', '', 'status-text');
                staleEl.dataset.outputStale = '1';
                grid.prepend(staleEl);
            }
            staleEl.textContent = `⚠️ ${note}`;
        } else if (staleEl) {
            staleEl.remove();
        }

        const physSig = JSON.stringify(STATE.physical.map((p, idx) => [p.device_path, formatDisplayLabel(p, idx)]));
        const validPaths = new Set(STATE.physical.map(p => p.device_path));

        for (const [role, title, desc] of ROLE_META) {
            const bound = bindings.find(b => b.role === role);
            const matchedPhys = bound ? STATE.physical.find(p => p.device_path === bound.device_path) : null;
            const statusObj = rolesMap ? rolesMap[role] : null;
            const isVideoRole = role === 'tv1_layout' || role === 'tv2_program';

            let stateText = '未绑定';
            let stateTone = '';
            let cardClass = 'entity-card';
            let extraHint = '';

            if (bound) {
                if (bound.pending_rebind || !matchedPhys || (statusObj && statusObj.binding_state === 'pending_rebind')) {
                    stateText = '屏幕缺失，请重绑';
                    stateTone = 'err';
                    cardClass = 'entity-card warn';
                } else if (statusObj && statusObj.last_error) {
                    stateText = '输出异常';
                    stateTone = 'err';
                    cardClass = 'entity-card warn';
                    extraHint = ERROR_CODE_CN[statusObj.last_error] || '物理输出窗口存在异常，请重新核对连接';
                } else if (outputPanelStale || (isVideoRole && !statusObj)) {
                    stateText = '状态待确认';
                    stateTone = 'warn';
                    cardClass = 'entity-card warn';
                } else if (statusObj && statusObj.binding_state === 'active') {
                    if (isVideoRole && outputMode === 'visible' && statusObj.window_open === false) {
                        stateText = '输出窗口未打开';
                        stateTone = 'warn';
                        cardClass = 'entity-card warn';
                    } else {
                        stateText = '已绑定就绪';
                        stateTone = 'ok';
                        cardClass = 'entity-card online';
                    }
                } else if (!isVideoRole && matchedPhys) {
                    stateText = '已绑定就绪';
                    stateTone = 'ok';
                    cardClass = 'entity-card online';
                } else {
                    stateText = '状态待确认';
                    stateTone = 'warn';
                    cardClass = 'entity-card warn';
                }
            }

            let card = grid.querySelector(`[data-output-role="${role}"]`);
            if (!card) {
                card = el('div', undefined, cardClass);
                card.dataset.outputRole = role;

                const head = el('div', undefined, 'entity-head');
                head.append(el('span', title, 'entity-title'));
                const pill = el('span', stateText, 'pill-state' + (stateTone ? ' ' + stateTone : ''));
                pill.dataset.rolePill = '1';
                head.append(pill);
                card.append(head);
                card.append(el('div', desc, 'entity-meta'));

                const hintEl = el('div', extraHint, 'entity-meta');
                hintEl.dataset.roleHint = '1';
                hintEl.hidden = !extraHint;
                card.append(hintEl);

                const sel = document.createElement('select');
                sel.dataset.roleSelect = '1';
                sel.setAttribute('aria-label', `${title}显示器选择`);
                sel.addEventListener('change', () => {
                    STATE.outputDrafts[role] = sel.value;
                    card.updateBindingButtons();
                });
                sel.addEventListener('blur', () => {
                    if (sel.dataset.pendingRefresh === '1') {
                        delete sel.dataset.pendingRefresh;
                        renderPhysicalOutputs();
                    }
                });
                card.append(sel);

                const acts = el('div', undefined, 'entity-actions');
                const bindBtn = el('button', '绑定到此屏幕', 'primary small-btn');
                bindBtn.type = 'button';
                bindBtn.dataset.roleBind = '1';
                bindBtn.addEventListener('click', async () => {
                    const chosen = sel.value;
                    if (!chosen) {
                        feedback(`请先为「${title}」选择一块显示器`, 'warn');
                        return;
                    }
                    const res = await runDirectorWrite('/api/director/outputs/bind', 'POST', {
                        role, device_path: chosen, alias: title,
                    }, `已将「${title}」绑定到所选显示器`);
                    if (res) delete STATE.outputDrafts[role];
                });
                const unbindBtn = el('button', '解绑', 'secondary small-btn');
                unbindBtn.type = 'button';
                unbindBtn.dataset.roleUnbind = '1';
                unbindBtn.addEventListener('click', async () => {
                    const res = await runDirectorWrite(`/api/director/outputs/bind/${encodeURIComponent(role)}`, 'DELETE', undefined, `已解除「${title}」绑定`);
                    if (res) delete STATE.outputDrafts[role];
                });
                acts.append(bindBtn, unbindBtn);
                card.append(acts);
                grid.append(card);
            }

            card.className = cardClass;
            const pill = card.querySelector('[data-role-pill]');
            if (pill) {
                pill.textContent = stateText;
                pill.className = 'pill-state' + (stateTone ? ' ' + stateTone : '');
            }
            const hintEl = card.querySelector('[data-role-hint]');
            if (hintEl) {
                hintEl.textContent = extraHint;
                hintEl.hidden = !extraHint;
            }
            const unbindBtn = card.querySelector('[data-role-unbind]');
            if (unbindBtn) unbindBtn.disabled = !bound;

            const sel = card.querySelector('[data-role-select]');
            // Replace this callback on each poll so change events use current binding state.
            card.updateBindingButtons = () => {
                const bindBtn = card.querySelector('[data-role-bind]');
                const changed = Boolean(sel.value && bound && sel.value !== bound.device_path);
                const ready = Boolean(bound && stateTone === 'ok' && sel.value === bound.device_path);
                bindBtn.disabled = ready;
                bindBtn.className = (ready ? 'btn-state-on' : 'primary') + ' small-btn';
                bindBtn.textContent = ready ? '✓ 已绑定' : (!bound ? '绑定到此屏幕' :
                    (stateTone === 'err' ? '重新绑定' : (changed ? '切换并绑定' : '绑定到此屏幕')));
                bindBtn.title = ready ? '当前已绑定此显示器，改选其他显示器后可切换' : (!sel.value ? '请先从下拉框选择显示器' : '点击绑定到所选显示器');
                unbindBtn.className = 'btn-state-danger-outline small-btn';
                unbindBtn.textContent = '解除绑定';
                unbindBtn.disabled = !bound;
            };
            if (sel) {
                const isFocused = document.activeElement === sel;
                if (sel.dataset.optionsSig !== physSig) {
                    if (isFocused) {
                        sel.dataset.pendingRefresh = '1';
                    } else {
                        sel.replaceChildren();
                        const empty = el('option', '-- 请选择本机已接显示器 --');
                        empty.value = '';
                        sel.append(empty);
                        STATE.physical.forEach((p, idx) => {
                            const o = el('option', formatDisplayLabel(p, idx));
                            o.value = p.device_path;
                            sel.append(o);
                        });
                        sel.dataset.optionsSig = physSig;
                    }
                }
                if (!isFocused) {
                    const hasDraft = Object.prototype.hasOwnProperty.call(STATE.outputDrafts, role);
                    const draftVal = hasDraft ? STATE.outputDrafts[role] : null;
                    if (hasDraft && (draftVal === '' || validPaths.has(draftVal))) {
                        sel.value = draftVal;
                    } else {
                        if (hasDraft) delete STATE.outputDrafts[role];
                        sel.value = (bound && matchedPhys) ? bound.device_path : '';
                    }
                }
            }
            card.updateBindingButtons();
        }
    }

    function renderTv3WindowsPicker() {
        const selects = [$('studio-tv3-win-select'), $('studio-tv3-win-select-main')].filter(Boolean);
        const statusEls = [$('studio-tv3-win-status'), $('studio-tv3-win-status-main')].filter(Boolean);
        const keyOf = w => JSON.stringify([w.hwnd, w.pid, w.thread_id, w.class_name]);
        const winSig = JSON.stringify(STATE.tv3Windows.map(w => [keyOf(w), w.process_name, w.title, w.minimized]));

        for (const sel of selects) {
            if (document.activeElement === sel) continue;
            if (sel.dataset.optionsSig === winSig) continue;
            const prev = sel.value;
            sel.replaceChildren();
            const ph = el('option', '-- 选择要放到 TV3 的窗口（如 WPS 放映窗）--');
            ph.value = '';
            sel.append(ph);
            for (const w of STATE.tv3Windows) {
                const label = `${w.process_name ? '[' + w.process_name + '] ' : ''}${w.title}${w.minimized ? '（已最小化）' : ''}`;
                const o = el('option', label);
                o.value = keyOf(w);
                sel.append(o);
            }
            sel.value = STATE.tv3Windows.some(w => keyOf(w) === prev) ? prev : '';
            sel.dataset.optionsSig = winSig;
        }

        const p = STATE.tv3Placed;
        const txt = (p ? `当前已定位到 TV3：${p.title}` : '暂未定位本机窗口到 TV3')
            + (STATE.tv3RestoreCount > 0 ? `（可还原 ${STATE.tv3RestoreCount} 个）` : '');
        for (const s of statusEls) s.textContent = txt;
    }

    function syncSpeakerSourcePicker() {
        const picker = $('sv-source-picker');
        const input = $('sv-source-id');
        if (!picker || document.activeElement === picker) return;
        const srcSig = JSON.stringify(STATE.sources.map(s => [s.source_id, s.alias]));
        if (picker.dataset.optionsSig !== srcSig) {
            picker.replaceChildren();
            const ph = el('option', '-- 选择讲者对应的电脑画面 --');
            ph.value = '';
            picker.append(ph);
            for (const s of STATE.sources) {
                const o = el('option', `${s.alias}（${s.source_id}）`);
                o.value = s.source_id;
                picker.append(o);
            }
            picker.dataset.optionsSig = srcSig;
        }
        const current = input ? input.value : '';
        if (STATE.sources.some(s => s.source_id === current)) {
            picker.value = current;
        }
    }

    function setReadinessPill(id, text, tone) {
        const node = $(id);
        if (!node) return;
        node.textContent = text;
        node.className = 'pill-state' + (tone ? ' ' + tone : '');
    }

    function renderGuideReadiness() {
        // Tier 1: 服务连接
        setReadinessPill('chk-svc-voice', '已连接', 'ok');
        if (STATE.mode !== 'stack') {
            setReadinessPill('chk-svc-director', '单机模式未启用', 'warn');
            setReadinessPill('chk-svc-operator', '无需解锁', '');
        } else {
            setReadinessPill('chk-svc-director', STATE.directorReachable ? '已连接' : '未连通', STATE.directorReachable ? 'ok' : 'err');
            const opMap = {
                unlocked: ['已解锁', 'ok'],
                locked: ['未解锁', 'warn'],
                expired: ['已失效，需重连', 'err'],
                unavailable: ['暂时不可达', 'err'],
            };
            const [ot, otone] = opMap[STATE.operatorState] || ['未解锁', 'warn'];
            setReadinessPill('chk-svc-operator', ot, otone);
        }

        // Tier 2: 软件状态（数据过期或面板失败时不显示绿色就绪）
        const onlineCount = STATE.sources.filter(s => s.status === 'receiving').length;
        if (panelIsStale('sources')) {
            setReadinessPill('chk-sw-sources', '状态待确认', 'warn');
        } else {
            setReadinessPill('chk-sw-sources',
                STATE.sources.length ? `${onlineCount}/${STATE.sources.length} 路接收中` : '未添加',
                onlineCount > 0 ? 'ok' : 'warn');
        }
        const boundTvCount = (STATE.bindings || []).filter(b => b.role.startsWith('tv')).length;
        if (panelIsStale('bindings') || panelIsStale('output_status')) {
            setReadinessPill('chk-sw-outputs', '状态待确认', 'warn');
        } else {
            setReadinessPill('chk-sw-outputs', boundTvCount > 0 ? `已绑 ${boundTvCount} 台电视` : '待绑定', boundTvCount >= 2 ? 'ok' : 'warn');
        }
        if (panelIsStale('status') || STATE.operatorState !== 'unlocked') {
            setReadinessPill('chk-sw-armed', '状态待确认', 'warn');
        } else {
            setReadinessPill('chk-sw-armed', STATE.armed ? '已允许自动联动' : '已暂停', STATE.armed ? 'ok' : 'warn');
        }

        const tracksText = $('step1-text')?.textContent || '检查中';
        const micRunning = tracksText.includes('收音中') && !tracksText.includes('待开启');
        setReadinessPill('chk-sw-mic', tracksText, micRunning ? 'ok' : 'warn');
        const asrTxt = $('model-device')?.textContent || '';
        const vpTxt = $('vp-device')?.textContent || '';
        const modelsOk = asrTxt && !asrTxt.includes('未装载') && asrTxt !== '--' && vpTxt && !vpTxt.includes('未装载') && vpTxt !== '--';
        setReadinessPill('chk-sw-models', modelsOk ? '已装载就绪' : '待装载', modelsOk ? 'ok' : 'warn');
    }

    function applyOverviewPanels(result) {
        if (!result || typeof result !== 'object') return;
        if (result.operator_state) STATE.operatorState = result.operator_state;
        if (result.boot_epoch) STATE.bootEpoch = result.boot_epoch;
        const panels = result.panels || {};
        for (const [pname, pval] of Object.entries(panels)) {
            STATE.panelMeta[pname] = {
                stale: Boolean(pval && pval.stale),
                error: (pval && pval.error) || null,
                observed_at: (pval && pval.observed_at) || null,
            };
        }

        if (panels.status && panels.status.data) {
            const st = panels.status.data;
            STATE.armed = Boolean(st.armed);
            const prog = st.targets && st.targets.program && st.targets.program.observed_state;
            STATE.tv2SourceId = (prog && typeof prog === 'object') ? (prog.source_id || null) : null;
        }
        if (panels.sources && Array.isArray(panels.sources.data)) {
            STATE.sources = panels.sources.data;
        }
        if (panels.status) hotkeys?.status(panels.status.stale ? null : panels.status.data);
        if (panels.layout && panels.layout.data) {
            const l = panels.layout.data;
            STATE.activeLayout = l.active || null;
            STATE.layoutRevision = l.revision || 0;
            STATE.activeLayoutSourceIds = new Set(((l.active && l.active.regions) || []).map(r => r.source_id));
            if (!STATE.draftLayout && l.draft) {
                STATE.draftLayout = JSON.parse(JSON.stringify(l.draft));
            }
        }
        if (panels.presentation && panels.presentation.data) {
            STATE.presentation = panels.presentation.data;
        }
        if (panels.physical && Array.isArray(panels.physical.data)) {
            STATE.physical = panels.physical.data;
        }
        if (panels.bindings && panels.bindings.data) {
            STATE.bindings = Array.isArray(panels.bindings.data)
                ? panels.bindings.data
                : (panels.bindings.data.bindings || []);
        }
        if (panels.output_status && panels.output_status.data) {
            STATE.outputStatus = panels.output_status.data;
        }
        if (panels.credentials && panels.credentials.data) {
            STATE.credentials = panels.credentials.data;
        }
        if (panels.overlays && panels.overlays.data && typeof panels.overlays.data === 'object') {
            STATE.overlayRevision = panels.overlays.data.revision || 0;
            STATE.overlays = panels.overlays.data.overlays || {};
        }
        if (panels.cast && panels.cast.data && typeof panels.cast.data === 'object') {
            STATE.cast = panels.cast.data;
        }
        if (panels.tv3_windows && panels.tv3_windows.data) {
            STATE.tv3Windows = panels.tv3_windows.data.windows || [];
            STATE.tv3Placed = panels.tv3_windows.data.placed || null;
            STATE.tv3RestoreCount = panels.tv3_windows.data.restore_count || 0;
        }

        STATE.directorReachable = !Object.values(panels).every(p => p && p.error && p.data === null);

        renderUnlockBanner();
        renderCommandBar();
        renderTv2Switcher();
        renderTv1LayoutEditor();
        renderTv3Controls();
        renderSourcesPage();
        renderCastPanel();
        renderCredentialsSection();
        renderPhysicalOutputs();
        renderTv3WindowsPicker();
        syncSpeakerSourcePicker();
        renderGuideReadiness();
    }

    function renderAllStudioViews() {
        renderUnlockBanner();
        renderCommandBar();
        renderTv2Switcher();
        renderTv1LayoutEditor();
        renderTv3Controls();
        renderSourcesPage();
        renderCastPanel();
        renderCredentialsSection();
        renderPhysicalOutputs();
        renderTv3WindowsPicker();
        syncSpeakerSourcePicker();
        renderGuideReadiness();
    }

    function markPanelsStale(panelNames, message) {
        if (panelNames.includes('status')) hotkeys?.status(null);
        for (const name of panelNames) {
            const prev = STATE.panelMeta[name] || {};
            STATE.panelMeta[name] = {
                stale: true,
                error: { code: 'network_error', message: message || '暂时无法联系后台服务，数据可能已过期' },
                observed_at: prev.observed_at || null,
            };
        }
        STATE.directorReachable = false;
        renderAllStudioViews();
    }

    async function refreshLivePanels() {
        if (STATE.livePollBusy || !isDirectorPollable()) return;
        STATE.livePollBusy = true;
        const requested = ['status', 'sources', 'cast', 'layout', 'presentation'];
        try {
            const res = await studioFetch('/api/director/overview?panels=' + requested.join(','));
            try {
                const speakers = await studioFetch('/api/speaker_video/bindings');
                STATE.speakerBindings = Array.isArray(speakers.bindings) ? speakers.bindings : [];
            } catch { /* Keep the last confirmed binding snapshot. */ }
            applyOverviewPanels(res);
        } catch (err) {
            if (err.payload && err.payload.panels) {
                applyOverviewPanels(err.payload);
            } else {
                markPanelsStale(requested, err.message);
            }
        } finally {
            STATE.livePollBusy = false;
        }
    }

    async function refreshHeavyPanels() {
        if (STATE.heavyPollBusy || !isDirectorPollable()) return;
        STATE.heavyPollBusy = true;
        const requested = ['status', 'sources', 'overlays', 'cast', 'layout', 'physical', 'bindings', 'output_status', 'credentials', 'tv3_windows', 'presentation'];
        try {
            const res = await studioFetch('/api/director/overview?panels=' + requested.join(','));
            applyOverviewPanels(res);
        } catch (err) {
            if (err.payload && err.payload.panels) {
                applyOverviewPanels(err.payload);
            } else {
                markPanelsStale(requested, err.message);
            }
            feedback(err.message || '刷新导播设备信息失败', 'err');
        } finally {
            STATE.heavyPollBusy = false;
        }
    }

    async function loadCapabilitiesAndBoot() {
        try {
            const cap = await studioFetch('/api/director/capabilities');
            STATE.mode = cap.mode || 'standalone';
            STATE.directorConfigured = Boolean(cap.director_configured);
            STATE.directorReachable = Boolean(cap.director_reachable);
            STATE.operatorState = cap.operator_state || 'locked';
        } catch (_) {
            STATE.mode = 'standalone';
            STATE.directorConfigured = false;
            STATE.operatorState = 'locked';
        }
        renderUnlockBanner();
        renderCommandBar();
        renderGuideReadiness();
        if (isDirectorPollable()) {
            await refreshHeavyPanels();
            if (STATE.operatorState === 'unlocked') {
                fetchPreview('tv1');
                fetchPreview('tv2');
            }
        }
    }

    async function runDirectorWrite(path, method, body, successText) {
        try {
            const res = await studioFetch(path, { method, body: body !== undefined ? body : undefined });
            if (res && res.result_kind === 'action' && res.receipt) {
                const st = res.receipt.status || 'unknown';
                const [label, tone] = RECEIPT_TEXT[st] || ['已返回状态', 'warn'];
                const detail = res.receipt.reason && ERROR_CODE_CN[res.receipt.reason]
                    ? `（${ERROR_CODE_CN[res.receipt.reason]}）` : '';
                feedback(`${successText}：${label}${detail}`, tone);
            } else {
                feedback(successText || '操作已完成', 'ok');
            }
            if (path.includes('/outputs/') || path.includes('/sources') || path.includes('/credentials') || path.includes('/tv3/window')) {
                await refreshHeavyPanels();
            } else {
                await refreshLivePanels();
            }
            if (STATE.currentTab === 'main') {
                fetchPreview('tv1');
                fetchPreview('tv2');
            }
            return res;
        } catch (err) {
            feedback(err.message || '操作未完成', 'err');
            return null;
        }
    }

    async function selectTv2Program(sourceId, alias) {
        return runDirectorWrite('/api/director/program/select', 'POST', {
            source_id: sourceId,
            request_id: makeUuid(),
        }, `切换 TV2 至「${alias || sourceId}」`);
    }

    async function applyTv1LayoutNow() {
        if (!STATE.draftLayout) return;
        const saved = await runDirectorWrite('/api/director/layout/draft', 'PUT', STATE.draftLayout, '已保存布局草稿');
        if (!saved) return;
        const applied = await runDirectorWrite('/api/director/layout/apply', 'POST', {}, '已应用新布局到 TV1');
        if (applied && applied.data && applied.data.draft) {
            STATE.draftLayout = JSON.parse(JSON.stringify(applied.data.draft));
        }
        renderTv1LayoutEditor();
    }

    async function discardTv1Draft() {
        const res = await runDirectorWrite('/api/director/layout/discard', 'POST', {}, '已还原当前 TV1 布局');
        if (res && res.data && res.data.draft) {
            STATE.draftLayout = JSON.parse(JSON.stringify(res.data.draft));
        } else if (STATE.activeLayout) {
            STATE.draftLayout = JSON.parse(JSON.stringify(STATE.activeLayout));
        }
        renderTv1LayoutEditor();
    }

    async function unlockDirector(evt) {
        if (evt) evt.preventDefault();
        const input = $('director-unlock-token');
        if (!input) return;
        let raw = (input.value || '').trim();
        input.value = '';
        if (!raw) {
            feedback('请输入导播口令', 'warn');
            return;
        }
        // 支持直接粘贴启动整行，仅提取 operator_token
        if (raw.includes('{')) {
            try {
                const parsed = JSON.parse(raw.slice(raw.indexOf('{')));
                if (parsed && typeof parsed.operator_token === 'string') {
                    raw = parsed.operator_token.trim();
                }
            } catch (_) {}
        }
        try {
            const res = await studioFetch('/api/director/unlock', {
                method: 'POST',
                body: { operator_token: raw },
                stayOn401: true,
            });
            raw = '';
            STATE.operatorState = (res && res.operator_state) || 'unlocked';
            STATE.directorReachable = true;
            feedback('导播引擎已连接，画面与电视控制已就绪', 'ok');
            renderUnlockBanner();
            await refreshHeavyPanels();
            fetchPreview('tv1');
            fetchPreview('tv2');
        } catch (err) {
            raw = '';
            feedback(err.message || '导播口令校验未通过', 'err');
        }
    }

    async function lockDirectorSession() {
        try {
            await studioFetch('/api/director/lock', { method: 'POST', body: {} });
            STATE.operatorState = 'locked';
            closeCastPassphraseDrawer();
            clearPreviews();
            renderUnlockBanner();
            renderCommandBar();
            renderTv2Switcher();
            renderGuideReadiness();
            feedback('已锁定本页导播控制权限（现场自动联动状态不受影响）', 'warn');
        } catch (err) {
            feedback(err.message || '锁定失败', 'err');
        }
    }

    async function logoutStudioSession() {
        if (!confirm('退出登录后本页将返回登录界面（不会停止后台已在运行的现场服务）。确定退出？')) return;
        try {
            await fetch('/auth/logout', { method: 'POST', credentials: 'same-origin', cache: 'no-store' });
        } catch (_) {}
        closeCastPassphraseDrawer();
        clearPreviews();
        window.location.assign('/auth');
    }

    let editingSourceId = null;
    function openSourceEditor(source) {
        editingSourceId = source?.source_id || null;
        const endpoint = source?.endpoint || {};
        $('src-dialog-title').textContent = source ? `编辑电脑画面 — ${source.alias}` : '添加电脑画面';
        $('src-save').textContent = source ? '保存修改' : '保存并添加';
        $('src-save-reconnect').hidden = !source;
        for (const [id, value] of Object.entries({ 'src-alias': source?.alias || '', 'src-id': editingSourceId || '', 'src-host': endpoint.host || '', 'src-port': endpoint.port || 21128, 'src-remote-display': endpoint.remote_display ?? 0, 'src-cred-ref': endpoint.credential_ref || '' })) {
            const node = $(id);
            if (id === 'src-cred-ref' && value && !Array.from(node.options).some(o => o.value === value)) {
                const option = el('option', value); option.value = value; node.append(option);
            }
            node.value = value;
        }
        $('src-id').disabled = !!source;
        $('add-source-drawer').hidden = false;
        $('src-alias').focus();
    }
    async function submitAddSource(evt, reconnect = false) {
        if (evt) evt.preventDefault();
        const alias = ($('src-alias')?.value || '').trim();
        const editId = editingSourceId;
        let sourceId = editId || ($('src-id')?.value || '').trim();
        const host = ($('src-host')?.value || '').trim();
        const port = parseInt($('src-port')?.value || '21128', 10);
        const remoteDisplay = parseInt($('src-remote-display')?.value || '0', 10);
        const credRef = ($('src-cred-ref')?.value || '').trim();
        if (!alias || !host) {
            feedback('请填写电脑名称和局域网地址', 'warn');
            return;
        }
        if (!sourceId) {
            sourceId = 'src_' + (STATE.sources.length + 1) + '_' + Math.random().toString(36).slice(2, 5);
        }
        const endpoint = { host, port, remote_display: remoteDisplay, credential_ref: credRef || null };
        if (credRef) endpoint.credential_ref = credRef;
        const ok = await runDirectorWrite(editId ? `/api/director/sources/${encodeURIComponent(editId)}` : '/api/director/sources', editId ? 'PUT' : 'POST', {
            source_id: sourceId, alias, endpoint,
        }, editId ? `已修改电脑画面「${alias}」` : `已添加电脑画面「${alias}」`);
        if (ok) {
            if (editId && reconnect) await runDirectorWrite(`/api/director/sources/${encodeURIComponent(editId)}/connect`, 'POST', {}, `已重连「${alias}」`);
            editingSourceId = null;
            if ($('src-alias')) $('src-alias').value = '';
            if ($('src-id')) $('src-id').value = '';
            if ($('src-host')) $('src-host').value = '';
            const drawer = $('add-source-drawer');
            if (drawer) drawer.hidden = true;
        }
    }

    async function submitStoreCredential(evt) {
        if (evt) evt.preventDefault();
        const refInput = $('cred-ref-input');
        const secretInput = $('cred-secret-input');
        const ref = (refInput?.value || '').trim();
        const secret = secretInput?.value || '';
        if (secretInput) secretInput.value = '';
        if (!ref || !secret) {
            feedback('请填写密码组名称和连接密码', 'warn');
            return;
        }
        const ok = await runDirectorWrite('/api/director/credentials', 'POST', {
            credential_ref: ref, secret,
        }, `连接密码组「${ref}」已安全保存`);
        if (ok && refInput) refInput.value = '';
    }

    async function placeSelectedWindowToTv3(selectId, modeId) {
        const sel = $(selectId);
        const mode = ($(modeId)?.value) || 'maximize';
        if (!sel || !sel.value) {
            feedback('请先选择一个本机窗口', 'warn');
            return;
        }
        const keyOf = w => JSON.stringify([w.hwnd, w.pid, w.thread_id, w.class_name]);
        const win = STATE.tv3Windows.find(w => keyOf(w) === sel.value);
        if (!win) {
            feedback('所选窗口列表已变化，请先刷新窗口列表', 'warn');
            return;
        }
        return runDirectorWrite('/api/director/tv3/window/place', 'POST', {
            hwnd: win.hwnd,
            pid: win.pid,
            thread_id: win.thread_id,
            class_name: win.class_name,
            mode,
        }, `已将「${win.title}」定位到 TV3`);
    }

    function initManualChecklist() {
        const boxes = document.querySelectorAll('.manual-check-input');
        let saved = {};
        try {
            saved = JSON.parse(localStorage.getItem('studio_manual_checks') || '{}');
        } catch (_) {}
        boxes.forEach(cb => {
            cb.checked = Boolean(saved[cb.dataset.checkKey]);
            cb.addEventListener('change', () => {
                saved[cb.dataset.checkKey] = cb.checked;
                try { localStorage.setItem('studio_manual_checks', JSON.stringify(saved)); } catch (_) {}
            });
        });
    }

    // 统一路由切换（兼容旧 showPage 名称：voiceprint / usermanage -> audio）
    window.studioSwitchTab = function (tabId) {
        const mapped = (tabId === 'voiceprint' || tabId === 'usermanage') ? 'audio' : tabId;
        STATE.currentTab = mapped;
        hotkeys?.sync();
        const pages = ['guide', 'main', 'video', 'audio', 'ppt', 'htmlctrl'];
        if (pages.includes(mapped)) {
            try { sessionStorage.setItem('studio_active_tab', mapped); } catch (_) {}
            try {
                if (window.location.hash !== '#' + mapped) {
                    history.replaceState(null, '', '#' + mapped);
                }
            } catch (_) {}
        }
        for (const p of pages) {
            const node = $(`${p}-page`);
            if (node) node.style.display = (p === mapped) ? 'block' : 'none';
        }
        document.querySelectorAll('.studio-nav .nav-btn[data-tab]').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.tab === mapped);
        });

        if (mapped !== 'main') {
            clearPreviews();
        } else {
            try { localStorage.setItem('studio_guide_seen', '1'); } catch (_) {}
            if (STATE.operatorState === 'unlocked') {
                refreshLivePanels();
                fetchPreview('tv1');
                fetchPreview('tv2');
            }
        }
        if (mapped === 'video') {
            refreshHeavyPanels();
        }
        if (mapped === 'guide') {
            renderGuideReadiness();
        }
        if (mapped === 'audio') {
            if (typeof loadVoiceprintPage === 'function') loadVoiceprintPage();
            if (typeof loadAudioTracks === 'function') loadAudioTracks();
            if (typeof loadSpeakerVideoState === 'function') loadSpeakerVideoState();
            if (typeof loadPromptIrTable === 'function' && window.currentUser) loadPromptIrTable();
            syncSpeakerSourcePicker();
        }
        if (mapped === 'ppt') {
            if (typeof loadPPTUsers === 'function') loadPPTUsers();
            if (typeof refreshPPTStatus === 'function') refreshPPTStatus();
            if (typeof loadPresentationScript === 'function') loadPresentationScript();
            if (typeof refreshPresStatus === 'function') refreshPresStatus();
        }
        if (mapped === 'htmlctrl' && typeof refreshHtmlCtrl === 'function') {
            refreshHtmlCtrl();
        }
    };

    // 覆盖旧 showPage，让原有按钮（如声纹管理跳转）全部无感接入新 5 标签架构
    window.showPage = function (pageId) {
        window.studioSwitchTab(pageId);
    };

    // ================================================================
    // 画面角标（文字 / 图片标签）所见即所得编辑器
    // ================================================================
    const OV_MAX_W = 640;
    const OV_MAX_H = 640;
    const OV_MAX_PIXELS = 65536;
    const OV_PRESETS = {
        dark: { bg: 'rgba(15, 23, 42, 0.86)', border: 'rgba(255, 255, 255, 0.30)', fg: '#FFFFFF', shadow: 'rgba(0, 0, 0, 0.45)', transparent: false },
        blue: { bg: 'rgba(29, 78, 216, 0.92)', border: 'rgba(191, 219, 254, 0.55)', fg: '#FFFFFF', shadow: 'rgba(15, 23, 42, 0.45)', transparent: false },
        red: { bg: 'rgba(220, 38, 38, 0.92)', border: 'rgba(254, 202, 202, 0.55)', fg: '#FFFFFF', shadow: 'rgba(15, 23, 42, 0.45)', transparent: false },
        orange: { bg: 'rgba(234, 88, 12, 0.93)', border: 'rgba(254, 215, 170, 0.65)', fg: '#FFFFFF', shadow: 'rgba(15, 23, 42, 0.45)', transparent: false },
        green: { bg: 'rgba(22, 163, 74, 0.92)', border: 'rgba(187, 247, 208, 0.55)', fg: '#FFFFFF', shadow: 'rgba(15, 23, 42, 0.45)', transparent: false },
        light: { bg: 'rgba(248, 250, 252, 0.95)', border: 'rgba(15, 23, 42, 0.25)', fg: '#0F172A', shadow: 'rgba(255, 255, 255, 0.35)', transparent: false },
        transparent: { bg: null, border: null, fg: '#FFFFFF', shadow: 'rgba(0, 0, 0, 0.75)', transparent: true },
    };
    const OV_TEXT_COLORS = {
        auto: null,
        white: '#FFFFFF',
        black: '#0F172A',
        yellow: '#FDE047',
        orange: '#FB923C',
        blue: '#38BDF8',
        red: '#F87171',
        green: '#4ADE80',
    };
    const OV_FONT_FAMILIES = {
        yahei: '"Microsoft YaHei", "HarmonyOS Sans SC", "PingFang SC", sans-serif',
        heiti: '"SimHei", "Heiti SC", "Microsoft YaHei", sans-serif',
        songti: '"SimSun", "Songti SC", serif',
        kaiti: '"KaiTi", "Kaiti SC", serif',
        fangsong: '"FangSong", "STFangsong", serif',
    };
    const OV_FONT_PX = { xs: 26, sm: 34, md: 44, lg: 56, xl: 68 };

    const OV = {
        open: false,
        sourceId: null,
        sourceAlias: '',
        uiMode: 'text',        // 'off' | 'text' | 'image'
        lastActiveMode: 'text', // 'text' | 'image'
        text: '',
        preset: 'dark',
        fontSize: 'md',
        fontFamily: 'yahei',
        textColor: 'auto',
        orientation: 'horizontal',
        xPermille: 20,
        yPermille: 20,
        widthPermille: 180,
        opacity: 230,
        showTv1: true,
        showTv2: true,
        trimAlpha: false,
        existingHasBitmap: false,
        existingMode: null,
        existingText: '',
        existingWidth: 320,
        existingHeight: 84,
        savedImageCanvas: null,
        savedImageLoading: false,
        rawImage: null,        // HTMLImageElement from current session upload
        uploadedImage: null,   // { width, height, canvas, bgraB64 }
        pendingWrites: new Set(),
        sessionSeq: 0,
        imageLoadSeq: 0,
        bmpWidth: 320,
        bmpHeight: 84,
        drag: null,
    };

    function fitOverlayDims(rawW, rawH) {
        let w = Math.max(1, Math.round(rawW || 1));
        let h = Math.max(1, Math.round(rawH || 1));
        let scale = 1;
        if (w > OV_MAX_W) scale = Math.min(scale, OV_MAX_W / w);
        if (h > OV_MAX_H) scale = Math.min(scale, OV_MAX_H / h);
        if (w * h * scale * scale > OV_MAX_PIXELS) {
            scale = Math.min(scale, Math.sqrt(OV_MAX_PIXELS / (w * h)));
        }
        w = Math.max(1, Math.min(OV_MAX_W, Math.floor(w * scale)));
        h = Math.max(1, Math.min(OV_MAX_H, Math.floor(h * scale)));
        while (w * h > OV_MAX_PIXELS) {
            if (w >= h && w > 1) w -= 1;
            else if (h > 1) h -= 1;
            else break;
        }
        return { width: w, height: h };
    }

    function drawRoundedRectPath(ctx, x, y, w, h, r) {
        const radius = Math.max(0, Math.min(r, w / 2, h / 2));
        ctx.beginPath();
        ctx.moveTo(x + radius, y);
        ctx.lineTo(x + w - radius, y);
        ctx.quadraticCurveTo(x + w, y, x + w, y + radius);
        ctx.lineTo(x + w, y + h - radius);
        ctx.quadraticCurveTo(x + w, y + h, x + w - radius, y + h);
        ctx.lineTo(x + radius, y + h);
        ctx.quadraticCurveTo(x, y + h, x, y + h - radius);
        ctx.lineTo(x, y + radius);
        ctx.quadraticCurveTo(x, y, x + radius, y);
        ctx.closePath();
    }

    function canvasToBgraBase64(canvas) {
        const w = canvas.width;
        const h = canvas.height;
        const ctx = canvas.getContext('2d');
        const rgba = ctx.getImageData(0, 0, w, h).data;
        const bgra = new Uint8Array(w * h * 4);
        for (let i = 0; i < rgba.length; i += 4) {
            bgra[i] = rgba[i + 2];
            bgra[i + 1] = rgba[i + 1];
            bgra[i + 2] = rgba[i];
            bgra[i + 3] = rgba[i + 3];
        }
        const chunks = [];
        const step = 0x8000;
        for (let i = 0; i < bgra.length; i += step) {
            chunks.push(String.fromCharCode.apply(null, bgra.subarray(i, Math.min(i + step, bgra.length))));
        }
        return btoa(chunks.join(''));
    }

    function bgraBase64ToCanvas(width, height, bgraB64) {
        if (!Number.isInteger(width) || !Number.isInteger(height) || width < 1 || height < 1 || width > OV_MAX_W || height > OV_MAX_H || width * height > OV_MAX_PIXELS) {
            return null;
        }
        const bin = atob(bgraB64);
        const expected = width * height * 4;
        if (bin.length !== expected) return null;
        const c = document.createElement('canvas');
        c.width = width;
        c.height = height;
        const ctx = c.getContext('2d');
        const imgData = ctx.createImageData(width, height);
        const dst = imgData.data;
        for (let i = 0; i < expected; i += 4) {
            dst[i] = bin.charCodeAt(i + 2);
            dst[i + 1] = bin.charCodeAt(i + 1);
            dst[i + 2] = bin.charCodeAt(i);
            dst[i + 3] = bin.charCodeAt(i + 3);
        }
        ctx.putImageData(imgData, 0, 0);
        return c;
    }

    function renderTextPillCanvas(text, presetKey, fontKey, fontFamilyKey, textColorKey, orientation) {
        const theme = OV_PRESETS[presetKey] || OV_PRESETS.dark;
        const px = OV_FONT_PX[fontKey] || OV_FONT_PX.md;
        const family = OV_FONT_FAMILIES[fontFamilyKey] || OV_FONT_FAMILIES.yahei;
        const fgColor = OV_TEXT_COLORS[textColorKey] || theme.fg;
        const isVertical = orientation === 'vertical';
        const label = (text || '').trim() || '画面标签';
        const fontSpec = `700 ${px}px ${family}`;

        const scratch = document.createElement('canvas');
        scratch.width = 1;
        scratch.height = 1;
        const measure = scratch.getContext('2d');
        measure.font = fontSpec;

        const chars = isVertical ? Array.from(label) : null;
        let rawW;
        let rawH;
        const lineStep = Math.round(px * 1.16);
        if (isVertical) {
            let maxCharW = px;
            for (const ch of chars) {
                maxCharW = Math.max(maxCharW, Math.ceil(measure.measureText(ch).width));
            }
            const padX = Math.round(px * 0.42);
            const padY = Math.round(px * 0.50);
            rawW = Math.max(44, maxCharW + padX * 2);
            rawH = Math.max(80, chars.length * lineStep + padY * 2);
        } else {
            const metrics = measure.measureText(label);
            const padX = Math.round(px * 0.72);
            const padY = Math.round(px * 0.38);
            rawW = Math.max(80, Math.ceil(metrics.width) + padX * 2);
            rawH = Math.max(44, Math.ceil(px * 1.25) + padY * 2);
        }

        // 先按硬上限计算受限画布尺寸，绝不创建超限中间 canvas
        const fitted = fitOverlayDims(rawW, rawH);
        const out = document.createElement('canvas');
        out.width = fitted.width;
        out.height = fitted.height;
        const ctx = out.getContext('2d');
        ctx.clearRect(0, 0, fitted.width, fitted.height);
        ctx.save();
        ctx.scale(fitted.width / rawW, fitted.height / rawH);

        if (!theme.transparent && theme.bg) {
            const inset = 2;
            const radius = Math.min(Math.round(Math.min(rawW, rawH) * 0.32), 34);
            drawRoundedRectPath(ctx, inset, inset, rawW - inset * 2, rawH - inset * 2, radius);
            ctx.fillStyle = theme.bg;
            ctx.fill();
            ctx.lineWidth = 2.5;
            ctx.strokeStyle = theme.border;
            ctx.stroke();
        }

        ctx.font = fontSpec;
        ctx.fillStyle = fgColor;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.shadowColor = theme.shadow;
        ctx.shadowBlur = theme.transparent ? 6 : 4;
        ctx.shadowOffsetY = 1;

        const strokeOutline = theme.transparent;
        if (strokeOutline) {
            ctx.lineWidth = Math.max(3, Math.round(px * 0.11));
            ctx.lineJoin = 'round';
            ctx.strokeStyle = fgColor === '#0F172A' ? 'rgba(255, 255, 255, 0.85)' : 'rgba(15, 23, 42, 0.85)';
        }

        if (isVertical) {
            const startY = (rawH - chars.length * lineStep) / 2 + lineStep / 2;
            for (let i = 0; i < chars.length; i++) {
                const y = startY + i * lineStep;
                if (strokeOutline) ctx.strokeText(chars[i], rawW / 2, y);
                ctx.fillText(chars[i], rawW / 2, y);
            }
        } else {
            if (strokeOutline) ctx.strokeText(label, rawW / 2, rawH / 2 + 1);
            ctx.fillText(label, rawW / 2, rawH / 2 + 1);
        }
        ctx.restore();
        return out;
    }

    function buildImageOverlayResult(source, srcW, srcH, trimTransparent) {
        let sx = 0, sy = 0, sw = srcW, sh = srcH;
        let trimmed = false;
        if (trimTransparent && srcW > 0 && srcH > 0) {
            // 在有界分析画布上寻找非透明像素的最小外接矩形（绝不分配超大临时画布）
            const probeScale = Math.min(1, 640 / Math.max(srcW, srcH));
            const pw = Math.max(1, Math.round(srcW * probeScale));
            const ph = Math.max(1, Math.round(srcH * probeScale));
            const probe = document.createElement('canvas');
            probe.width = pw;
            probe.height = ph;
            const pctx = probe.getContext('2d');
            pctx.drawImage(source, 0, 0, pw, ph);
            const data = pctx.getImageData(0, 0, pw, ph).data;
            let minX = pw, minY = ph, maxX = -1, maxY = -1;
            for (let y = 0; y < ph; y++) {
                const row = y * pw * 4;
                for (let x = 0; x < pw; x++) {
                    if (data[row + x * 4 + 3] > 8) {
                        if (x < minX) minX = x;
                        if (x > maxX) maxX = x;
                        if (y < minY) minY = y;
                        if (y > maxY) maxY = y;
                    }
                }
            }
            if (maxX >= minX && maxY >= minY) {
                const pad = 2;
                const pMinX = Math.max(0, minX - pad);
                const pMinY = Math.max(0, minY - pad);
                const pMaxX = Math.min(pw - 1, maxX + pad);
                const pMaxY = Math.min(ph - 1, maxY + pad);
                sx = Math.floor(pMinX / probeScale);
                sy = Math.floor(pMinY / probeScale);
                const ex = Math.min(srcW, Math.ceil((pMaxX + 1) / probeScale));
                const ey = Math.min(srcH, Math.ceil((pMaxY + 1) / probeScale));
                if (ex > sx && ey > sy && (ex - sx < srcW || ey - sy < srcH)) {
                    sw = ex - sx;
                    sh = ey - sy;
                    trimmed = true;
                }
            }
        }
        const fitted = fitOverlayDims(sw, sh);
        const c = document.createElement('canvas');
        c.width = fitted.width;
        c.height = fitted.height;
        const ctx = c.getContext('2d');
        ctx.clearRect(0, 0, fitted.width, fitted.height);
        ctx.imageSmoothingEnabled = true;
        ctx.imageSmoothingQuality = 'high';
        ctx.drawImage(source, sx, sy, sw, sh, 0, 0, fitted.width, fitted.height);
        return {
            width: fitted.width,
            height: fitted.height,
            canvas: c,
            bgraB64: canvasToBgraBase64(c),
            trimmed,
        };
    }

    async function loadSavedOverlayBitmap(sourceId, mySession) {
        OV.savedImageLoading = true;
        refreshOverlayCanvasAndStage();
        try {
            const data = await studioFetch(`/api/director/sources/${encodeURIComponent(sourceId)}/overlay/bitmap`);
            if (!OV.open || OV.sessionSeq !== mySession || OV.sourceId !== sourceId) return;
            if (data && typeof data.bgra_b64 === 'string') {
                const decoded = bgraBase64ToCanvas(data.width, data.height, data.bgra_b64);
                if (decoded) {
                    OV.savedImageCanvas = decoded;
                    OV.existingWidth = decoded.width;
                    OV.existingHeight = decoded.height;
                }
            }
        } catch (_) {
            // 读取失败时不阻塞操作，提示用户可重新选图
        } finally {
            if (OV.open && OV.sessionSeq === mySession && OV.sourceId === sourceId) {
                OV.savedImageLoading = false;
                syncOverlayEditorControls();
            }
        }
    }

    function computeStageBadgeBox(stageW, stageH) {
        const bw = Math.max(1, OV.bmpWidth || 1);
        const bh = Math.max(1, OV.bmpHeight || 1);
        let targetW = Math.max(1, Math.min(stageW, Math.round(stageW * OV.widthPermille / 1000)));
        let targetH = Math.max(1, Math.round(targetW * bh / bw));
        const maxH = Math.max(1, Math.floor(stageH));
        if (targetH > maxH) {
            targetH = maxH;
            targetW = Math.max(1, Math.min(stageW, Math.round(targetH * bw / bh)));
        }
        const left = Math.round((stageW - targetW) * OV.xPermille / 1000);
        const top = Math.round((stageH - targetH) * OV.yPermille / 1000);
        return { left, top, width: targetW, height: targetH };
    }

    function refreshOverlayCanvasAndStage() {
        const badge = $('ov-stage-badge');
        const canvas = $('ov-preview-canvas');
        const stage = $('ov-stage');
        const hint = $('ov-stage-hint');
        if (!badge || !canvas || !stage) return;

        if (OV.uiMode === 'off') {
            badge.hidden = true;
            if (hint) hint.textContent = '已选择「不显示」，电视与预览画面上将隐藏此电脑的标签';
            return;
        }

        let srcCanvas = null;
        if (OV.uiMode === 'text') {
            srcCanvas = renderTextPillCanvas(OV.text, OV.preset, OV.fontSize, OV.fontFamily, OV.textColor, OV.orientation);
        } else if (OV.uploadedImage && OV.uploadedImage.canvas) {
            srcCanvas = OV.uploadedImage.canvas;
        } else if (OV.savedImageCanvas && OV.existingMode === 'image') {
            srcCanvas = OV.savedImageCanvas;
        }

        if (!srcCanvas) {
            badge.hidden = true;
            if (hint) {
                hint.textContent = (OV.uiMode === 'image' && OV.savedImageLoading)
                    ? '正在加载已保存的真实图片标签…'
                    : '请在右侧选择一张图片，选好后即可在此画布上自由拖动位置与缩放';
            }
            return;
        }

        OV.bmpWidth = srcCanvas.width;
        OV.bmpHeight = srcCanvas.height;
        canvas.width = srcCanvas.width;
        canvas.height = srcCanvas.height;
        const ctx = canvas.getContext('2d');
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        ctx.drawImage(srcCanvas, 0, 0);

        const rect = stage.getBoundingClientRect();
        const stageW = rect.width || 512;
        const stageH = rect.height || 288;
        const box = computeStageBadgeBox(stageW, stageH);

        badge.hidden = false;
        badge.style.left = `${box.left}px`;
        badge.style.top = `${box.top}px`;
        badge.style.width = `${box.width}px`;
        badge.style.height = `${box.height}px`;
        canvas.style.opacity = String((OV.opacity / 255).toFixed(3));
        if (hint) hint.textContent = '16:9 电视画面示意 · 按住标签自由拖动，拖右下角圆点缩放';
    }

    function syncOverlayEditorControls() {
        document.querySelectorAll('.ov-mode-btn').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.ovMode === OV.uiMode);
        });
        document.querySelectorAll('.ov-swatch-btn[data-ov-preset]').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.ovPreset === OV.preset);
        });
        document.querySelectorAll('.ov-color-btn[data-ov-color]').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.ovColor === OV.textColor);
        });
        document.querySelectorAll('.ov-font-btn').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.ovFont === OV.fontSize);
        });
        document.querySelectorAll('.ov-orient-btn').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.ovOrient === OV.orientation);
        });
        const ffSel = $('ov-font-family');
        if (ffSel && ffSel.value !== OV.fontFamily) ffSel.value = OV.fontFamily;
        const trimCb = $('ov-trim-alpha-cb');
        if (trimCb) trimCb.checked = OV.trimAlpha;
        const trimBtn = $('ov-trim-now-btn');
        if (trimBtn) trimBtn.disabled = !(OV.rawImage || OV.uploadedImage || OV.savedImageCanvas);
        const textPanel = $('ov-text-panel');
        const imgPanel = $('ov-image-panel');
        const geomPanel = $('ov-geom-panel');
        if (textPanel) textPanel.hidden = OV.uiMode !== 'text';
        if (imgPanel) imgPanel.hidden = OV.uiMode !== 'image';
        if (geomPanel) geomPanel.hidden = OV.uiMode === 'off';

        const txt = $('ov-text-input');
        if (txt && txt.value !== OV.text) txt.value = OV.text;
        const sizeRange = $('ov-size-range');
        if (sizeRange) sizeRange.value = String(OV.widthPermille);
        const sizeVal = $('ov-size-val');
        if (sizeVal) sizeVal.textContent = `${Math.round(OV.widthPermille / 10)}%`;
        const opRange = $('ov-opacity-range');
        if (opRange) opRange.value = String(OV.opacity);
        const opVal = $('ov-opacity-val');
        if (opVal) opVal.textContent = `${Math.round(OV.opacity * 100 / 255)}%`;
        const tv1Cb = $('ov-show-tv1');
        if (tv1Cb) tv1Cb.checked = OV.showTv1;
        const tv2Cb = $('ov-show-tv2');
        if (tv2Cb) tv2Cb.checked = OV.showTv2;

        const imgStatus = $('ov-image-status');
        if (imgStatus) {
            if (OV.uploadedImage) {
                imgStatus.textContent = `已载入新图片（${OV.uploadedImage.width} × ${OV.uploadedImage.height}），点击「应用到电视」生效`;
            } else if (OV.existingHasBitmap && OV.existingMode === 'image') {
                imgStatus.textContent = OV.savedImageLoading
                    ? '正在载入已保存的真实图片…'
                    : (OV.savedImageCanvas
                        ? `已载入当前图片（${OV.savedImageCanvas.width} × ${OV.savedImageCanvas.height}），可直接拖动调整或重新选图`
                        : '已保留当前已保存的图片标签，可直接拖动位置或重新选图');
            } else {
                imgStatus.textContent = '支持透明底图片，自动缩放不拉伸';
            }
        }
        const delBtn = $('ov-delete-btn');
        if (delBtn) delBtn.hidden = !(STATE.overlays && STATE.overlays[OV.sourceId]);
        syncOverlayActionButtons();

        refreshOverlayCanvasAndStage();
    }

    function syncOverlayActionButtons() {
        const busy = Boolean(OV.sourceId && OV.pendingWrites.has(OV.sourceId));
        const saveBtn = $('ov-save-btn');
        const delBtn = $('ov-delete-btn');
        if (saveBtn) saveBtn.disabled = busy;
        if (delBtn) delBtn.disabled = busy;
    }

    function openOverlayEditor(sourceId, alias) {
        const existing = (STATE.overlays && STATE.overlays[sourceId]) || null;
        const mySession = ++OV.sessionSeq;
        OV.imageLoadSeq += 1;
        OV.open = true;
        OV.sourceId = sourceId;
        OV.sourceAlias = alias || sourceId;
        OV.rawImage = null;
        OV.uploadedImage = null;
        OV.savedImageCanvas = null;
        OV.savedImageLoading = false;

        if (existing) {
            OV.lastActiveMode = existing.mode === 'image' ? 'image' : 'text';
            OV.uiMode = existing.enabled ? OV.lastActiveMode : 'off';
            OV.text = typeof existing.text === 'string' ? existing.text : (alias || '');
            const st = existing.style || {};
            OV.preset = OV_PRESETS[st.preset] ? st.preset : 'dark';
            OV.fontSize = OV_FONT_PX[st.font_size] ? st.font_size : 'md';
            OV.fontFamily = OV_FONT_FAMILIES[st.font_family] ? st.font_family : 'yahei';
            OV.textColor = (st.text_color && Object.prototype.hasOwnProperty.call(OV_TEXT_COLORS, st.text_color)) ? st.text_color : 'auto';
            OV.orientation = st.orientation === 'vertical' ? 'vertical' : 'horizontal';
            OV.xPermille = Number.isInteger(existing.x_permille) ? Math.max(0, Math.min(1000, existing.x_permille)) : 20;
            OV.yPermille = Number.isInteger(existing.y_permille) ? Math.max(0, Math.min(1000, existing.y_permille)) : 20;
            OV.widthPermille = Number.isInteger(existing.width_permille) ? Math.max(50, Math.min(1000, existing.width_permille)) : 180;
            OV.opacity = Number.isInteger(existing.opacity) ? Math.max(51, Math.min(255, existing.opacity)) : 230;
            OV.showTv1 = existing.show_on_tv1 !== false;
            OV.showTv2 = existing.show_on_tv2 !== false;
            OV.existingHasBitmap = Boolean(existing.has_bitmap);
            OV.existingMode = existing.mode === 'image' ? 'image' : 'text';
            OV.existingText = typeof existing.text === 'string' ? existing.text : '';
            OV.existingWidth = existing.width || 320;
            OV.existingHeight = existing.height || 84;
        } else {
            OV.lastActiveMode = 'text';
            OV.uiMode = 'text';
            OV.text = (alias || '').slice(0, 40);
            OV.preset = 'dark';
            OV.fontSize = 'md';
            OV.fontFamily = 'yahei';
            OV.textColor = 'auto';
            OV.orientation = 'horizontal';
            OV.xPermille = 20;
            OV.yPermille = 20;
            OV.widthPermille = 180;
            OV.opacity = 230;
            OV.showTv1 = true;
            OV.showTv2 = true;
            OV.existingHasBitmap = false;
            OV.existingMode = null;
            OV.existingText = '';
            OV.existingWidth = 320;
            OV.existingHeight = 84;
        }

        const title = $('ov-modal-title');
        if (title) title.textContent = `🏷 设置画面标签 — ${OV.sourceAlias}`;
        const fileInput = $('ov-file-input');
        if (fileInput) fileInput.value = '';
        const modal = $('overlay-editor-modal');
        if (modal) modal.hidden = false;
        syncOverlayEditorControls();
        requestAnimationFrame(refreshOverlayCanvasAndStage);
        if (OV.existingHasBitmap && OV.existingMode === 'image') {
            loadSavedOverlayBitmap(sourceId, mySession);
        }
    }

    function closeOverlayEditor() {
        OV.sessionSeq += 1;
        OV.imageLoadSeq += 1;
        OV.open = false;
        OV.drag = null;
        OV.savedImageLoading = false;
        const modal = $('overlay-editor-modal');
        if (modal) modal.hidden = true;
    }

    async function handleOverlayImageFile(file) {
        if (!file || !OV.open || !OV.sourceId) return;
        if (!/^image\/(png|jpeg|webp)$/i.test(file.type || '')) {
            feedback('请选择 PNG、JPG 或 WebP 格式的图片', 'warn');
            return;
        }
        if (file.size > 10 * 1024 * 1024) {
            feedback('图片文件过大（请小于 10MB）', 'warn');
            return;
        }
        const mySession = OV.sessionSeq;
        const myLoad = ++OV.imageLoadSeq;
        const mySource = OV.sourceId;
        const url = URL.createObjectURL(file);
        try {
            const img = await new Promise((resolve, reject) => {
                const elImg = new Image();
                elImg.onload = () => resolve(elImg);
                elImg.onerror = () => reject(new Error('图片读取失败'));
                elImg.src = url;
            });
            if (!OV.open || OV.sessionSeq !== mySession || OV.imageLoadSeq !== myLoad || OV.sourceId !== mySource) {
                return;
            }
            OV.rawImage = img;
            const built = buildImageOverlayResult(img, img.naturalWidth, img.naturalHeight, OV.trimAlpha);
            OV.uploadedImage = built;
            OV.uiMode = 'image';
            OV.lastActiveMode = 'image';
            syncOverlayEditorControls();
        } catch (err) {
            if (OV.open && OV.sessionSeq === mySession && OV.imageLoadSeq === myLoad && OV.sourceId === mySource) {
                feedback(err.message || '图片解析失败，请更换图片重试', 'err');
            }
        } finally {
            URL.revokeObjectURL(url);
        }
    }

    async function saveOverlayNow() {
        if (!OV.sourceId || !OV.open) return;
        const mySession = OV.sessionSeq;
        const mySource = OV.sourceId;
        const myAlias = OV.sourceAlias;
        if (OV.pendingWrites.has(mySource)) {
            feedback('该画面的标签正在提交中，请稍候…', 'warn');
            return;
        }
        const enabled = OV.uiMode !== 'off';
        const cleanText = (OV.text || '').replace(/[\x00-\x1F]/g, '').trim().slice(0, 40);
        // 关闭标签时保持后端已有 mode，绝不提交与保留位图不匹配的 mode
        const mode = enabled
            ? OV.uiMode
            : (OV.existingMode || 'text');

        if (enabled && mode === 'text' && !cleanText) {
            feedback('请先输入标签文字', 'warn');
            return;
        }
        if (enabled && mode === 'image' && !OV.uploadedImage && !(OV.existingHasBitmap && OV.existingMode === 'image')) {
            feedback('请先选择一张图片后再应用', 'warn');
            return;
        }
        if (enabled && !OV.showTv1 && !OV.showTv2) {
            feedback('请至少勾选「TV1 多画面」或「TV2 主画面」其中一个位置', 'warn');
            return;
        }

        const payload = {
            enabled,
            mode,
            text: enabled ? (mode === 'text' ? cleanText : '') : (mode === 'text' ? (OV.existingText || cleanText) : ''),
            style: {
                preset: OV.preset,
                font_size: OV.fontSize,
                font_family: OV.fontFamily,
                text_color: OV.textColor,
                orientation: OV.orientation,
            },
            x_permille: Math.max(0, Math.min(1000, Math.round(OV.xPermille))),
            y_permille: Math.max(0, Math.min(1000, Math.round(OV.yPermille))),
            width_permille: Math.max(50, Math.min(1000, Math.round(OV.widthPermille))),
            opacity: Math.max(51, Math.min(255, Math.round(OV.opacity))),
            show_on_tv1: Boolean(OV.showTv1),
            show_on_tv2: Boolean(OV.showTv2),
        };

        if (enabled && mode === 'text') {
            const c = renderTextPillCanvas(cleanText, OV.preset, OV.fontSize, OV.fontFamily, OV.textColor, OV.orientation);
            payload.width = c.width;
            payload.height = c.height;
            payload.bgra_b64 = canvasToBgraBase64(c);
        } else if (enabled && mode === 'image' && OV.uploadedImage) {
            payload.width = OV.uploadedImage.width;
            payload.height = OV.uploadedImage.height;
            payload.bgra_b64 = OV.uploadedImage.bgraB64;
        }

        OV.pendingWrites.add(mySource);
        syncOverlayActionButtons();
        try {
            const res = await runDirectorWrite(
                `/api/director/sources/${encodeURIComponent(mySource)}/overlay`,
                'PUT',
                payload,
                enabled ? `已应用「${myAlias}」画面标签到电视` : `已关闭「${myAlias}」画面标签`
            );
            if (res && OV.open && OV.sessionSeq === mySession && OV.sourceId === mySource) {
                closeOverlayEditor();
            }
        } finally {
            OV.pendingWrites.delete(mySource);
            if (OV.open && OV.sourceId === mySource) {
                syncOverlayActionButtons();
            }
        }
    }

    async function deleteOverlayNow() {
        if (!OV.sourceId || !OV.open) return;
        const mySession = OV.sessionSeq;
        const mySource = OV.sourceId;
        const myAlias = OV.sourceAlias;
        if (OV.pendingWrites.has(mySource)) {
            feedback('该画面的标签正在提交中，请稍候…', 'warn');
            return;
        }
        if (!confirm(`确定彻底清除「${myAlias}」的画面标签？`)) return;
        if (OV.pendingWrites.has(mySource)) {
            feedback('该画面的标签正在提交中，请稍候…', 'warn');
            return;
        }
        OV.pendingWrites.add(mySource);
        syncOverlayActionButtons();
        try {
            const res = await runDirectorWrite(
                `/api/director/sources/${encodeURIComponent(mySource)}/overlay`,
                'DELETE',
                undefined,
                `已清除「${myAlias}」画面标签`
            );
            if (res && OV.open && OV.sessionSeq === mySession && OV.sourceId === mySource) {
                closeOverlayEditor();
            }
        } finally {
            OV.pendingWrites.delete(mySource);
            if (OV.open && OV.sourceId === mySource) {
                syncOverlayActionButtons();
            }
        }
    }

    function initOverlayEditorBindings() {
        const textInput = $('ov-text-input');
        if (textInput) {
            textInput.addEventListener('input', () => {
                OV.text = textInput.value.slice(0, 40);
                refreshOverlayCanvasAndStage();
            });
        }
        const sizeRange = $('ov-size-range');
        if (sizeRange) {
            sizeRange.addEventListener('input', () => {
                OV.widthPermille = Math.max(50, Math.min(1000, parseInt(sizeRange.value, 10) || 180));
                const sv = $('ov-size-val');
                if (sv) sv.textContent = `${Math.round(OV.widthPermille / 10)}%`;
                refreshOverlayCanvasAndStage();
            });
        }
        const trimCb = $('ov-trim-alpha-cb');
        if (trimCb) {
            trimCb.addEventListener('change', () => {
                OV.trimAlpha = trimCb.checked;
                if (OV.rawImage) {
                    OV.uploadedImage = buildImageOverlayResult(OV.rawImage, OV.rawImage.naturalWidth, OV.rawImage.naturalHeight, OV.trimAlpha);
                    syncOverlayEditorControls();
                } else if (OV.trimAlpha && OV.savedImageCanvas) {
                    const trimmed = buildImageOverlayResult(OV.savedImageCanvas, OV.savedImageCanvas.width, OV.savedImageCanvas.height, true);
                    if (trimmed.trimmed) {
                        OV.uploadedImage = trimmed;
                        feedback(`已裁掉四周透明空白（${trimmed.width} × ${trimmed.height}），点「应用到电视」生效`, 'ok');
                        syncOverlayEditorControls();
                    }
                }
            });
        }
        const opRange = $('ov-opacity-range');
        if (opRange) {
            opRange.addEventListener('input', () => {
                OV.opacity = Math.max(51, Math.min(255, parseInt(opRange.value, 10) || 230));
                const ov = $('ov-opacity-val');
                if (ov) ov.textContent = `${Math.round(OV.opacity * 100 / 255)}%`;
                refreshOverlayCanvasAndStage();
            });
        }
        const tv1Cb = $('ov-show-tv1');
        if (tv1Cb) tv1Cb.addEventListener('change', () => { OV.showTv1 = tv1Cb.checked; });
        const tv2Cb = $('ov-show-tv2');
        if (tv2Cb) tv2Cb.addEventListener('change', () => { OV.showTv2 = tv2Cb.checked; });

        const dropzone = $('ov-dropzone');
        const fileInput = $('ov-file-input');
        if (dropzone && fileInput) {
            dropzone.addEventListener('click', () => fileInput.click());
            dropzone.addEventListener('keydown', e => {
                if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileInput.click(); }
            });
            dropzone.addEventListener('dragover', e => { e.preventDefault(); dropzone.classList.add('dragover'); });
            dropzone.addEventListener('dragleave', () => dropzone.classList.remove('dragover'));
            dropzone.addEventListener('drop', e => {
                e.preventDefault();
                dropzone.classList.remove('dragover');
                if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) {
                    handleOverlayImageFile(e.dataTransfer.files[0]);
                }
            });
            fileInput.addEventListener('change', () => {
                if (fileInput.files && fileInput.files[0]) {
                    handleOverlayImageFile(fileInput.files[0]);
                }
            });
        }

        const badge = $('ov-stage-badge');
        const handle = $('ov-resize-handle');
        const stage = $('ov-stage');
        if (badge && handle && stage) {
            const onStart = (kind, e) => {
                if (e.button !== undefined && e.button !== 0) return;
                e.preventDefault();
                e.stopPropagation();
                const sr = stage.getBoundingClientRect();
                const box = computeStageBadgeBox(sr.width || 512, sr.height || 288);
                OV.drag = {
                    kind,
                    startX: e.clientX,
                    startY: e.clientY,
                    stageW: sr.width || 512,
                    stageH: sr.height || 288,
                    origLeft: box.left,
                    origTop: box.top,
                    origW: box.width,
                    origH: box.height,
                    origWidthPermille: OV.widthPermille,
                };
                try { (kind === 'resize' ? handle : badge).setPointerCapture(e.pointerId); } catch (_) {}
            };
            badge.addEventListener('pointerdown', e => {
                if (e.target === handle) return;
                onStart('move', e);
            });
            handle.addEventListener('pointerdown', e => onStart('resize', e));

            const onMove = e => {
                if (!OV.drag) return;
                const d = OV.drag;
                const dx = e.clientX - d.startX;
                const dy = e.clientY - d.startY;
                if (d.kind === 'move') {
                    const availW = Math.max(1, d.stageW - d.origW);
                    const availH = Math.max(1, d.stageH - d.origH);
                    const nextLeft = Math.max(0, Math.min(availW, d.origLeft + dx));
                    const nextTop = Math.max(0, Math.min(availH, d.origTop + dy));
                    OV.xPermille = Math.round(nextLeft * 1000 / availW);
                    OV.yPermille = Math.round(nextTop * 1000 / availH);
                } else {
                    const nextW = Math.max(d.stageW * 0.05, Math.min(d.stageW, d.origW + dx));
                    OV.widthPermille = Math.max(50, Math.min(1000, Math.round(nextW * 1000 / d.stageW)));
                    const sr = $('ov-size-range');
                    if (sr) sr.value = String(OV.widthPermille);
                    const sv = $('ov-size-val');
                    if (sv) sv.textContent = `${Math.round(OV.widthPermille / 10)}%`;
                }
                refreshOverlayCanvasAndStage();
            };
            const onEnd = () => { OV.drag = null; };
            window.addEventListener('pointermove', onMove);
            window.addEventListener('pointerup', onEnd);
            window.addEventListener('pointercancel', onEnd);
        }

        const modal = $('overlay-editor-modal');
        if (modal) {
            modal.addEventListener('click', e => {
                if (e.target === modal) closeOverlayEditor();
            });
        }
        window.addEventListener('keydown', e => {
            if (e.key === 'Escape' && OV.open) closeOverlayEditor();
        });
        window.addEventListener('resize', () => {
            if (OV.open) refreshOverlayCanvasAndStage();
        });
    }

    function renderCastPanel() {
        renderConfigurationWarnings();
        inspectReconnectSources();
        const details = $('studio-cast-details');
        if (details) details.hidden = !castPanelOpen;
        const toggle = $('studio-cast-toggle');
        if (toggle) {
            toggle.textContent = castPanelOpen ? '收起' : '展开详情';
            toggle.setAttribute('aria-expanded', String(castPanelOpen));
        }
        const count = (STATE.cast?.slots || []).filter(s => s.active).length;
        const summary = $('studio-cast-summary');
        if (summary) summary.textContent = count ? `已接入 ${count} 路` : '待机中，点击展开';
        const reconnect = $('studio-auto-reconnect');
        if (reconnect) reconnect.checked = autoReconnect;
        const pill = $('studio-cast-state-pill');
        const authPill = $('studio-cast-auth-pill');
        const passBtn = $('studio-cast-pass-btn');
        const addrBar = $('studio-cast-addr-bar');
        const ipEl = $('studio-cast-lan-ip');
        const grid = $('studio-cast-slots-grid');
        if (!grid) return;
        grid.replaceChildren();

        if (STATE.mode !== 'stack' || STATE.operatorState !== 'unlocked') {
            if (pill) { pill.textContent = '未连接导播'; pill.className = 'pill-state'; }
            if (authPill) authPill.hidden = true;
            if (passBtn) passBtn.hidden = true;
            if (addrBar) addrBar.hidden = true;
            grid.append(el('div', '连接导播引擎后即可查看高速局域网投屏机位状态', 'status-text'));
            return;
        }
        const cast = STATE.cast;
        if (!cast || !cast.available || !cast.enabled) {
            if (pill) { pill.textContent = '未启用'; pill.className = 'pill-state warn'; }
            if (authPill) authPill.hidden = true;
            if (passBtn) passBtn.hidden = true;
            if (addrBar) addrBar.hidden = true;
            grid.append(el('div', '未检测到高速投屏接收组件或已关闭，当前继续使用传统直连方式。', 'status-text'));
            return;
        }

        const slots = Array.isArray(cast.slots) ? cast.slots : [];
        const activeCount = slots.filter(s => s && s.active).length;
        if (pill) {
            pill.textContent = activeCount > 0 ? `正在接收 ${activeCount} 路` : '已就绪 · 等待推流';
            pill.className = 'pill-state ' + (activeCount > 0 ? 'ok' : '');
        }
        if (authPill) {
            authPill.hidden = false;
            authPill.textContent = cast.passphrase_configured ? '已设投屏口令' : '局域网免密模式';
            authPill.className = 'pill-state ' + (cast.passphrase_configured ? 'ok' : 'warn');
        }
        if (passBtn) passBtn.hidden = false;
        if (addrBar) addrBar.hidden = false;
        const ips = (Array.isArray(cast.lan_ips) ? cast.lan_ips : [])
            .filter(ip => typeof ip === 'string' && !ip.startsWith('127.'));
        if (ipEl) {
            ipEl.textContent = ips.length ? ips[0] : '未检测到局域网地址';
            ipEl.title = ips.length > 1 ? `全部可用局域网地址：${ips.join(' / ')}` : '';
        }

        const castStale = panelStaleNote('cast');
        if (castStale) grid.append(el('div', `⚠️ ${castStale}`, 'status-text'));

        for (const s of slots) {
            const isOnline = Boolean(s.active);
            const card = el('div', undefined, 'entity-card' + (isOnline ? ' online' : ''));
            const head = el('div', undefined, 'entity-head');
            const displayAlias = s.alias || s.source_id || `机位 ${s.slot}`;
            head.append(el('span', `机位 ${s.slot} · ${displayAlias}`, 'entity-title'));
            const [stText, stTone] = SOURCE_STATUS_TEXT[s.status] || (isOnline ? ['接收中', 'ok'] : ['等待推流', '']);
            head.append(el('span', isOnline ? stText : '等待推流', 'pill-state' + (isOnline && stTone ? ' ' + stTone : '')));
            card.append(head);

            const slotPort = Number.isInteger(s.port)
                ? s.port
                : (Number.isInteger(cast.base_port) && Number.isInteger(s.slot) ? cast.base_port + s.slot - 1 : null);
            const meta = el('div', undefined, 'entity-meta');
            meta.append(el('div', `接收端口：${slotPort != null ? slotPort : '未分配'}`));
            if (isOnline && s.peer_ip) {
                meta.append(el('div', `推送电脑：${s.peer_ip}`));
            } else {
                meta.append(el('div', '在演讲电脑选择此机位即可自动连入'));
            }
            card.append(meta);

            const acts = el('div', undefined, 'entity-actions');
            const ovBtn = el('button', '🏷 画面标签', 'secondary small-btn');
            ovBtn.type = 'button';
            ovBtn.addEventListener('click', () => openOverlayEditor(s.source_id, displayAlias));
            acts.append(ovBtn);
            if (isOnline) {
                const discBtn = el('button', '断开此路', 'secondary small-btn');
                discBtn.type = 'button';
                discBtn.addEventListener('click', () => manualSourceAction({ source_id: s.source_id, alias: displayAlias }, true));
                acts.append(discBtn);
            }
            card.append(acts);
            grid.append(card);
        }
    }

    function closeCastPassphraseDrawer() {
        const input = $('cast-passphrase-input');
        if (input) input.value = '';
        const drawer = $('cast-passphrase-drawer');
        if (drawer) drawer.hidden = true;
    }

    async function copyCastAddress() {
        const ip = ($('studio-cast-lan-ip')?.textContent || '').trim();
        if (!ip || ip === '--' || ip === '未检测到局域网地址' || ip.startsWith('127.')) {
            return feedback('暂未检测到可用于异机投屏的局域网地址，请检查本机网络连接', 'warn');
        }
        try {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                await navigator.clipboard.writeText(ip);
            } else {
                const ta = document.createElement('textarea');
                ta.value = ip;
                ta.style.position = 'fixed';
                ta.style.opacity = '0';
                document.body.appendChild(ta);
                ta.select();
                document.execCommand('copy');
                ta.remove();
            }
            feedback(`已复制接收机地址：${ip}`, 'ok');
        } catch (_) {
            feedback(`请手动记下接收机地址：${ip}`, 'warn');
        }
    }

    async function submitCastPassphrase(evt) {
        if (evt) evt.preventDefault();
        const input = $('cast-passphrase-input');
        const value = (input ? input.value : '').trim();
        if (input) input.value = '';
        if (value.length < 10 || value.length > 64) {
            return feedback('投屏口令长度须在 10 到 64 个字符之间', 'warn');
        }
        if (/[\s&?#%]/.test(value) || /[^\x21-\x7E]/.test(value)) {
            return feedback('投屏口令仅支持常见英文/数字/符号，且不能包含空格或 ? & # %', 'warn');
        }
        const res = await runDirectorWrite('/api/director/cast/passphrase', 'PUT', { passphrase: value }, '已启用高速投屏口令（旧连接已断开）');
        if (res) {
            closeCastPassphraseDrawer();
        }
    }

    async function clearCastPassphrase() {
        if (!confirm('确定取消投屏口令并恢复「局域网免密模式」？当前已连接的高速投屏会立即断开。')) return;
        const input = $('cast-passphrase-input');
        if (input) input.value = '';
        const res = await runDirectorWrite('/api/director/cast/passphrase', 'PUT', { passphrase: '' }, '已恢复高速投屏局域网免密模式');
        if (res) {
            closeCastPassphraseDrawer();
        }
    }

    window.studioActions = {
        toggleCastPanel() {
            castPanelOpen = !castPanelOpen;
            savePreference('hongwai_cast_panel_open', String(castPanelOpen));
            renderCastPanel();
        },
        setAutoReconnect(enabled) {
            autoReconnect = enabled;
            savePreference('hongwai_auto_reconnect', String(enabled));
            for (const r of reconnectSources.values()) r.nextAt = 0;
        },
        unlockDirector,
        lockDirectorSession,
        logoutStudioSession,
        copyCastAddress,
        submitCastPassphrase,
        clearCastPassphrase,
        closeCastPassphraseDrawer,
        toggleCastPassphraseDrawer: () => {
            const d = $('cast-passphrase-drawer');
            if (!d) return;
            if (!d.hidden) {
                closeCastPassphraseDrawer();
            } else {
                const input = $('cast-passphrase-input');
                if (input) input.value = '';
                d.hidden = false;
            }
        },
        openOverlayEditor,
        closeOverlayEditor,
        saveOverlayNow,
        deleteOverlayNow,
        setOverlayMode: mode => {
            OV.imageLoadSeq += 1;
            if (mode === 'off') {
                OV.uiMode = 'off';
            } else if (mode === 'text' || mode === 'image') {
                OV.uiMode = mode;
                OV.lastActiveMode = mode;
            }
            syncOverlayEditorControls();
        },
        setOverlayPreset: preset => {
            if (OV_PRESETS[preset]) OV.preset = preset;
            syncOverlayEditorControls();
        },
        setOverlayTextColor: color => {
            if (Object.prototype.hasOwnProperty.call(OV_TEXT_COLORS, color)) OV.textColor = color;
            syncOverlayEditorControls();
        },
        setOverlayFontFamily: family => {
            if (OV_FONT_FAMILIES[family]) OV.fontFamily = family;
            syncOverlayEditorControls();
        },
        setOverlayOrientation: orient => {
            OV.orientation = orient === 'vertical' ? 'vertical' : 'horizontal';
            syncOverlayEditorControls();
        },
        setOverlayFontSize: font => {
            if (OV_FONT_PX[font]) OV.fontSize = font;
            syncOverlayEditorControls();
        },
        snapOverlay: (x, y) => {
            OV.xPermille = Math.max(0, Math.min(1000, x));
            OV.yPermille = Math.max(0, Math.min(1000, y));
            refreshOverlayCanvasAndStage();
        },
        fillOverlayFullScreen: () => {
            OV.xPermille = 0;
            OV.yPermille = 0;
            OV.widthPermille = 1000;
            syncOverlayEditorControls();
        },
        trimCurrentImageNow: () => {
            const src = OV.rawImage || (OV.uploadedImage && OV.uploadedImage.canvas) || OV.savedImageCanvas;
            if (!src) {
                feedback('请先选择一张图片', 'warn');
                return;
            }
            const sw = src.naturalWidth || src.width;
            const sh = src.naturalHeight || src.height;
            const res = buildImageOverlayResult(src, sw, sh, true);
            OV.trimAlpha = true;
            OV.uploadedImage = res;
            OV.uiMode = 'image';
            OV.lastActiveMode = 'image';
            if (res.trimmed) {
                feedback(`已裁掉四周透明空白（${res.width} × ${res.height}），点「应用到电视」生效`, 'ok');
            } else {
                feedback('该图片四周已无多余透明空白', 'ok');
            }
            syncOverlayEditorControls();
        },
        armDirector: () => runDirectorWrite('/api/director/control/arm', 'POST', {}, '已允许自动联动'),
        disarmDirector: () => runDirectorWrite('/api/director/control/disarm', 'POST', {}, '已触发紧急暂停（自动联动已停止）'),
        applyLayoutPreset,
        applyTv1LayoutNow,
        discardTv1Draft,
        refreshHeavyPanels,
        refreshLivePanels,
        submitAddSource,
        submitStoreCredential,
        toggleAddSourceDrawer: () => {
            const d = $('add-source-drawer');
            if (d && !d.hidden) d.hidden = true;
            else openSourceEditor(null);
        },
        tv3Prev: () => runDirectorWrite('/api/director/presentation/prev', 'POST', { request_id: makeUuid() }, 'TV3 上一页'),
        tv3Next: () => runDirectorWrite('/api/director/presentation/next', 'POST', { request_id: makeUuid() }, 'TV3 下一页'),
        tv3Goto: () => {
            const page = parseInt($('studio-tv3-goto-page')?.value || '1', 10);
            const click = parseInt($('studio-tv3-goto-click')?.value || '0', 10);
            if (!Number.isInteger(page) || page < 1) return feedback('请输入有效页码', 'warn');
            return runDirectorWrite('/api/director/presentation/goto', 'POST', { page, click: Math.max(0, click), request_id: makeUuid() }, `TV3 跳转至第 ${page} 页`);
        },
        tv3PlaceSlideshow: () => runDirectorWrite('/api/director/presentation/place', 'POST', {}, '定位放映窗口到 TV3'),
        tv3SetBackend: () => {
            const backend = $('studio-tv3-backend')?.value || 'native';
            return runDirectorWrite('/api/director/presentation/target', 'POST', { backend, request_id: makeUuid() }, `切换演示后端为「${backend === 'native' ? '本机 PPT / WPS' : '网页演示'}」`);
        },
        tv3BindDeck: () => {
            const deckId = ($('studio-tv3-deck')?.value || '').trim();
            if (!deckId) return feedback('请先输入文稿名称或标识', 'warn');
            return runDirectorWrite('/api/director/presentation/bind_deck', 'POST', { deck_id: deckId, request_id: makeUuid() }, '绑定演示文稿');
        },
        tv3PlaceWindowMain: () => placeSelectedWindowToTv3('studio-tv3-win-select-main', 'studio-tv3-win-mode-main'),
        tv3PlaceWindowVideo: () => placeSelectedWindowToTv3('studio-tv3-win-select', 'studio-tv3-win-mode'),
        tv3RestoreWindow: () => runDirectorWrite('/api/director/tv3/window/restore', 'POST', {}, '已还原 TV3 窗口位置'),
        onSpeakerSourcePick: () => {
            const picker = $('sv-source-picker');
            const input = $('sv-source-id');
            if (picker && input && picker.value) input.value = picker.value;
        },
    };

    document.addEventListener('DOMContentLoaded', () => {
        hotkeys = window.createHotkeyPanel?.({
            state: STATE, fetch: studioFetch, refreshLive: refreshLivePanels, makeId: makeUuid,
            showVideo: () => window.studioSwitchTab('video'), feedback,
        });
        $('src-port')?.addEventListener('input', () => {
            const port = Number($('src-port').value);
            const hint = $('src-cast-port-hint');
            if (hint) hint.hidden = !(port >= 22118 && port <= 22121);
        });
        initManualChecklist();
        initOverlayEditorBindings();
        const fpsSel = $('studio-preview-fps');
        if (fpsSel) fpsSel.addEventListener('change', startPreviewLoop);

        // 首次使用默认展示「快速上手」，之后默认直接进「现场导播」
        let guideSeen = false;
        let initialTab = null;
        const validTabs = ['guide', 'main', 'video', 'audio', 'ppt', 'htmlctrl'];
        try {
            const hashTab = (window.location.hash || '').replace(/^#/, '');
            const savedTab = sessionStorage.getItem('studio_active_tab');
            if (validTabs.includes(hashTab)) initialTab = hashTab;
            else if (validTabs.includes(savedTab)) initialTab = savedTab;
            guideSeen = localStorage.getItem('studio_guide_seen') === '1';
        } catch (_) {}
        window.studioSwitchTab(initialTab || (guideSeen ? 'main' : 'guide'));

        loadCapabilitiesAndBoot();
        startPreviewLoop();
        livePollTimer = setInterval(() => {
            if (!document.hidden && isDirectorPollable()) {
                if (STATE.currentTab === 'main' || STATE.currentTab === 'guide') {
                    refreshLivePanels();
                } else if (STATE.currentTab === 'video') {
                    refreshHeavyPanels();
                }
            } else if (!document.hidden && STATE.currentTab === 'guide') {
                renderGuideReadiness();
            }
        }, 2500);
    });

    document.addEventListener('visibilitychange', () => {
        if (document.hidden) clearPreviews();
    });
    window.addEventListener('pagehide', () => {
        clearPreviews();
        if (previewTimer) clearInterval(previewTimer);
        if (livePollTimer) clearInterval(livePollTimer);
    });
})();
