'use strict';
(async () => {
  const fullUrl = window.location.href;
  const hasParams = window.location.search.length > 1;
  try { history.replaceState(null, '', '/ths-oauth-callback'); } catch (_) {}
  const title = document.getElementById('oauth-title');
  const detail = document.getElementById('oauth-detail');
  if (!hasParams) {
    title.textContent = '未检测到待处理的授权参数';
    detail.textContent = '请从「账户连接 → 同花顺投资账本」重新发起官方只读授权。';
    return;
  }
  try {
    const res = await fetch('/api/connections/ths_ledger/finish', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-JieFolio-App': '1' },
      body: JSON.stringify({ callback_url: fullUrl })
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.error || ('授权校验未通过（HTTP ' + res.status + '）'));
    title.textContent = '同花顺投资账本只读授权已完成';
    detail.textContent = '已安全保存只读访问令牌，正在自动返回「账户连接」…';
    try {
      const ch = new BroadcastChannel('jiefolio-oauth');
      ch.postMessage({ type: 'ths_ledger_authorized' });
      ch.close();
    } catch (_) {}
    setTimeout(() => { window.location.replace('/#connections'); }, 650);
  } catch (err) {
    title.textContent = '授权未能自动完成';
    detail.textContent = (err && err.message ? err.message : '请确认当前浏览器已登录 JieFolio 后重试。');
  }
})();
