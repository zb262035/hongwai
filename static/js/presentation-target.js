/* Shared explicit presentation target selection for manual and voice controls. */
(() => {
  const bar = document.createElement('section');
  bar.style.cssText = 'padding:10px;background:#152338;color:#fff;display:flex;gap:10px;align-items:center;flex-wrap:wrap';
  const label = document.createElement('span'); label.textContent = '演示控制目标';
  const select = document.createElement('select'); select.setAttribute('aria-label', '演示控制目标');
  for (const [value, text] of [['', '尚未选择'], ['native', '原生 PPT / WPS'], ['html', 'HTML 演示']]) {
    const option = document.createElement('option'); option.value = value; option.textContent = text; select.append(option);
  }
  const button = document.createElement('button'); button.type = 'button'; button.textContent = '应用目标';
  const status = document.createElement('span'); status.setAttribute('role', 'status');
  bar.append(label, select, button, status);
  const slot = document.getElementById('presentation-target-slot');
  if (slot) {
    bar.style.borderRadius = '8px';
    slot.replaceChildren(bar);
  } else {
    document.body.prepend(bar);
  }
  async function refresh() {
    try {
      const response = await fetch('/api/presentation/target');
      if (!response.ok) throw new Error('读取目标失败');
      const state = await response.json(); select.value = state.backend || '';
      status.textContent = state.backend ? `当前：${state.backend}；${state.running ? '在线' : '未就绪'}` : '先选择目标，才能手动或语音翻页';
    } catch (error) { status.textContent = error.message; }
  }
  button.addEventListener('click', async () => {
    button.disabled = true;
    try {
      const response = await fetch('/api/presentation/target', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({backend:select.value})});
      const result = await response.json();
      if (!response.ok) throw new Error(result.detail || '切换失败');
      await refresh();
    } catch (error) { status.textContent = error.message; }
    finally { button.disabled = false; }
  });
  refresh();
})();
