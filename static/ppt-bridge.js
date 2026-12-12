/**
 * ppt-bridge.js — HTML 演示文稿语音桥
 *
 * 用法: 在演示页末尾加一行 (服务器即语音控制系统):
 *   <script src="http://<服务器IP>:35889/static/ppt-bridge.js"></script>
 *
 * 支持三种演示实现 (自动探测, 优先级从高到低):
 *   1. 自定义契约: window.__pptGoto(page, step) + window.__pptStatus()
 *      热键另需 __pptStep(+1 或 -1)，异步时返回 Promise，完成后状态中应有实际 step。
 *   2. reveal.js:  Reveal.slide(页-1, 0, 步) + 事件回报
 *   3. 键盘兜底:   向页面派发方向键 (仅 next/prev, 无法精确跳页)
 *
 * 跨源部署: 演示页不在本机/非同源时, 在引入前设置 window.PPT_BRIDGE_URL
 *   window.PPT_BRIDGE_URL = 'ws://192.168.1.5:35889/ws/ppt_bridge';
 *
 * 状态徽标: 自动在右下角注入"桥: 已连接/重连中…"小胶囊, 无需演示页做任何事。
 * 比赛等场合不想显示时, 在引入本脚本前设置:
 *   window.PPT_BRIDGE_HIDE_BADGE = true;
 */
