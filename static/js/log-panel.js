/* log-panel.js — 实时日志面板共用模块 (manual.html 等自包含页面引用)
 * 三栏: 实时转录 / 发射日志 / 系统日志。数据源与主控台同源:
 *   /ws/logs JSON 推送 (transcript / live_text / emit_log) + /api/logs 轮询,
 *   WS 断开时回退 /api/get_transcript + /api/get_emit_logs。
 * 系统日志走 seq 增量拉取 (/api/logs?after=<seq>), 只传输新增条目。
 * 后端地址由宿主页面提供: window.__logApi = { base: 'http://ip:port' 或 '' },
 * base 为空 = 与本页面同源。
 */
'use strict';

let logWebSocket = null;
let logWsReconnectAttempts = 0;
const MAX_LOG_WS_RECONNECT = 10;
let lastLogSeq = null;  // /api/logs 增量游标 (null = 尚未建立, 首次全量)

function lpBase() {
  const base = (window.__logApi && window.__logApi.base) || '';
  return base.replace(/\/+$/, '');
}

function lpUrl(path) { return lpBase() + path; }

function lpWsHost() {
  const base = (window.__logApi && window.__logApi.base) || '';
  if (!base) return location.host;
  try { return new URL(base).host; } catch (e) { return location.host; }
}

function escapeHtml(text) {
  const div = document.createElement('div');
  div.textContent = text;
  return div.innerHTML.replace(/'/g, '&#39;').replace(/"/g, '&quot;');
}

function escapeRegex(s) { return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }

function highlightPrompt(text, prompt) {
  if (!prompt) return escapeHtml(text);
  const safeText = escapeHtml(text);
  const safePrompt = escapeHtml(prompt);
  return safeText.replace(new RegExp(`(${escapeRegex(safePrompt)})`, 'gi'), '<span class="highlight-prompt">$1</span>');
}

function buildTranscriptEntry(entry, timestamp) {
  const div = document.createElement('div');
  div.className = 'transcript-entry';
  let html = `<span class="time">[${timestamp}]</span> ` +
    (entry.matched_prompt ? highlightPrompt(entry.text, entry.matched_prompt) : escapeHtml(entry.text || ''));
  if (entry.status === 'executed') {
    div.style.color = 'var(--success)';
    const actionTexts = (entry.actions || []).map(a =>
      a.type === 'IR' && a.success ? '红外发射'
      : a.type === 'PPT' && a.success ? `PPT跳转第${a.page}页` : null).filter(Boolean);
    html += actionTexts.length
      ? ` <strong>→ ${actionTexts.join(' + ')} (${escapeHtml(entry.user || '')})</strong>`
      : ` <strong>→ 指令已执行 (${escapeHtml(entry.user || '')})</strong>`;
  } else if (entry.status === 'no_binding') {
    div.style.color = 'var(--warn)';
    html += ` <strong>→ 未绑定红外码或PPT</strong>`;
  } else if (entry.user) {
    html += ` <span style="color:#888">(识别: ${escapeHtml(entry.user)})</span>`;
  }
  div.innerHTML = html;
  return div;
}

function addEmitLogEntry(data) {
  const box = document.getElementById('emit-log-content');
  if (!box) return;
  const entry = document.createElement('div');
  entry.className = `emit-entry ${data.success ? 'success' : 'failed'}`;
  const isPPT = data.prompt && data.prompt.startsWith('[PPT]');
  const statusText = isPPT
    ? (data.success ? 'PPT切换成功' : 'PPT切换失败')
    : (data.success ? '红外发射成功' : '红外发射失败');
  const actionInfo = data.ir_bytes
    ? `<div>${isPPT ? `切换到: 第 ${escapeHtml(String(data.ir_bytes))} 页` : `发送: ${escapeHtml(String(data.ir_bytes))} 字节`}</div>`
    : '';
  entry.innerHTML = `
    <div><span class="emit-time">[${new Date().toLocaleTimeString()}]</span>
      <span class="emit-status">${data.success ? '✅' : '❌'} ${statusText}</span></div>
    <div>用户: <span class="emit-user">${escapeHtml(data.user || '-')}</span></div>
    <div>关键词: <span class="emit-prompt">${escapeHtml((data.prompt || '-').replace('[PPT] ', ''))}</span></div>
    ${actionInfo}
    ${data.error ? `<div style="color:red">错误: ${escapeHtml(data.error)}</div>` : ''}`;
  box.insertBefore(entry, box.firstChild);
  box.scrollTop = 0;
  while (box.children.length > 30) box.removeChild(box.lastChild);
}

async function lpPost(path) {
  try {
    await fetch(lpUrl(path), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({})
    });
  } catch (e) { /* 清空以本地为准, 请求失败静默 */ }
}

async function clearTranscript() {
  await lpPost('/api/clear_transcript');
  document.getElementById('transcript-content').innerHTML = '';
}

async function clearEmitLog() {
  await lpPost('/api/clear_emit_log');
  document.getElementById('emit-log-content').innerHTML = '';
}

