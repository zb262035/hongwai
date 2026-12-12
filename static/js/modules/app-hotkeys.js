'use strict';

// Configuration and receipts are operator-only. Never persist or log pair data.
(function () {
    const $ = id => document.getElementById('hk-' + id);
    const modifiers = [[2, 'Ctrl'], [1, 'Alt'], [4, 'Shift'], [8, 'Win']];
    const actions = {
        select_source: 'TV2 切换画面', step_prev: 'TV3 上一步', step_next: 'TV3 下一步',
        pause_auto: '暂停自动联动', resume_auto: '解除热键暂停',
    };
    const results = { completed: '成功', submitted: '已提交', rejected: '已拒绝', failed: '失败', unknown: '结果未知' };
    const reasons = {
        completed: '—', stale_view: '其他设备已手切，请确认画面', expired: '按键已过期',
        config_changed: '设备配置已更新', device_revoked: '设备已吊销', listener_disabled: '监听已关闭',
        execution_timeout: '执行超时', source_not_found: '来源不存在', source_offline: '来源离线',
        presentation_unselected: '未选择演示后端', native_unavailable: '无法连接本机演示',
        deck_mismatch: '演示文稿已变化', bridge_disconnected: '演示页断开', ack_timeout: '未收到演示回执',
        step_unsupported: '演示页不支持动画步进', program_queue_busy: '画面切换队列已满',
        presentation_queue_busy: '演示队列已满', com_timeout: '演示软件超时', not_running: '演示未开始',
        binding_missing: '按键已移除', binding_mismatch: '按键与配置不符', execution_failed: '未执行，请检查现场',
        manual_queue_timeout: '手动操作等待超时', deck_unbound: '未绑定演示文稿',
        step_unconfirmed: '未能确认实际动画步数', invalid_ack_evidence: '演示回执缺少有效位置',
        bridge_reconnected: '演示页已重新连接', bridge_unavailable: '演示页暂不可用',
    };
    const keys = new Map(['Page Up', 'Page Down', 'End', 'Home', '←', '↑', '→', '↓'].map((s, i) => [33+i, s]));
    for (let i = 1; i <= 24; ++i) if (i !== 12) keys.set(111+i, 'F'+i);
    for (let i = 65; i <= 90; ++i) keys.set(i, String.fromCharCode(i));
    for (let i = 0; i < 10; ++i) { keys.set(48+i, String(i)); keys.set(96+i, '小键盘 '+i); }

    function element(tag, value, className) {
        const e = document.createElement(tag);
        if (value != null) e.textContent = String(value);
        if (className) e.className = className;
        return e;
    }
    function show(e, text, tone = '') {
        e.textContent = text;
        e.dataset.tone = tone;
    }
    function combo(b) {
        if (!b) return '—';
        return [...modifiers.filter(([mask]) => b.modifiers & mask).map(([, label]) => label), keys.get(b.vk) || '?'].join('+');
    }
    function tone(status) {
        return status === 'completed' ? 'ok' : status === 'failed' || status === 'rejected' ? 'err' : 'warn';
    }
    function eventTime(e) {
        return new Date(e.time_ms).toLocaleTimeString('zh-CN', {hour12: false});
    }
    function address(value) {
        const v = value.split('.');
        return v.length === 4 && v.every(s => /^(0|[1-9][0-9]{0,2})$/.test(s) && +s < 256)
            && (value === '127.0.0.1' || v[0] === '10' || (v[0] === '192' && v[1] === '168')
                || (v[0] === '172' && +v[1] >= 16 && +v[1] <= 31));
    }
    function picker(label, content) {
        const el = element('label', label);
        el.append(content);
        return el;
    }
    function select(values, blank, initial) {
        const el = element('select');
        el.required = true;
        el.add(new Option(blank, ''));
        for (const [value, name] of values) el.add(new Option(name, String(value)));
        el.value = String(initial || '');
        return el;
    }

    window.createHotkeyPanel = function (desk) {
        const root = document.getElementById('studio-hotkeys');
        if (!root) return null;
        const {state, fetch, refreshLive, makeId, showVideo, feedback} = desk;
        const url = desk.url || '/api/director/hotkeys';
        const unlocked = () => state.mode === 'stack' && state.operatorState === 'unlocked';
        const visible = () => unlocked() && !document.hidden && state.currentTab === 'video' && root.open;
        const sourceName = id => state.sources.find(s => s.source_id === id)?.alias || id;
        let active = false, loading = false, writing = false, generation = 0, expiry;
        let data = null, editor = null, dirty = false, networkEdited = false, addresses = '', logs = '', rows = [];
        const notice = (text, severity = '') => {
            show($('notice'), text, severity);
            $('notice').hidden = !text;
        };
        function forget() {
            clearTimeout(expiry);
            $('credential').value = '';
            $('credential').type = 'password';
            $('reveal').textContent = '显示';
            $('pairing').hidden = true;
        }
        function presentPair(record, name) {
            forget();
            $('pair-title').textContent = name + ' · 配对信息仅本次可见';
            $('credential').value = JSON.stringify(record);
            $('pairing').hidden = false;
            expiry = setTimeout(forget, 120000);
        }
        function fillSources(el, id) {
            const options = state.sources.map(s => [s.source_id, s.alias || s.source_id]);
            const signature = JSON.stringify(options);
            if (el.dataset.sources === signature && id === undefined) return;
            const selected = id ?? el.value;
            el.dataset.sources = signature;
            el.replaceChildren(new Option('选择画面源', ''));
            for (const [value, name] of options) {
                el.add(new Option(name === value ? name : name + ' · ' + value, value));
            }
            if (selected && !options.some(([value]) => value === selected)) {
                el.add(new Option('已移除 · ' + selected, selected));
            }
            el.value = selected || '';
        }
        function closeEditor() {
            editor = null;
            dirty = false;
            rows = [];
            $('editor').hidden = true;
            $('bindings').replaceChildren();
            $('name').value = $('allowed').value = '';
            forget();
            drawDevices();
        }
        function mayDiscard() {
            return (!dirty && $('pairing').hidden) || window.confirm('关闭将清除本次配对信息和未保存的修改。继续吗？');
        }
        function addRule(original) {
            if (rows.length >= 32) return;
            const container = element('div', null, 'hk-row hk-rule');
            const mods = element('div', null, 'hk-mods');
            const flags = modifiers.map(([mask, name]) => {
                const input = element('input');
                input.type = 'checkbox';
                input.checked = Boolean((original?.modifiers || 0) & mask);
                const label = element('label');
                label.append(input, name);
                mods.append(label);
                return [mask, input];
            });
            const key = select(keys, '选择按键', original?.vk);
            const action = select(Object.entries(actions), '选择动作', original?.action);
            const target = element('select');
            const destination = picker('目标画面源', target);
            fillSources(target, original?.source_id || '');
            function adjust() {
                destination.hidden = action.value !== 'select_source';
                target.required = !destination.hidden;
            }
            action.addEventListener('change', adjust);
            adjust();
            const badge = element('span', null, 'hk-registration');
            const remove = element('button', '移除', 'secondary small-btn');
            remove.type = 'button';
            const id = original?.id || makeId();
            const row = {id, original, target, badge, value() {
                const value = {id, modifiers: flags.reduce((n, [bit, el]) => el.checked ? n | bit : n, 0),
                    vk: Number(key.value), action: action.value};
                if (action.value === 'select_source') value.source_id = target.value;
                return value;
            }};
            remove.addEventListener('click', () => {
                container.remove();
                rows = rows.filter(item => item !== row);
                dirty = true;
                registrations();
            });
            container.append(mods, picker('按键', key), picker('动作', action), destination, badge, remove);
            $('bindings').append(container);
            rows.push(row);
        }
        function registrations() {
            if (!editor) return;
            $('add-rule').disabled = rows.length >= 32;
            if (!editor.device_id) {
                show($('edit-state'), '配对后可配置按键，初始为空');
                $('save').disabled = !data?.active;
                return;
            }
            const latest = data.devices.find(d => d.device_id === editor.device_id);
            const conflict = !latest || editor.version !== latest.version;
            $('save').disabled = conflict;
            $('reload').hidden = !latest || (!dirty && !conflict);
            $('revoke').hidden = !latest;
            const status = !latest ? '设备已被吊销' : conflict ? '配置已更新，请重新载入' :
                dirty ? '有修改尚未保存' : '版本 ' + editor.version + ' · ' + (latest.online && data.active ? '在线' : '离线，显示上次回报');
            show($('edit-state'), status, conflict || dirty ? 'warn' : '');
            for (const row of rows) {
                const v = row.value(), o = row.original;
                const report = latest?.registered.find(r => r.id === row.id);
                if (conflict) show(row.badge, '状态已变更', 'warn');
                else if (!o || v.vk !== o.vk || v.modifiers !== o.modifiers || v.action !== o.action || v.source_id !== o.source_id) {
                    show(row.badge, '未下发', 'warn');
                } else if (!report) show(row.badge, '等待注册回报');
                else if (report.registered) show(row.badge, '已注册', 'ok');
                else show(row.badge, report.error === 1409 ? '组合键已占用 (1409)' : '注册失败 (' + report.error + ')', 'err');
            }
        }
        function edit(device) {
            editor = device || {};
            dirty = false;
            const creating = !device;
            $('editor').hidden = false;
            $('title').textContent = creating ? '新设备' : '编辑设备 · ' + device.device_id.slice(0, 8);
            $('name').value = device?.name || '';
            $('allowed').value = device?.allowed_ip || '';
            fillSources($('source'), device?.source_id || '');
            $('rules').hidden = $('revoke').hidden = creating;
            $('reload').hidden = true;
            $('save').textContent = creating ? '生成配对信息' : '保存并下发';
            $('bindings').replaceChildren();
            rows = [];
            for (const b of device?.bindings || []) addRule(b);
            drawDevices();
            registrations();
        }
        function drawDevices() {
            const list = $('devices');
            const devices = data?.devices || [];
            const ids = new Set(devices.map(d => d.device_id));
            for (const child of Array.from(list.children)) {
                if (!ids.has(child.dataset.id)) child.remove();
            }
            if (devices.length === 0) list.append(element('span', '暂未配对设备', 'hk-hint'));
            for (const device of devices) {
                const id = device.device_id;
                let button = Array.from(list.children).find(b => b.dataset.id === id);
                if (!button) {
                    button = element('button', null, 'hk-device');
                    button.type = 'button';
                    button.dataset.id = id;
                    button.append(element('strong'), element('small'), element('small'));
                    button.addEventListener('click', () => {
                        if (editor?.device_id === id) return;
                        if (mayDiscard()) {
                            forget();
                            edit(data.devices.find(d => d.device_id === id));
                            notice('');
                        }
                    });
                    list.append(button);
                }
                button.setAttribute('aria-pressed', String(editor?.device_id === id));
                const [title, detail, count] = button.children;
                title.textContent = device.name + ' · ' + id.slice(0, 6);
                const online = data.active && device.online;
                const seen = device.last_seen_s === null ? '尚未连接' : '离线 ' + device.last_seen_s + ' 秒';
                detail.textContent = (online ? '在线' : seen) + ' · ' + sourceName(device.source_id);
                const success = device.registered.filter(r => r.registered).length;
                const failed = device.registered.length - success;
                show(count, '已注册 ' + success + ' / ' + device.bindings.length + (failed ? ' · ' + failed + ' 组失败' : ''),
                    failed ? 'err' : online && device.bindings.length && device.bindings.length === success ? 'ok' : '');
            }
        }

        function actionText(e) {
            const label = actions[e.action] || '未知动作';
            return e.action === 'select_source' && e.binding?.source_id ? label + ' · ' + sourceName(e.binding.source_id) : label;
        }
        function drawEvents() {
            const signature = JSON.stringify([data.events[0], data.events.length, state.sources.map(s => s.alias)]);
            if (logs === signature) return;
            logs = signature;
            $('no-events').hidden = data.events.length > 0;
            const body = document.createDocumentFragment();
            for (const event of data.events) {
                const row = element('tr');
                const outcome = element('td');
                show(outcome, results[event.status] || '待确认', tone(event.status));
                row.append(element('td', eventTime(event)), element('td', event.name + ' · ' + event.device_id.slice(0, 6)),
                    element('td', combo(event.binding)), element('td', actionText(event)), outcome,
                    element('td', reasons[event.reason] || event.reason || '—'));
                body.append(row);
            }
            $('events').replaceChildren(body);
        }
        function network() {
            const {listener, active, fingerprint} = data;
            const ips = [...new Set([...data.addresses.filter(address), '127.0.0.1', listener.bind_ip])];
            const signature = JSON.stringify(ips);
            if (signature !== addresses) {
                const preferred = $('ip').value || listener.bind_ip;
                addresses = signature;
                $('ip').replaceChildren();
                for (const ip of ips) {
                    const suffix = ip === '127.0.0.1' ? ' · 仅本机测试' : !data.addresses.includes(ip) ? ' · 已离线' : '';
                    $('ip').add(new Option(ip + suffix, ip));
                }
                $('ip').value = ips.includes(preferred) ? preferred : listener.bind_ip;
            }
            if (!networkEdited) {
                $('ip').value = listener.bind_ip;
                $('port').value = listener.port;
            }
            const addr = listener.bind_ip + ':' + listener.port;
            show($('state'), active ? '正在监听 ' + addr : listener.enabled
                ? '监听中断，请检查网卡后重新启用' : '热键监听已关闭', active ? 'ok' : listener.enabled ? 'err' : '');
            $('start').textContent = active ? '应用地址' : '启用监听';
            $('stop').disabled = !listener.enabled;
            $('fingerprint').textContent = fingerprint;
            $('add').disabled = !active || data.devices.length >= 32;
            $('add').title = !active ? '请先启用监听' : data.devices.length >= 32 ? '设备数已达上限' : '';
        }
        function render(latest) {
            data = latest;
            $('settings').disabled = false;
            network();
            drawDevices();
            drawEvents();
            if (editor) {
                const newer = data.devices.find(d => d.device_id === editor.device_id);
                if (newer && newer.version !== editor.version && !dirty) edit(newer);
                fillSources($('source'));
                for (const row of rows) fillSources(row.target);
                registrations();
            }
        }
        async function refresh() {
            if (!visible() || loading || writing) return;
            loading = true;
            const current = generation;
            try {
                const result = await fetch(url);
                if (current === generation && visible()) render(result);
            } catch (err) {
                if (current === generation && visible()) {
                    $('settings').disabled = true;
                    show($('state'), err.message || '热键状态暂时不可用', 'err');
                }
            } finally {
                loading = false;
            }
        }
        async function write(path, method, payload, success, after) {
            if (!unlocked() || writing) return;
            writing = true;
            const current = ++generation;
            $('settings').disabled = $('resume').disabled = $('resume-panel').disabled = true;
            notice('正在提交…');
            try {
                const result = await fetch(url + '/' + path, {method, body: payload});
                if (current !== generation || !unlocked()) return;
                if (visible()) {
                    after?.(result.data);
                    notice(success, 'ok');
                } else if (path === 'resume') feedback(success, 'ok');
            } catch (err) {
                if (current !== generation || !unlocked()) return;
                const msg = err.message || '提交未完成，先刷新核对现场再决定是否重试';
                if (visible()) notice(msg, 'err');
                else feedback(msg, 'err');
            } finally {
                writing = false;
                $('resume').disabled = $('resume-panel').disabled = false;
                // Start a new read even if an obsolete one is still draining.
                loading = false;
                if (unlocked()) {
                    refresh();
                    refreshLive();
                }
            }
        }
        function save(event) {
            event.preventDefault();
            const device = {name: $('name').value.trim(), source_id: $('source').value, allowed_ip: $('allowed').value.trim() || null};
            const validSource = id => state.sources.some(s => s.source_id === id);
            if (!device.name || !validSource(device.source_id)) return notice('请填写设备名称并选择有效来源', 'warn');
            if (device.allowed_ip && !address(device.allowed_ip)) return notice('请填写有效的发送端私网 IPv4 地址，或留空', 'warn');
            if (!editor.device_id) {
                if (!data.active) return notice('请先启用热键监听', 'warn');
                write('devices', 'POST', device, '设备已创建。请先复制配对信息，再配置快捷键。', pair => {
                    const created = {...device, device_id: pair.device_id, version: 1, registered: [], bindings: [], online: false, last_seen_s: null};
                    data.devices.push(created);
                    edit(created);
                    presentPair(pair, device.name);
                });
                return;
            }
            const bindings = rows.map(row => row.value());
            const used = new Set();
            for (const b of bindings) {
                if (!keys.has(b.vk) || !b.action) return notice('请选择按键和动作', 'warn');
                if (b.vk >= 48 && b.vk <= 105 && !b.modifiers) return notice('字母和数字须搭配修饰键', 'warn');
                if (b.action === 'select_source' && !validSource(b.source_id)) return notice('请选择有效的目标画面源', 'warn');
                if (used.has(combo(b))) return notice('组合键重复 · ' + combo(b), 'warn');
                used.add(combo(b));
            }
            const config = {...device, device_id: editor.device_id, version: editor.version, bindings};
            write('devices', 'PUT', config, '配置已保存，等待发送端注册回报', result => {
                const updated = {...editor, ...config, version: result.version, registered: []};
                data.devices = data.devices.map(d => d.device_id === config.device_id ? updated : d);
                edit(updated);
            });
        }

        $('editor').addEventListener('submit', save);
        $('editor').addEventListener('input', () => { dirty = true; registrations(); });
        $('editor').addEventListener('change', () => { dirty = true; registrations(); });
        $('network').addEventListener('input', () => { networkEdited = true; });
        $('network').addEventListener('submit', e => {
            e.preventDefault();
            const bind_ip = $('ip').value, port = Number($('port').value);
            if (!address(bind_ip)) return notice('请选择本机私网地址', 'warn');
            const changed = bind_ip !== data.listener.bind_ip || port !== data.listener.port;
            if (changed && data.devices.length && !window.confirm('更换后旧地址将不再接收热键，已配对电脑需要更新连接信息。继续吗？')) return;
            if (changed) forget();
            write('listener', 'PUT', {enabled: true, bind_ip, port}, '热键监听已启用', () => { networkEdited = false; });
        });
        $('stop').addEventListener('click', () => {
            if (!window.confirm('关闭后，所有发送端的快捷键都将失效。已有暂停保持不变。继续吗？')) return;
            forget();
            write('listener', 'PUT', {...data.listener, enabled: false}, '已关闭监听，保留配对配置', () => { networkEdited = false; });
        });
        $('add').addEventListener('click', () => {
            if (!mayDiscard()) return;
            if (!state.sources.length) return notice('请先添加至少一个画面源', 'warn');
            forget();
            notice('');
            edit(null);
            $('name').focus();
        });
        $('add-rule').addEventListener('click', () => { addRule(); dirty = true; registrations(); });
        $('reload').addEventListener('click', () => {
            if (dirty && !window.confirm('放弃未保存的修改并载入导播机配置吗？')) return;
            edit(data.devices.find(d => d.device_id === editor.device_id));
            notice('');
        });
        $('close').addEventListener('click', () => { if (mayDiscard()) { closeEditor(); notice(''); } });
        $('revoke').addEventListener('click', () => {
            if (!window.confirm('确认吊销「' + editor.name + '」？该设备密钥将失效，未派发的操作会被拒绝。')) return;
            write('revoke', 'POST', {device_id: editor.device_id}, '设备已吊销', closeEditor);
        });
        $('reveal').addEventListener('click', () => {
            const reveal = $('credential').type === 'password';
            $('credential').type = reveal ? 'text' : 'password';
            $('reveal').textContent = reveal ? '隐藏' : '显示';
        });
        $('forget').addEventListener('click', forget);
        $('copy').addEventListener('click', async () => {
            if (!unlocked() || !$('credential').value) return;
            try {
                await navigator.clipboard.writeText($('credential').value);
                notice('已复制，请在对应电脑完成配对并清空剪贴板', 'ok');
            } catch {
                $('credential').type = 'text';
                $('reveal').textContent = '隐藏';
                $('credential').select();
                notice('剪贴板不可用，请按 Ctrl+C 手动复制所选信息', 'warn');
            }
        });
        $('refresh').addEventListener('click', refresh);
        for (const button of [$('resume'), $('resume-panel')]) {
            button.addEventListener('click', () => write('resume', 'POST', {}, '已解除热键暂停，保留导播锁和紧急暂停'));
        }
        $('open').addEventListener('click', () => {
            showVideo();
            root.open = true;
            root.scrollIntoView({block: 'start'});
            sync();
        });
        function status(st) {
            const hk = st?.hotkeys;
            const paused = Boolean(st?.targets?.program?.locks?.hotkey_pause || st?.targets?.presentation?.locks?.hotkey_pause);
            const restrictions = [];
            for (const [target, screen] of [['program', 'TV2'], ['presentation', 'TV3']]) {
                const locks = st?.targets?.[target]?.locks;
                if (locks?.operator) restrictions.push(screen + ' 导播锁');
                if (locks?.supervisor) restrictions.push(screen + ' 监控进程锁');
            }
            if (st?.armed === false) restrictions.push('全局自动联动未开启');
            $('locks').hidden = restrictions.length === 0;
            $('locks').textContent = restrictions.length ? restrictions.join(' · ') + '。热键无法解除这些限制。' : '';
            const summary = !hk ? '状态待确认' : hk.active ? hk.online + ' / ' + hk.total + ' 台在线' : hk.enabled ? '监听中断' : '监听关闭';
            $('summary').textContent = summary + (paused ? ' · 热键已暂停自动联动' : '');
            $('open').textContent = '发送端热键 · ' + summary;
            $('resume').hidden = $('resume-panel').hidden = !paused;
            const event = hk?.latest;
            const recent = event ? [eventTime(event), event.name, combo(event.binding), actionText(event),
                results[event.status] || '待确认', event.reason !== 'completed' && reasons[event.reason]].filter(Boolean).join(' · ') : '';
            const text = [paused ? 'TV2、TV3 自动联动已被热键暂停' : '',
                ...restrictions.filter(s => s.includes('锁')), recent].filter(Boolean).join('　');
            show($('latest'), text, paused || (hk?.enabled && !hk.active) ? 'warn' : event ? tone(event.status) : '');
        }
        function sync() {
            const ready = unlocked();
            root.hidden = $('live').hidden = !ready;
            if (!ready && data) {
                data = null;
                networkEdited = false;
                logs = addresses = '';
                $('events').replaceChildren();
                $('settings').disabled = true;
                $('fingerprint').textContent = '';
                $('ip').replaceChildren();
                $('port').value = '';
                status(null);
                closeEditor();
                notice('');
            }
            const open = visible();
            if (!open) forget();
            if (open === active) return;
            active = open;
            ++generation;
            if (active) refresh();
        }
        root.addEventListener('toggle', sync);
        document.addEventListener('visibilitychange', sync);
        window.addEventListener('pagehide', () => { ++generation; forget(); });
        setInterval(refresh, 1500);
        sync();
        return {sync, status};
    };
})();