(function () {
    'use strict';

    function bridgeUrl() {
        if (window.PPT_BRIDGE_URL) return window.PPT_BRIDGE_URL;
        if (location.protocol === 'http:' || location.protocol === 'https:') {
            return (location.protocol === 'https:' ? 'wss://' : 'ws://')
                + location.host + '/ws/ppt_bridge';
        }
        return 'ws://localhost:35889/ws/ppt_bridge';  // file:// 打开时的默认
    }

    // ---- 状态采集 ----
    var stateSeq = 0, authenticated = false;
    function deckId() {
        var value = window.PPT_BRIDGE_DECK_ID || window.__pptDeckId;
        if (typeof value === 'function') value = value();
        return typeof value === 'string' && value ? value :
            (location.pathname || document.title || 'default-deck');
    }
    function stateMessage(type) {
        return Object.assign({}, collectStatus() || {}, {
            type: type, deck_id: deckId(), state_seq: ++stateSeq
        });
    }
    function collectStatus() {
        try {
            if (typeof window.__pptStatus === 'function') {
                var s = window.__pptStatus() || {};
                var known = Number.isInteger(s.step) && s.step >= 0;
                return { page: s.page, step: known ? s.step : null, total_pages: s.total || s.total_pages,
                    supports_steps: known && typeof window.__pptStep === 'function' };
            }
            if (typeof Reveal !== 'undefined' && Reveal.getIndices) {
                var idx = Reveal.getIndices();
                return {
                    page: (idx.h || 0) + 1,
                    step: Number.isInteger(idx.f) ? Math.max(0, idx.f + 1) : 0,
                    supports_steps: typeof Reveal.next === 'function' && typeof Reveal.prev === 'function',
                    total_pages: Reveal.getTotalSlides ? Reveal.getTotalSlides() : null
                };
            }
        } catch (e) { /* 演示页自身实现异常不影响桥 */ }
        return null;
    }

    // ---- 指令执行 ----
    function key(k) {
        document.dispatchEvent(new KeyboardEvent('keydown', { key: k, bubbles: true }));
    }

    function execGoto(page, click) {
        if (typeof window.__pptGoto === 'function') {
            window.__pptGoto(page, click);
            return;
        }
        if (typeof Reveal !== 'undefined' && Reveal.slide) {
            Reveal.slide(page - 1, 0, (click || 0) - 1);
            return;
        }
        // 键盘兜底: 无法精确跳页, 尽力而为(从当前页逐步推进)
        var cur = collectStatus();
        if (cur && cur.page != null) {
            var diff = page - cur.page;
            for (var i = 0; i < Math.abs(diff); i++) key(diff > 0 ? 'ArrowRight' : 'ArrowLeft');
        } else {
            key('ArrowRight');
        }
    }

    function execStep(dir, requireSteps) {
        if (typeof window.__pptStep === 'function') return window.__pptStep(dir);
        if (requireSteps) {
            return dir > 0 ? Reveal.next() : Reveal.prev();
        }
        key(dir > 0 ? 'ArrowRight' : 'ArrowLeft');
    }

    // ---- WebSocket 连接 (自动重连, 指数退避) ----
    var ws = null, attempts = 0, timer = null, hbTimer = null;

    // ---- 右下角状态徽标 (自动注入; PPT_BRIDGE_HIDE_BADGE=true 关闭) ----
    var badgeEl = null;
    function ensureBadge() {
        if (badgeEl || window.PPT_BRIDGE_HIDE_BADGE) return;
        if (!document.body) { document.addEventListener('DOMContentLoaded', ensureBadge); return; }
        badgeEl = document.createElement('div');
        badgeEl.id = 'ppt-bridge-badge';
        badgeEl.textContent = '桥: 连接中…';
        badgeEl.style.cssText = 'position:fixed;bottom:16px;right:16px;z-index:99999;'
            + 'padding:6px 14px;border-radius:99px;font-size:0.85rem;'
            + 'font-family:sans-serif;color:#fff;background:#92400E;opacity:.85;'
            + 'pointer-events:none;user-select:none;transition:background .3s;';
        document.body.appendChild(badgeEl);
    }
    function setBadge(state) {
        ensureBadge();
        if (!badgeEl) return;
        if (state === 'on') { badgeEl.textContent = '桥: 已连接'; badgeEl.style.background = '#14532D'; }
        else if (state === 'off') { badgeEl.textContent = '桥: 重连中…'; badgeEl.style.background = '#7F1D1D'; }
        else { badgeEl.textContent = '桥: 连接中…'; badgeEl.style.background = '#92400E'; }
    }

    function send(obj) {
        if (ws && ws.readyState === WebSocket.OPEN) {
            try { ws.send(JSON.stringify(obj)); } catch (e) { /* ignore */ }
        }
    }

    function report() {
        if (authenticated) send(stateMessage('status'));
    }

    function startReports() {
        if (authenticated) return;
        authenticated = true;
        setBadge('on');
        send(stateMessage('hello'));
        if (!hbTimer) hbTimer = setInterval(report, 2000);
    }

    function connect() {
        try { ws = new WebSocket(bridgeUrl()); }
        catch (e) { scheduleReconnect(); return; }

        ws.onopen = function () {
            attempts = 0;
            authenticated = false;
            if (window.PPT_BRIDGE_TOKEN) {
                send({type: 'auth', token: window.PPT_BRIDGE_TOKEN});
            } else {
                startReports();
            }
        };
        ws.onmessage = async function (ev) {
            var channel = this;
            if (channel !== ws) return;
            var msg;
            try { msg = JSON.parse(ev.data); } catch (e) { return; }
            if (msg && msg.type === 'auth_ok') { startReports(); return; }
            if (!authenticated || !msg || !msg.action) return;
            var ok = true, reason = '';
            try {
                if (msg.expected_deck_id && msg.expected_deck_id !== deckId()) {
                    ok = false; reason = 'deck_mismatch';
                } else if (msg.action === 'goto') execGoto(msg.page, msg.click || 0);
                else if (msg.require_steps && !(collectStatus() || {}).supports_steps) {
                    ok = false; reason = 'step_unsupported';
                }
                else if (msg.action === 'next' || msg.action === 'prev') {
                    if (msg.require_steps && Number.isFinite(msg.expires_in_ms)
                        && performance.now() - ev.timeStamp >= msg.expires_in_ms) {
                        ok = false; reason = 'expired';
                    } else if (await execStep(msg.action === 'next' ? 1 : -1, msg.require_steps) === false) {
                        ok = false; reason = 'execution_failed';
                    }
                }
                else if (msg.action !== 'ping') { ok = false; reason = 'unknown_action'; }
            } catch (e) { ok = false; reason = 'execution_failed'; }
            if (!authenticated || channel !== ws) return;
            if (msg.action_id) {
                send(Object.assign(stateMessage('ack'), {
                    action_id: msg.action_id, ok: ok, reason: reason
                }));
            }
            setTimeout(report, 120);
        };
        ws.onclose = function () {
            authenticated = false; setBadge('off'); scheduleReconnect();
        };
        ws.onerror = function () { try { ws.close(); } catch (e) { } };
    }

    function scheduleReconnect() {
        if (hbTimer) { clearInterval(hbTimer); hbTimer = null; }
        if (timer) return;
        var delay = Math.min(1000 * Math.pow(1.5, attempts++), 15000);
        timer = setTimeout(function () { timer = null; connect(); }, delay);
    }

    // reveal.js 事件: 状态变化立即上报
    function hookReveal() {
        if (typeof Reveal === 'undefined' || !Reveal.on) return;
        ['slidechanged', 'fragmentshown', 'fragmenthidden', 'ready'].forEach(function (ev) {
            Reveal.on(ev, function () { setTimeout(report, 50); });
        });
    }
    if (typeof Reveal !== 'undefined') {
        // Reveal 已初始化
        hookReveal();
    } else {
        // 等 Reveal 异步初始化
        document.addEventListener('DOMContentLoaded', function () {
            setTimeout(hookReveal, 300);
        });
    }

    setBadge('wait');
    connect();

})();