function connectLogWebSocket() {
  if (logWebSocket && logWebSocket.readyState === WebSocket.OPEN) return;
  const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
  logWebSocket = new WebSocket(`${protocol}//${lpWsHost()}/ws/logs`);
  logWebSocket.onmessage = (event) => {
    for (const line of event.data.split('\n')) {
      if (!line.startsWith('\x00JSON:')) continue;
      try {
        const msg = JSON.parse(line.substring(6));
        if (msg.type === 'transcript' && msg.data) {
          const box = document.getElementById('transcript-content');
          box.prepend(buildTranscriptEntry(msg.data, new Date().toLocaleTimeString()));
          box.scrollTop = 0;
          while (box.children.length > 50) box.removeChild(box.lastChild);
        } else if (msg.type === 'live_text') {
          // 流式字幕 (2pass pass-1): 句中实时增长, 句尾清空转正
          const el = document.getElementById('live-caption');
          if (el) {
            const t = (msg.data && msg.data.text) || '';
            el.textContent = t ? `⏳ ${t}` : '';
            el.style.display = t ? 'block' : 'none';
          }
        } else if (msg.type === 'emit_log' && msg.data) {
          if (msg.data.username && !msg.data.user) msg.data.user = msg.data.username;
          addEmitLogEntry(msg.data);
        }
      } catch (e) { /* 忽略畸形推送行 */ }
    }
  };
  logWebSocket.onopen = () => { logWsReconnectAttempts = 0; };
  logWebSocket.onclose = function (event) {
    // 只清理仍指向自己的引用: 重建新连接后旧 socket 的异步 onclose
    // 不能抹掉新引用 (否则新旧并存或退化为纯轮询)
    if (logWebSocket !== null && logWebSocket !== this) return;
    logWebSocket = null;
    if (event.code === 1000 || event.code === 1001) return;
    // 指数退避; 达到上限后转 60s 慢速无限重试, 避免服务器一次较长
    // 重启就让页面永久退化为全量轮询
    if (logWsReconnectAttempts < MAX_LOG_WS_RECONNECT) {
      const delay = Math.min(5000 * Math.pow(1.5, logWsReconnectAttempts), 30000);
      logWsReconnectAttempts++;
      setTimeout(connectLogWebSocket, delay);
    } else {
      setTimeout(connectLogWebSocket, 60000);
    }
  };
}

function closeLogWebSocket() {
  if (logWebSocket) { logWebSocket.close(); logWebSocket = null; }
}

function resetLogPanelState() {
  lastLogSeq = null;
  ['transcript-content', 'emit-log-content', 'log-content'].forEach(id => {
    const b = document.getElementById(id);
    if (b) { b.innerHTML = ''; delete b.dataset.lastTop; delete b.dataset.lastSig; }
  });
}

async function fetchLogs() {
  try {
    const logWsConnected = logWebSocket && logWebSocket.readyState === WebSocket.OPEN;
    const logsUrl = lastLogSeq != null ? lpUrl(`/api/logs?after=${lastLogSeq}`) : lpUrl('/api/logs');
    const requests = [fetch(logsUrl)];
    if (!logWsConnected) {
      requests.push(fetch(lpUrl('/api/get_transcript')));
      requests.push(fetch(lpUrl('/api/get_emit_logs')));
    }
    const responses = await Promise.all(requests);
    const logsRes = responses[0];
    const transcriptRes = logWsConnected ? null : responses[1];
    const emitRes = logWsConnected ? null : responses[2];

    // 系统日志: seq 增量前插, 无 seq (旧服务端) 时退回顶部签名差量
    if (logsRes.ok) {
      const data = await logsRes.json();
      const logs = data.logs || [];
      const box = document.getElementById('log-content');
      if (box && logs.length && logs[0].seq != null) {
        if (lastLogSeq == null) {
          box.innerHTML = '';
          logs.slice(0, 100).forEach(log => {
            const div = document.createElement('div');
            div.innerText = `[${log.time || ''}] ${log.message || ''}`;
            box.appendChild(div);
          });
        } else {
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
        const keyOf = l => `${l.time || ''}|${l.message || ''}`;
        const newTop = keyOf(logs[0]);
        if (box.dataset.lastTop !== newTop) {
          const prevTop = box.dataset.lastTop;
          let i = 0;
          if (prevTop) { while (i < logs.length && keyOf(logs[i]) !== prevTop) i++; }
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

    // 转录回退 (WS 断开时): 服务端列表最新在前, 顺序渲染后最新仍在顶部
    if (transcriptRes && transcriptRes.ok) {
      const entries = (await transcriptRes.json()).transcript || [];
      const box = document.getElementById('transcript-content');
      const signature = entries.length ? `${entries[0].time}|${entries[0].text || ''}` : '';
      if (box && entries.length > 0 && box.dataset.lastSig !== signature) {
        box.innerHTML = '';
        entries.forEach(entry => box.appendChild(buildTranscriptEntry(entry, entry.time || '')));
        box.dataset.lastSig = signature;
      }
    }

    // 发射日志回退 (WS 断开时): 最新在前, 倒序插入使最新在顶
    if (emitRes && emitRes.ok) {
      const entries = (await emitRes.json()).emit_logs || [];
      const box = document.getElementById('emit-log-content');
      const signature = entries.length ? `${entries[0].time}|${entries[0].prompt || ''}` : '';
      if (box && entries.length > 0 && box.dataset.lastSig !== signature) {
        box.innerHTML = '';
        entries.slice().reverse().forEach(entry => {
          if (entry.username && !entry.user) entry.user = entry.username;
          addEmitLogEntry(entry);
        });
        box.dataset.lastSig = signature;
      }
    }
  } catch (e) { /* 轮询失败等下一拍 */ }
}

window.addEventListener('beforeunload', () => { if (logWebSocket) logWebSocket.close(); });
