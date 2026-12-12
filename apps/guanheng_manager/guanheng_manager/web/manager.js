'use strict';
const $ = id => document.getElementById(id);
const labels = {web: '观衡 Web', wt_monitor: 'WtMonSvr', observation: '市场观察', collection: 'QuoteFactory',
  business: '业务只读', fullpush: '全推只读', strategy: '策略交易'};
const states = {ready: '就绪', stopped: '已停止', starting: '正在启动', stopping: '正在停止', unknown: '待核实',
  degraded: '已降级', waiting: '等待', backoff: '退避重试', circuit_open: '已熔断', stop_timeout: '停止超时',
  unreachable: '不可达', unconfigured: '未接入', published: '已发布', pending: '待补数'};
let version;
let settings;
let closeManager = true;

async function api(path, method = 'GET', body) {
  const options = {method, credentials: 'same-origin', cache: 'no-store'};
  if (body !== undefined) {
    options.headers = {'Content-Type': 'application/json'};
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.detail || '本机请求失败');
  return result;
}

function feedback(message, error = false) {
  const item = $('feedback');
  item.textContent = message;
  item.dataset.error = error;
  item.hidden = !message;
}

async function act(fn, resultMessage = '') {
  try {
    await fn();
    if (resultMessage) feedback(resultMessage);
  } catch (error) {
    feedback(error.message, true);
  }
}

function row(section, values, state, statusIndex) {
  const tr = document.createElement('tr');
  values.forEach((value, index) => {
    const cell = document.createElement('td');
    if (index === statusIndex) cell.dataset.state = state;
    cell.textContent = value;
    tr.append(cell);
  });
  $(section).append(tr);
}

async function status() {
  const data = await api('/api/status');
  $('business').href = data.web_url;
  $('business').hidden = false;
  $('units').replaceChildren();
  $('upstreams').replaceChildren();
  for (const [name, unit] of Object.entries(data.services)) {
    const suffix = unit.retry_in_seconds ? `，${unit.retry_in_seconds} 秒后重试` : '';
    row('units', [labels[name], states[unit.state] || unit.state, unit.pid || '—', unit.reason + suffix || '—'], unit.state, 1);
  }
  for (const [name, unit] of Object.entries(data.upstreams)) {
    const route = {local_paper: '本地仿真', qmt_counter: 'QMT 柜台'};
    row('upstreams', [labels[name], states[unit.state], route[unit.active_trade_route] || '—',
      unit.rtt_ms !== undefined ? unit.rtt_ms + ' ms' + (unit.clock_offset_ms != null ? ' · 时差 ' + unit.clock_offset_ms + ' ms' : '') : '—'], unit.state, 1);
  }
}

async function config() {
  const result = await api('/api/config');
  version = result.version;
  settings = result.config;
  document.documentElement.dataset.theme = settings.theme;
  document.querySelectorAll('[data-config]').forEach(field => {
    const value = settings[field.dataset.config];
    if (field.type === 'checkbox') field.checked = value;
    else field.value = field.hasAttribute('data-json') ? JSON.stringify(value, null, 2) : value;
  });
}

function selectedPage(button) {
  document.querySelectorAll('nav button').forEach(item => item.removeAttribute('aria-current'));
  button.setAttribute('aria-current', 'page');
  document.querySelectorAll('.page').forEach(page => page.hidden = page.id !== button.dataset.page);
  $('heading').textContent = button.textContent;
}

async function exit(action) {
  const result = await api('/api/system/exit/' + action, 'POST', {close: closeManager});
  const activity = result.activity || {};
  const items = [];
  if (activity.wt_unknown) items.push('策略运行状态未知');
  if (activity.wt_running || activity.active_strategies?.length) items.push('请经观衡 Web 停止在线策略');
  if (activity.backtest_tasks?.length) items.push('请等待回测完成，或在观衡 Web 取消并核验退出');
  if (activity.archiving) items.push('请等待当前归档落盘完成');
  if (activity.pending_operations?.length || activity.complete === false) items.push('任务清单还有待核实项');
  if (result.state === 'stop_timeout') items.push('等待退出超时：' + result.remaining.map(name => labels[name]).join('、'));
  const summary = {prepared: '活动清单已核对，可以停止基础服务。', resumed: '已恢复接受新任务。',
    completed: '基础服务已停止。', waiting: '等待活动结束后重新核对。'};
  $('exit-summary').textContent = items.join('。') || summary[result.state] || result.state;
  $('exit-confirm').disabled = !['prepared', 'stop_timeout'].includes(result.state);
  if (['resumed', 'completed'].includes(result.state)) {
    feedback(summary[result.state]);
    $('exit-dialog').close();
    if (result.state === 'completed' && closeManager) {
      document.body.textContent = '观衡服务管理器已退出，可以关闭此窗口。';
      window.close();
    }
  }
}

