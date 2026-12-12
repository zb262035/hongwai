// Real Chromium DOM, local fake transport only. No console or service credentials.
(async () => {
    const byId = id => document.getElementById(id);
    const get = id => byId('hk-' + id);
    const click = id => get(id).click();
    const tick = () => new Promise(resolve => setTimeout(resolve, 15));
    const check = (ok, message) => { if (!ok) throw new Error(message); };
    const enter = (input, value) => {
        input.value = value;
        input.dispatchEvent(new Event('input', {bubbles:true}));
        input.dispatchEvent(new Event('change', {bubbles:true}));
    };
    const d = {
        listener:{enabled:false, bind_ip:'127.0.0.1', port:35892}, active:false, addresses:['192.168.0.7'],
        fingerprint:'b'.repeat(64), devices:[], events:[],
    };
    const state = {operatorState:'locked', mode:'stack', currentTab:'video',
        sources:[{source_id:'first',alias:'讲台'}, {source_id:'other',alias:'<img src=x onerror=alert(0)>'}]};
    const writes = [];
    const requests = async (path, options = {}) => {
        check(path.startsWith('/api/director/hotkeys') && !path.includes('?'), 'unexpected URL');
        if (!options.method) return structuredClone(d);
        const {body, method} = options;
        writes.push([path, method, body]);
        if (path.endsWith('/listener')) {
            d.listener = body;
            d.active = body.enabled;
        } else if (path.endsWith('/devices') && method === 'POST') {
            const device_id = 'd'.repeat(32);
            d.devices.push({...body, device_id, version:1, bindings:[], registered:[], online:false, last_seen_s:null});
            return {data:{device_id, secret:'c'.repeat(64), fingerprint:d.fingerprint, host:d.listener.bind_ip, port:d.listener.port}};
        } else if (path.endsWith('/devices') && method === 'PUT') {
            check(body.version === d.devices[0].version, 'stale config');
            const version = body.version+1;
            d.devices[0] = {...d.devices[0], ...body, version, online:true,
                registered:body.bindings.map(b => ({id:b.id, registered:false, error:1409}))};
            return {data:{version}};
        } else if (path.endsWith('/revoke')) d.devices = [];
        return {data:{}};
    };
    window.confirm = () => true;
    let serial = 0;
    const panel = window.createHotkeyPanel({state, fetch:requests, refreshLive() {}, feedback() {}, showVideo() {},
        makeId:() => 'k'+(++serial)});
    const root = byId('studio-hotkeys');
    check(root.hidden && get('live').hidden, 'should start locked');
    state.operatorState = 'unlocked';
    root.open = true;
    panel.sync();
    await tick();
    check(!root.hidden && !get('settings').disabled, 'panel failed to open');
    check(get('add').disabled && get('ip').options.length === 2, 'listener defaults');
    enter(get('ip'), '192.168.0.7');
    click('start');
    await tick();
    check(d.active && !get('add').disabled, 'start');
    click('add');
    enter(get('name'), '<b>讲台</b>');
    enter(get('source'), 'first');
    click('save');
    await tick();
    check(!get('pairing').hidden && get('credential').type === 'password', 'pair secret');
    check(JSON.parse(get('credential').value).host === '192.168.0.7', 'pair address');
    check(get('bindings').children.length === 0 && !root.querySelector('b'), 'no default or markup');
    click('reveal');
    check(get('credential').type === 'text', 'reveal');
    click('add-rule');
    const row = get('bindings').firstElementChild;
    const [key, action, source] = row.querySelectorAll('select');
    check(![...key.options].some(o => o.value === '123'), 'F12 must be reserved');
    enter(key, '65');
    enter(action, 'select_source');
    enter(source, 'other');
    click('save');
    await tick();
    check(writes.length === 2 && get('notice').textContent.includes('修饰键'), 'bare text key');
    row.querySelector('input').click();
    click('save');
    await tick();
    check(d.devices[0].bindings[0]?.source_id === 'other' && d.devices[0].bindings[0]?.modifiers === 2, 'other source');
    check(get('bindings').textContent.includes('1409'), 'registration conflict');
    d.events = [{time_ms:Date.now(),device_id:d.devices[0].device_id,name:d.devices[0].name,
        action:'select_source',binding:d.devices[0].bindings[0],status:'rejected',reason:'stale_view'}];
    panel.status({hotkeys:{active:true, online:1,total:1,latest:d.events[0]}, targets:{program:{locks:{hotkey_pause:true,operator:true}}}});
    check(get('locks').textContent.includes('TV2 导播锁'), 'operator lock must remain visible');
    click('refresh');
    await tick();
    check(get('events').textContent.includes('Ctrl+A') && get('events').textContent.includes('其他设备已手切'), 'log');
    check(!root.querySelector('img') && !get('live').querySelector('img'), 'unsafe markup');
    check(!get('resume').hidden && get('latest').textContent.includes('已拒绝'), 'live receipt');
    enter(get('name'), '保留编辑中');
    d.devices[0].version++;
    click('refresh');
    await tick();
    check(get('name').value === '保留编辑中' && get('save').disabled && !get('reload').hidden, 'dirty editor clobbered');
    click('reload');
    check(!get('save').disabled, 'reload');
    if (location.hash === '#preview') {
        click('forget');
        return;
    }
    click('resume');
    await tick();
    check(writes.at(-1)[0].endsWith('/resume') && !Object.keys(writes.at(-1)[2]).length, 'resume scope');
    state.currentTab = 'main';
    panel.sync();
    check(get('credential').value === '' && get('pairing').hidden, 'credentials persisted');
    state.currentTab = 'video';
    panel.sync();
    await tick();
    click('revoke');
    await tick();
    check(!d.devices.length && get('editor').hidden, 'revoke');
    click('stop');
    await tick();
    check(!d.active, 'disable');
    state.operatorState = 'locked';
    panel.sync();
    check(root.hidden && get('events').children.length === 0, 'lock');
    document.body.replaceChildren('HOTKEY_UI_PASS');
})().catch(error => {
    document.body.replaceChildren('HOTKEY_UI_FAILED ' + error.message);
});
