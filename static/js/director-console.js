'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const routes = {
    hotkeys: ['GET', '/api/hotkeys'], listener: ['PUT', '/api/hotkeys/listener'],
    pairDevice: ['POST', '/api/hotkeys/devices'], editDevice: ['PUT', '/api/hotkeys/devices'],
    revokeDevice: ['POST', '/api/hotkeys/revoke'], resumeHotkey: ['POST', '/api/hotkeys/resume'],
    status: ['GET', '/api/control/status'], sources: ['GET', '/api/sources'],
    addSource: ['POST', '/api/sources'], connect: ['POST', '/api/sources/{id}/connect'],
    disconnect: ['POST', '/api/sources/{id}/disconnect'], deleteSource: ['DELETE', '/api/sources/{id}'],
    arm: ['POST', '/api/control/arm'], disarm: ['POST', '/api/control/disarm'],
    lock: ['POST', '/api/control/lock'], resume: ['POST', '/api/control/resume'], override: ['POST', '/api/control/override'],
    layout: ['GET', '/api/layout'], draft: ['PUT', '/api/layout/draft'], apply: ['POST', '/api/layout/apply'], discard: ['POST', '/api/layout/discard'],
    program: ['POST', '/api/program/select'], physical: ['GET', '/api/outputs/physical'], bindings: ['GET', '/api/outputs/bindings'],
    bind: ['POST', '/api/outputs/bind'], unbind: ['DELETE', '/api/outputs/bind/{id}'],
    presentation: ['GET', '/api/observations/presentation'], backend: ['POST', '/api/presentation/target'],
    deck: ['POST', '/api/presentation/bind_deck'], prev: ['POST', '/api/presentation/prev'], next: ['POST', '/api/presentation/next'], goto: ['POST', '/api/presentation/goto'],
    outputStatus: ['GET', '/api/outputs/status'], credentials: ['GET', '/api/credentials'], storeCredential: ['POST', '/api/credentials'], deleteCredential: ['DELETE', '/api/credentials/{id}'], place: ['POST', '/api/presentation/place'],
    tv3Windows: ['GET', '/api/tv3/windows'], tv3PlaceWindow: ['POST', '/api/tv3/window/place'], tv3RestoreWindow: ['POST', '/api/tv3/window/restore'],
    tv1: ['GET', '/api/preview/tv1.bmp'], tv2: ['GET', '/api/preview/tv2.bmp']
  };
  let authenticated = false, refreshing = false, sources = [], draft = null;
  let activeLayoutSources = new Set();
  let tv3Windows = [];
  const tv3WindowKey = w => JSON.stringify([w.hwnd, w.pid, w.thread_id, w.class_name]);
  function renderTv3Windows(payload) {
    tv3Windows = payload.windows || [];
    const select = $('tv3-window-select'), current = select.value;
    select.replaceChildren();
    const placeholder = el('option', '-- 请选择本机窗口 --'); placeholder.value = ''; select.append(placeholder);
    for (const w of tv3Windows) {
      const option = el('option', `${w.process_name ? '[' + w.process_name + '] ' : ''}${w.title}${w.minimized ? ' (已最小化)' : ''}`);
      option.value = tv3WindowKey(w); select.append(option);
    }
    select.value = tv3Windows.some(w => tv3WindowKey(w) === current) ? current : '';
    $('tv3-window-place').disabled = !select.value;
    const p = payload.placed, count = payload.restore_count || 0;
    $('tv3-window-status').textContent = (p ? `当前已定位到 TV3: ${p.process_name ? '[' + p.process_name + '] ' : ''}${p.title} (${p.mode})` : '未定位本机窗口') + (count > 0 ? `（可还原 ${count} 个窗口）` : '');
  }

  const previews = new Map();
  let previewFps = 5, previewTimer = null;
  const pretty = value => JSON.stringify(value, null, 2);
  const requestId = () => crypto.randomUUID();
  function el(tag, text, cls) { const e = document.createElement(tag); if (text !== undefined) e.textContent = text; if (cls) e.className = cls; return e; }
  function clearPreviews() {
    for (const [id, state] of previews) {
      if (state.controller) state.controller.abort();
      if (state.url) URL.revokeObjectURL(state.url);
      state.url = null; $(id).removeAttribute('src');
    }
  }
  // Keep manual control and device administration independent of the Python process.
  const hotkeys = window.createHotkeyPanel?.({
    state: {mode: 'stack', currentTab: 'video', get sources() {return sources;},
      get operatorState() {return authenticated ? 'unlocked' : 'locked';}},
    makeId: requestId, refreshLive: refresh, url: routes.hotkeys[1], showVideo() {},
    feedback(message) { $('message').textContent = message; },
    async fetch(path, {method = 'GET', body} = {}) {
      const key = ['hotkeys', 'listener', 'pairDevice', 'editDevice', 'revokeDevice', 'resumeHotkey']
        .find(k => routes[k][0] === method && routes[k][1] === path);
      if (!key) throw new Error('无效的操作');
      const data = await api(key, body);
      return method === 'GET' ? data : {data};
    },
  });
  function requireLogin() { authenticated = false; $('auth').hidden = false; clearPreviews(); hotkeys?.sync(); }
  async function response(path, options = {}) {
    const r = await fetch(path, {credentials: 'same-origin', cache: 'no-store', ...options});
    if (r.status === 401) { requireLogin(); throw new Error('需要操作员登录'); }
    if (!r.ok) throw new Error(`请求失败 HTTP ${r.status}`);
    return r;
  }
  async function api(key, body, id) {
    const [method, pattern] = routes[key];
    const path = pattern.replace('{id}', encodeURIComponent(id || ''));
    const options = {method};
    if (body !== undefined) { options.headers = {'Content-Type': 'application/json'}; options.body = JSON.stringify(body); }
    const r = await response(path, options);
    return r.status === 204 ? null : r.json();
  }
  async function run(work, button) {
    if (button) button.disabled = true;
    try { const result = await work(); $('message').textContent = result ? pretty(result) : '已更新'; }
    catch (_) { $('message').textContent = authenticated ? '操作未完成，请检查连接、参数和控制状态后重试。' : '需要操作员登录'; }
    finally { if (button) button.disabled = false; }
  }
  function button(label, work, cls) { const b = el('button', label, cls); b.type = 'button'; b.addEventListener('click', () => run(work, b)); return b; }
  function action(id, work) { $(id).addEventListener('click', () => run(work, $(id))); }
  async function mutate(key, body = {}, id) {
    const result = await api(key, body, id); await refresh(); return result;
  }
  function renderSources() {
    $('sources').replaceChildren(); $('program-sources').replaceChildren();
    const tv1Online = [], otherOnline = [];
    for (const s of sources) {
      const box = el('div', undefined, 'target'); box.append(el('h3', `${s.alias} · ${s.source_id}`));
      box.append(el('pre', pretty({host: s.endpoint.host, port: s.endpoint.port, remote_display: s.endpoint.remote_display, status: s.status, last_frame_seq: s.last_frame_seq, last_frame_age_ms: s.last_frame_age_ms, last_error: s.last_error})));
      const row = el('div', undefined, 'row');
      for (const [label, key] of [['Connect','connect'], ['Disconnect','disconnect'], ['Delete','deleteSource']]) row.append(button(label, () => mutate(key, undefined, s.source_id)));
      box.append(row); $('sources').append(box);
      if (s.status === 'receiving') (activeLayoutSources.has(s.source_id) ? tv1Online : otherOnline).push(s);
    }
    if (tv1Online.length) {
      for (const s of tv1Online) $('program-sources').append(button(`${s.alias} (${s.source_id})`, () => mutate('program', {request_id: requestId(), source_id: s.source_id})));
    } else {
      $('program-sources').append(el('span', '暂无 TV1 在线视频源', 'muted'));
    }
    if (otherOnline.length) {
      $('program-sources').append(el('span', '仅人工覆盖：', 'muted'));
      for (const s of otherOnline) $('program-sources').append(button(`${s.alias} (${s.source_id}) [手动]`, () => mutate('program', {request_id: requestId(), source_id: s.source_id})));
    }
  }
  function select(values, current) { const e = el('select'); for (const value of [...new Set(values.concat(current ? [current] : []))]) { const o = el('option', value); o.value = value; e.append(o); } e.value = current || ''; return e; }
  function jsonDraft() { $('draft-json').textContent = pretty(draft); }
  function renderDraft() {
    $('regions').replaceChildren();
    draft.regions.forEach((r, index) => {
      const row = el('tr');
      const source = select(sources.map(s => s.source_id), r.source_id); source.onchange = () => {r.source_id = source.value; jsonDraft();};
      let td = el('td'); td.append(source); row.append(td);
      for (const key of ['x','y','w','h']) {
        const input = el('input'); input.type = 'number'; input.step = '0.01'; input.min = '0'; input.max = '1'; input.value = r.rect[key]; input.setAttribute('aria-label', key);
        input.oninput = () => {r.rect[key] = Number(input.value); jsonDraft();}; td = el('td'); td.append(input); row.append(td);
      }
      const fit = select(['contain','cover','stretch'], r.fit); fit.onchange = () => {r.fit = fit.value; jsonDraft();}; td = el('td'); td.append(fit); row.append(td);
      const z = el('input'); z.type = 'number'; z.step = '1'; z.value = r.z_order; z.setAttribute('aria-label', 'z_order'); z.oninput = () => {r.z_order = Number(z.value); jsonDraft();}; td = el('td'); td.append(z); row.append(td);
      td = el('td'); td.append(button('Remove', () => {draft.regions.splice(index, 1); renderDraft();})); row.append(td); $('regions').append(row);
    }); jsonDraft();
  }
  function region(source, rect, z) { return {region_id: requestId(), source_id: source, rect: {x:rect[0], y:rect[1], w:rect[2], h:rect[3]}, fit:'contain', z_order:z}; }
  const presets = {
    Single: [[0,0,1,1]], '2-Split (50/50)': [[0,0,.5,1],[.5,0,.5,1]],
    '1-Big-3-Small': [[0,0,.75,1],[.75,0,.25,1/3],[.75,1/3,.25,1/3],[.75,2/3,.25,1/3]],
    '2x2 Grid': [[0,0,.5,.5],[.5,0,.5,.5],[0,.5,.5,.5],[.5,.5,.5,.5]]
  };
  for (const [name, rects] of Object.entries(presets)) $('presets').append(button(name, () => {
    if (!sources.length) throw new Error('no_sources');
    draft = {name, regions:rects.map((r,i) => region(sources[i % sources.length].source_id, r, i))}; renderDraft();
  }));
  function renderOutputs(physical, data) {
    $('physical').replaceChildren(el('pre', pretty(physical))); $('bindings').replaceChildren();
    const bindings = data.bindings || [];
    $('pending').hidden = !(data.pending_rebind || bindings.some(b => b.pending_rebind || physical.filter(p => p.device_path === b.device_path).length !== 1));
    for (const [role, label] of [['tv1_layout', 'TV1 多源布局'], ['tv2_program', 'TV2 独立节目'], ['tv3_presentation', 'TV3 演示画面'], ['operator_console', '导播台']]) {
      const bound = bindings.find(b => b.role === role); const box = el('div', undefined, 'target');
      box.append(el('h3', label), el('pre', bound ? pretty(bound) : '未绑定'));
      const output = el('select'); output.setAttribute('aria-label', `${role} physical output`);
      for (const p of physical) { const o = el('option', `${p.friendly_name} · ${p.gdi_name} · ${p.device_path}`); o.value = p.device_path; output.append(o); }
      if (bound) output.value = bound.device_path;
      const alias = el('input'); alias.value = bound ? bound.alias : role; alias.setAttribute('aria-label', `${role} alias`);
      box.append(output, alias, button('Bind', () => mutate('bind', {role, device_path:output.value, alias:alias.value})), button('Unbind', () => mutate('unbind', undefined, role))); $('bindings').append(box);
    }
  }
  let outputSignature = '';
  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    try {
      const status = await api('status'); authenticated = true; $('auth').hidden = true;
      hotkeys?.sync();
      hotkeys?.status(status);
      $('armed').textContent = status.armed ? '已布防 ARMED' : '已撤防 DISARMED'; $('armed').className = `badge ${status.armed ? 'armed' : 'disarmed'}`;
      $('global').textContent = pretty({boot_epoch:status.boot_epoch, recognition_session_id:status.recognition_session_id});
      $('targets').replaceChildren();
      for (const target of ['program','layout','presentation','ir']) {
        const box = el('div', undefined, 'target'); box.append(el('h3', target), el('pre', pretty(status.targets[target])));
        for (const key of ['lock','resume','override']) box.append(button(key, () => mutate(key, {target}))); $('targets').append(box);
      }
      $('program').textContent = `活动 TV2: ${pretty(status.targets.program.observed_state)}`;
      const keys = ['sources','layout','physical','bindings','presentation','outputStatus','credentials','tv3Windows'];
      const settled = await Promise.allSettled(keys.map(k => api(k)));
      if (!authenticated) throw new Error('需要操作员登录');
      const data = Object.fromEntries(keys.map((k, i) => [k, settled[i].status === 'fulfilled' ? settled[i].value : null]));
      const failed = keys.filter((k, i) => settled[i].status === 'rejected');
      if (data.layout) activeLayoutSources = new Set((data.layout.active?.regions || []).map(r => r.source_id));
      if (data.sources) {
        const changed = pretty(data.sources.map(s => [s.source_id,s.alias])) !== pretty(sources.map(s => [s.source_id,s.alias]));
        sources = data.sources; renderSources();
        if (data.layout) {
          $('revision').textContent = `Active revision: ${data.layout.revision}`;
          if (!draft) {draft = data.layout.draft; renderDraft();} else if (changed && ! $('regions').contains(document.activeElement)) renderDraft();
        }
      } else if (data.layout) {
        renderSources();
        $('revision').textContent = `Active revision: ${data.layout.revision}`;
        if (!draft) {draft = data.layout.draft; renderDraft();}
      }
      if (data.physical && data.bindings) {
        const signature = pretty([data.physical, data.bindings]);
        if (signature !== outputSignature) {renderOutputs(data.physical, data.bindings); outputSignature = signature;}
      } else if (failed.includes('physical')) {
        $('physical').replaceChildren(el('pre', '物理显示器枚举失败，请检查本机显示输出连接。'));
      }
      if (data.tv3Windows) renderTv3Windows(data.tv3Windows);
      if (data.presentation) $('presentation').textContent = pretty(data.presentation);
      if (data.outputStatus) $('output-status').textContent = pretty(data.outputStatus);
      if (data.credentials) {
        $('credential-refs').replaceChildren(el('p', data.credentials.available ? 'DPAPI 凭据库已就绪' : 'DPAPI 凭据库不可用'));
        for (const ref of data.credentials.refs) { const row = el('div', undefined, 'row'); row.append(el('span', ref), button('Delete', () => mutate('deleteCredential', undefined, ref))); $('credential-refs').append(row); }
      }
      if (failed.length) throw new Error(`部分面板加载失败: ${failed.join(', ')}`);
    } finally { refreshing = false; }
  }
  $('login').addEventListener('submit', e => {
    e.preventDefault(); const input = $('token'); let token = input.value; input.value = '';
    const body = JSON.stringify({token}); token = '';
    run(async () => {
      $('login-status').textContent = '';
      try { await response('/auth/session', {method:'POST', headers:{'Content-Type':'application/json'}, body}); await refresh(); }
      catch (_) { $('login-status').textContent = '登录失败，请检查令牌或服务连接。'; }
    });
  });
  function form(id, work) { $(id).addEventListener('submit', e => {e.preventDefault(); const values = Object.fromEntries(new FormData(e.currentTarget)); run(() => work(values), e.submitter);}); }
  form('add-source', v => mutate('addSource', {source_id:v.source_id, alias:v.alias, endpoint:{host:v.host, port:Number(v.port), remote_display:Number(v.remote_display), credential_ref:v.credential_ref || null}}));
  $('credential-form').addEventListener('submit', e => {
    e.preventDefault(); const input = $('credential-secret');
    const body = {credential_ref:$('credential-ref').value, secret:input.value}; input.value = '';
    run(async () => {try {return await mutate('storeCredential', body);} finally {body.secret = ''; }}, e.submitter);
  });
  action('tv3-windows-refresh', async () => { const res = await api('tv3Windows'); renderTv3Windows(res); return {windows: res.windows.length, placed: res.placed}; });
  $('tv3-window-place').disabled = true;
  $('tv3-window-select').addEventListener('change', () => { $('tv3-window-place').disabled = !$('tv3-window-select').value; });
  action('tv3-window-place', async () => { const val = $('tv3-window-select').value; const w = tv3Windows.find(w => tv3WindowKey(w) === val); if (!w) throw new Error('no_window_selected'); return mutate('tv3PlaceWindow', {hwnd: w.hwnd, pid: w.pid, thread_id: w.thread_id, class_name: w.class_name, mode: $('tv3-window-mode').value}); });
  action('tv3-window-restore', () => mutate('tv3RestoreWindow', {}));
  action('place', () => mutate('place', {}));
  form('backend-form', v => mutate('backend', {backend:v.backend, request_id:requestId()}));
  form('deck-form', v => mutate('deck', {deck_id:v.deck_id, request_id:requestId()}));
  form('goto-form', v => mutate('goto', {page:Number(v.page), click:Number(v.click), request_id:requestId()}));
  for (const key of ['arm','disarm','prev','next']) action(key, () => mutate(key, key === 'prev' || key === 'next' ? {request_id:requestId()} : {}));
  action('refresh', refresh);
  action('add-region', () => {if (!sources.length) throw new Error('no_sources'); draft.regions.push(region(sources[0].source_id,[0,0,1,1],draft.regions.length)); renderDraft();});
  action('draft', async () => {const result = await api('draft', draft); await refresh(); return result;});
  action('apply', async () => {await api('draft', draft); const result = await api('apply', {}); draft = result.draft; renderDraft(); await refresh(); return result;});
  action('discard', async () => {const result = await api('discard', {}); draft = result.draft; renderDraft(); await refresh(); return result;});
  async function preview(id) {
    if (!authenticated || document.hidden) return;
    let state = previews.get(id); if (!state) {state = {busy:false, url:null, controller:null}; previews.set(id,state);}
    if (state.busy) return; state.busy = true; state.controller = new AbortController();
    try {
      const r = await response(routes[id][1], {signal:state.controller.signal}); const blob = await r.blob();
      if (!authenticated || document.hidden) return;
      const url = URL.createObjectURL(blob); const old = state.url; state.url = url; $(id).src = url; if (old) URL.revokeObjectURL(old);
      $(`${id}-status`).textContent = `活动画面 · ${previewFps} FPS（960×540 网页预览）`;
    } catch (_) { $(`${id}-status`).textContent = '预览不可用'; }
    finally {state.busy = false; state.controller = null;}
  }
  function startPreviewTimer() {
    clearInterval(previewTimer);
    const value = $('preview-fps').value;
    previewFps = ['1', '5', '10'].includes(value) ? Number(value) : 5;
    $('preview-fps').value = String(previewFps);
    previewTimer = setInterval(() => {preview('tv1'); preview('tv2');}, Math.round(1000 / previewFps));
  }
  $('preview-fps').addEventListener('change', startPreviewTimer);
  startPreviewTimer();
  setInterval(() => {if (authenticated && !document.hidden) run(refresh);}, 3000);
  document.addEventListener('visibilitychange', () => {if (document.hidden) clearPreviews();});
  window.addEventListener('pagehide', clearPreviews);
  run(refresh);
})();