document.querySelectorAll('nav button').forEach(button => button.onclick = () => selectedPage(button));
document.querySelectorAll('[data-call]').forEach(button => button.onclick = () => act(async () => {
  const result = await api(button.dataset.call, 'POST', {});
  if (result.stopped === false) throw new Error('服务退出超时，请检查日志');
  await status();
}, '请求已提交。'));
document.querySelectorAll('[data-save]').forEach(button => button.onclick = () => act(async () => {
  const next = {...settings};
  button.closest('section').querySelectorAll('[data-config]').forEach(input => {
    let value = input.value;
    if (input.type === 'number') value = input.valueAsNumber;
    if (input.type === 'checkbox') value = input.checked;
    if (input.hasAttribute('data-json')) value = JSON.parse(value);
    next[input.dataset.config] = value;
  });
  await api('/api/config', 'PUT', {config: next, version});
  await config();
}, '配置已发布。运行中的服务在下次启动时使用新版本。'));

const role = () => $('connection-role').value;
const connection = (action, data) => api('/api/connections/' + role() + '/' + action, 'POST', data);
const createCsr = rotate => act(async () => {
  const result = await connection('csr', {rotate});
  $('csr-label').hidden = false;
  $('csr-value').value = result.csr;
}, '将签名请求交给 QMT Proxy Manager 签发。');
$('csr').onclick = () => createCsr(false);
$('rotate').onclick = () => {
  if (window.confirm('替换未激活的签名请求，继续创建轮换材料？')) createCsr(true);
};
$('connection-role').onchange = () => { $('csr-label').hidden = true; $('csr-value').value = ''; };
$('activate').onclick = () => act(async () => {
  await connection('activate', {server: $('proxy-host').value.trim(), port: $('proxy-port').valueAsNumber,
    ca_sha256: $('fingerprint').value.trim(), certificate: $('client-certificate').value, ca: $('ca-certificate').value});
  await config();
}, '连接已激活。请在受管服务下次启动时使用新凭据。');
$('local-import').onclick = () => act(async () => {
  const data = {directory: $('local-directory').value, ca_sha256: $('fingerprint').value.trim()};
  if ($('proxy-host').value) {
    data.server = $('proxy-host').value.trim(); data.port = $('proxy-port').valueAsNumber;
  }
  await connection('local', data);
  await config();
}, '本机凭据已接入。');

$('load-log').onclick = () => act(async () => {
  const item = await api('/api/logs/' + $('log-unit').value);
  $('log-content').textContent = item.log || '暂无日志';
});
$('load-receipts').onclick = () => act(async () => {
  const data = await api('/api/collection/receipts');
  $('receipts').replaceChildren();
  for (const receipt of data.receipts) {
    const missing = Object.entries(receipt.failures || {}).map(([key, cause]) => key + ' ' + cause);
    row('receipts', [receipt.day, states[receipt.state] || receipt.state, missing.join('、') || '—'], receipt.state, 1);
  }
});
$('archive-retry').onclick = () => act(() => api('/api/collection/retry', 'POST', {day: $('archive-day').valueAsNumber}), '已登记补数重试。');

$('export').onclick = () => act(async () => {
  const bundle = await api('/api/config/export');
  const url = URL.createObjectURL(new Blob([JSON.stringify(bundle, null, 2)], {type: 'application/json'}));
  const link = document.createElement('a');
  link.href = url;
  link.download = 'guanheng-manager-config.v3.json';
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 3000);
});
$('import').onchange = event => act(async () => {
  const file = event.target.files[0];
  if (!file) return;
  const bundle = JSON.parse(await file.text());
  await api('/api/config/import', 'POST', {bundle, version});
  await config();
  event.target.value = '';
}, '版本化配置已导入。');
$('autostart').onchange = event => act(async () => {
  const result = await api('/api/system/autostart', 'POST', {enabled: event.target.checked});
  event.target.checked = result.enabled;
});

document.querySelectorAll('[data-exit]').forEach(button => button.onclick = () => {
  closeManager = button.dataset.exit === 'close';
  $('exit-summary').textContent = '正在暂停任务准入并核对活动。';
  $('exit-confirm').disabled = true;
  $('exit-dialog').showModal();
  act(() => exit('prepare'));
});
$('exit-check').onclick = () => act(() => exit('prepare'));
$('exit-confirm').onclick = () => act(() => exit('continue'));
$('exit-cancel').onclick = () => act(() => exit('cancel'));
$('exit-dismiss').onclick = () => $('exit-dialog').close();

act(async () => {
  const fragment = new URLSearchParams(location.hash.slice(1));
  if (fragment.has('ticket')) {
    history.replaceState(null, '', '/');
    await api('/api/system/ticket', 'POST', {ticket: fragment.get('ticket')});
  }
  await status();
  await config();
  const startup = await api('/api/system/autostart');
  $('startup').hidden = !startup.supported;
  $('autostart').checked = startup.enabled;
  setInterval(() => status().catch(() => {}), 3000);
  if (fragment.has('exit')) document.querySelector('[data-exit=close]').click();
});
