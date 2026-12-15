'use strict';

// 在加载业务工作区之前兑换启动器的一次性票据，票据不进入 React 路由或浏览器历史。
async function enterWorkspace() {
  const fragment = new URLSearchParams(location.hash.slice(1));
  if (fragment.has('ticket')) {
    history.replaceState(null, '', '/admin/');
    const response = await fetch('/admin/api/system/ticket', {
      method: 'POST', mode: 'same-origin', credentials: 'omit', cache: 'no-store', redirect: 'error',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ticket: fragment.get('ticket')}),
      signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw new Error();
    const {session} = await response.json();
    if (!session) throw new Error();
    sessionStorage.setItem('guanheng.manager.session', session);
  }
  location.replace(fragment.has('home') ? '/' : '/management');
}

enterWorkspace().catch(() => {
  document.querySelector('[role=status]').textContent = '无法建立管理会话，请从观衡启动器重新打开观衡 Web。';
  document.querySelector('a').hidden = false;
});
