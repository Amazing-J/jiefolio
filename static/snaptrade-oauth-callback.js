export async function finish(url) {
  const status = document.querySelector('[role=status]');
  status.textContent = '正在核对本人的只读授权…';
  try {
    const response = await fetch('/api/connections/snaptrade/finish', {
      method: 'POST', mode: 'same-origin', credentials: 'same-origin', cache: 'no-store',
      redirect: 'error', referrerPolicy: 'no-referrer',
      headers: {'Content-Type': 'application/json', 'X-JieFolio-App': '1'},
      body: JSON.stringify({callback_url: url})
    });
    if (!response.ok || (await response.json()).ok !== true) throw Error();
    status.textContent = '已完成只读授权。请返回账户连接，选择嘉信账户并核对预览。尚未启用同步。';
  } catch {
    status.textContent = '授权未完成。请使用发起授权时的浏览器和账号，从账户连接页重试。';
  }
}
