(() => {
  'use strict';

  const state = {
    bootstrap: null,
    selectedId: null,
    activeTab: 'runtime',
    snippetTarget: 'wt_online',
    snippetClientId: '',
    snippetsCache: null,
    tabDraft: new Map(),
    pollTimer: null,
    connected: false,
    exited: false,
    revision: 0,
    refreshing: 0,
    disconnects: 0,
    lastRefresh: 0,
  };

  function isEditingTab() {
    if (state.tabDraft.size) return true;
    const active = document.activeElement;
    const container = el('tab-content');
    if (!active || !container || !container.contains(active)) return false;
    return /^(INPUT|TEXTAREA|SELECT)$/.test(active.tagName);
  }

  function el(id) { return document.getElementById(id); }

  function chinaTime(ms) {
    return new Date(ms).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) + '（北京时间）';
  }

  function esc(val) {
    return String(val == null ? '' : val)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function toast(msg, isError = false) {
    const box = el('toast-box');
    const node = document.createElement('div');
    node.className = 'toast' + (isError ? ' error' : '');
    node.textContent = msg;
    box.appendChild(node);
    setTimeout(() => node.remove(), isError ? 5000 : 3200);
  }

  function setConnected(connected, detail = '') {
    state.connected = connected;
    el('workspace').classList.toggle('hidden', !connected);
    el('connection-error').classList.toggle('hidden', connected);
    for (const id of ['btn-global-settings', 'btn-shutdown']) el(id).disabled = !connected;
    document.querySelectorAll('[data-theme-choice]').forEach((btn) => { btn.disabled = !connected; });
    if (connected) return;
    // 失联后只接受完整的新快照。旧确认框不能在重连后继续提交。
    state.revision++;
    state.disconnects++;
    state.refreshing = 0;
    state.snippetsCache = null;
    closeModal();
    el('hero-menu-dropdown').classList.add('hidden');
    el('guardian-pill').className = 'pill pill-warn';
    el('guardian-pill').textContent = '实例状态未知';
    el('state-root-label').textContent = '上次成功刷新：' +
      (state.lastRefresh ? chinaTime(state.lastRefresh) : '尚未连接');
    el('connection-title').textContent = state.exited ? '管理器已退出' : '无法核实 Proxy 状态';
    el('connection-detail').textContent = detail;
    el('btn-reconnect').disabled = state.exited;
    el('btn-refresh').disabled = state.exited;
  }

  async function api(path, options = {}) {
    const opts = Object.assign({ credentials: 'same-origin', headers: {} }, options);
    const bootstrap = path === '/api/bootstrap';
    const disconnects = state.disconnects;
    if (!bootstrap && !state.connected) throw new Error('管理器已断开，请先重新连接。');
    if (opts.body && typeof opts.body !== 'string') {
      opts.body = JSON.stringify(opts.body);
      opts.headers['Content-Type'] = 'application/json';
    }
    let resp, data;
    try {
      opts.signal = AbortSignal.timeout(opts.method === 'POST' ? 120000 : 8000);
      resp = await fetch(path, opts);
      data = await resp.json();
      if (!data || typeof data !== 'object') throw new Error();
    } catch (_) {
      const message = opts.method === 'POST'
        ? '未收到管理器的确认，操作结果未知。请重新连接并核对状态，勿重复提交。'
        : '管理服务没有响应，正在自动重试。';
      if (opts.method === 'POST' && !bootstrap && !state.exited && disconnects === state.disconnects) setConnected(false, message);
      throw new Error(message);
    }
    if (!resp.ok) {
      if (resp.status === 403) {
        const message = '当前窗口的授权已失效，请从托盘重新打开控制台。';
        if (!bootstrap && !state.exited && disconnects === state.disconnects) setConnected(false, message);
        throw new Error(message);
      }
      throw new Error(data.error || `请求失败 (${resp.status})`);
    }
    if (!bootstrap && disconnects !== state.disconnects) {
      throw new Error('连接已变更，请重新核对操作结果。');
    }
    return data;
  }

  function applyTheme(choice) {
    const mode = choice || 'light';
    let resolved = mode;
    if (mode === 'system') {
      resolved = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    }
    document.documentElement.setAttribute('data-theme', resolved);
    document.querySelectorAll('[data-theme-choice]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.themeChoice === mode);
    });
  }

  function currentInstance() {
    if (!state.bootstrap) return null;
    const found = state.bootstrap.instances.find((i) => i.instance_id === state.selectedId);
    if (found) return found;
    const first = state.bootstrap.instances[0];
    state.selectedId = first?.instance_id || null;
    state.tabDraft = new Map();
    return first || null;
  }

  function statePillInfo(inst) {
    const rt = inst.runtime || {};
    const s = rt.state;
    if (s === 'ready') return ['Proxy 已监听', 'pill-ok'];
    if (s === 'starting' || s === 'stopping') return [s === 'starting' ? '启动中' : '停止中', 'pill-warn'];
    if (s === 'faulted' || s === 'error') return ['异常停止', 'pill-danger'];
    if (s === 'stopped' || s === 'closed') return ['已停止', 'pill-neutral'];
    return ['状态未知', 'pill-warn'];
  }

  function renderSidebar() {
    const data = state.bootstrap;
    el('state-root-label').textContent = `状态目录：${data.state_root}`;
    const gp = el('guardian-pill');
    gp.textContent = data.guardian.running ? 'Guardian 守护中' : 'Guardian 未启动';
    gp.className = 'pill ' + (data.guardian.running ? 'pill-ok' : 'pill-warn');
    el('guardian-summary').textContent = `纳管 ${data.instances.length} 个实例 · 最近守护事件 ${data.guardian.events.length} 条`;

    const list = el('instance-list');
    list.innerHTML = '';
    data.instances.forEach((inst) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'inst-item' + (inst.instance_id === state.selectedId ? ' active' : '');
      const [stText, stCls] = statePillInfo(inst);
      const roleLabel = inst.role === 'collection' ? '全推行情' : '业务主通道';
      const routeText = inst.role === 'business' && inst.trade_route
        ? (inst.trade_route.mode === 'qmt_counter' ? '柜台实盘' : '本地仿真')
        : '只读全推';
      btn.innerHTML = `
        <div class="inst-item-top">
          <span>${esc(inst.name)}</span>
          <span class="pill ${stCls}">${esc(stText)}</span>
        </div>
        <div class="inst-item-sub">
          <span>${esc(roleLabel)} · ${esc(routeText)}</span>
          <span class="mono">:${esc(inst.network ? inst.network.port : '')}</span>
        </div>
      `;
      btn.addEventListener('click', () => {
        if (state.selectedId === inst.instance_id) return;
        state.selectedId = inst.instance_id;
        state.snippetsCache = null;
        state.tabDraft = new Map();
        render();
      });
      list.appendChild(btn);
    });
  }

  function renderHeroAndTabs(inst) {
    const hasInst = Boolean(inst);
    el('empty-state').classList.toggle('hidden', hasInst);
    el('instance-detail').classList.toggle('hidden', !hasInst);
    if (!inst) return;

    const rt = inst.runtime || {};
    const [stText, stCls] = statePillInfo(inst);
    el('inst-name').textContent = inst.name;
    const rolePill = el('inst-role-pill');
    rolePill.textContent = inst.role === 'collection' ? '角色：全推行情网关' : '角色：业务交易主通道';
    rolePill.className = 'pill ' + (inst.role === 'collection' ? 'pill-info' : 'pill-ok');

    const sp = el('inst-state-pill');
    sp.textContent = stText + (rt.pid ? ` (PID ${rt.pid})` : '');
    sp.className = 'pill ' + stCls;

    const rp = el('inst-route-pill');
    const running = rt.state === 'ready' || rt.state === 'starting' || rt.state === 'stopping';
    let routeUnconfirmed = false;
    if (inst.role === 'business' && inst.trade_route) {
      rp.classList.remove('hidden');
      const tr = inst.trade_route;
      const swState = tr.switch_state || 'committed';
      const activelySwitching = swState === 'switching' && rt.state === 'starting';
      routeUnconfirmed = swState !== 'committed' && !activelySwitching;
      const isCounter = tr.mode === 'qmt_counter';
      if (activelySwitching) {
        rp.textContent = '路由：正在切换至' + (tr.pending_mode === 'qmt_counter' ? '直连 QMT 柜台' : '本地仿真') + '…';
        rp.className = 'pill pill-info';
      } else if (routeUnconfirmed) {
        rp.textContent = '路由切换未确认（待恢复）';
        rp.className = 'pill pill-danger';
      } else {
        rp.textContent = isCounter ? '路由：直连 QMT 柜台' : '路由：Proxy 本地仿真';
        rp.className = 'pill ' + (isCounter ? 'pill-ok' : 'pill-warn');
      }
    } else {
      rp.classList.add('hidden');
    }

    el('inst-meta-line').textContent = `QMT: ${inst.qmt || '未设置'}  |  模型: ${inst.model || '—'}  |  配对: ${inst.pair}`;
    el('tab-domain-label').textContent = inst.role === 'collection' ? '全推行情范围' : '交易路由与账本';

    const startBtn = el('btn-proxy-start');
    const restartBtn = el('btn-proxy-restart');
    const unknown = !rt.state || rt.state === 'unknown';
    startBtn.disabled = unknown || running || !inst.manifest_ok || routeUnconfirmed;
    restartBtn.disabled = unknown || !inst.manifest_ok || routeUnconfirmed;
    startBtn.title = routeUnconfirmed ? '上次路由切换未确认，请先在「交易路由与账本」重新确认路由后再启动' : '';
    restartBtn.title = routeUnconfirmed ? '上次路由切换未确认，请先在「交易路由与账本」重新确认路由后再启动' : '';
    el('btn-proxy-stop').disabled = !running && !inst.desired_running;
    const removeMenuBtn = el('btn-menu-remove-inst');
    if (removeMenuBtn) {
      removeMenuBtn.disabled = unknown || running;
      removeMenuBtn.title = running ? '请先停止 Proxy 后再移除托管实例' : '仅从管理器列表移除，不删除磁盘配对与账本文件';
    }

    document.querySelectorAll('#tabs-bar .tab-btn').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.tab === state.activeTab);
    });
  }

  function renderRuntimeTab(inst) {
    const rt = inst.runtime || {};
    const handshake = inst.agent_check?.steps?.find((s) => s.key === 'shm_handshaked');
    const activityEntries = Object.entries(inst.recent_activity || {});
    const streamsCount = activityEntries.reduce((acc, [, v]) => acc + Number(v.streams || 0), 0);
    const shmReady = handshake?.ok;
    const proxyReady = rt.state === 'ready';

    const rowsHtml = activityEntries.length
      ? activityEntries.map(([cid, info]) => `
        <tr>
          <td class="mono">${esc(cid)}</td>
          <td>${esc(info.streams || 0)}</td>
          <td class="mono">${esc(info.last_rpc || '—')}</td>
          <td class="mono">${esc(info.last_seen_ms ? chinaTime(info.last_seen_ms) : '—')}</td>
        </tr>`).join('')
      : '<tr><td colspan="4" style="color:var(--text-faint)">本次运行暂无活跃 RPC 或流连接记录</td></tr>';

    const guardianEvents = (state.bootstrap.guardian.events || [])
      .filter((ev) => ev.instance_id === inst.instance_id)
      .slice(0, 6);
    const guardianHtml = guardianEvents.length
      ? guardianEvents.map((ev) => `
        <div class="mono" style="padding:4px 0;border-bottom:1px solid var(--border)">
          [${esc(chinaTime(ev.at_ms))}] ${esc(ev.event)} — ${esc(ev.detail)}
        </div>`).join('')
      : '<div style="color:var(--text-faint)">暂无自动拉起恢复记录</div>';

    const tr = inst.trade_route || {};
    const swState = tr.switch_state || 'committed';
    const routeUnconfirmed = inst.role === 'business' && (swState === 'failed' || (swState === 'switching' && rt.state !== 'starting'));
    const targetRouteLabel = tr.pending_mode === 'qmt_counter' ? '直连 QMT 柜台' : 'Proxy 本地仿真';
    const routeAlertCard = routeUnconfirmed ? `
      <div class="card" style="border:1px solid var(--danger);background:var(--bg-soft)">
        <div class="card-header" style="margin-bottom:6px">
          <div>
            <h3 class="card-title" style="color:var(--danger)">交易路由切换未确认，已阻断启动以保护账户安全</h3>
            <div class="card-subtitle">尝试切换至「${esc(targetRouteLabel)}」时未能确认生效：${esc(tr.switch_error || '进程未就绪或管理器退出')}</div>
          </div>
          <button type="button" id="btn-goto-confirm-route" class="btn btn-primary btn-sm">前往「交易路由与账本」确认路由 &rarr;</button>
        </div>
        <div style="font-size:12px;color:var(--text-muted)">
          为避免在未确认状态下误入实盘柜台或错误账本，Proxy 当前保持停止且守护自动拉起已暂停。请在 Proxy 停止状态下前往「交易路由与账本」重新选择并直接确认当前使用的路由，即可恢复启动。
        </div>
      </div>` : '';

    return `
      ${routeAlertCard}
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">三端链路拓扑</h3>
            <div class="card-subtitle">${esc(rt.detail || '')}</div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            ${inst.guardian_paused ? '<span class="pill pill-danger">连续拉起失败已达上限，守护已暂停</span>' : ''}
            ${inst.trade_route && inst.trade_route.restart_pending
              ? '<span class="pill pill-warn">交易路由配置已更改，重启 Proxy 后生效</span>' : ''}
          </div>
        </div>
        <div class="topology">
          <div class="topo-node ${streamsCount > 0 ? 'ok' : ''}">
            <div class="topo-label">上游策略 / 客户端</div>
            <div class="topo-value">${streamsCount} 条活动流</div>
            <div class="topo-detail">${activityEntries.length} 个已连客户端身份</div>
          </div>
          <div class="topo-arrow">&harr;<br>gRPC · mTLS<br>${esc(inst.network.server)}:${esc(inst.network.port)}</div>
          <div class="topo-node ${proxyReady ? 'ok' : (rt.state === 'faulted' ? 'danger' : '')}">
            <div class="topo-label">QMT Proxy 服务</div>
            <div class="topo-value">${esc(proxyReady ? '运行中' : statePillInfo(inst)[0])}</div>
            <div class="topo-detail">监听 ${esc(rt.endpoint || (inst.network.listen + ':' + inst.network.port))}</div>
          </div>
          <div class="topo-arrow">&harr;<br>SHM 共享内存</div>
          <div class="topo-node ${shmReady ? 'ok' : 'warn'}">
            <div class="topo-label">QMT Agent 脚本</div>
            <div class="topo-value">${esc(handshake?.status_label || '状态未知')}</div>
            <div class="topo-detail">模型 ${esc(inst.model || '未填')}</div>
          </div>
        </div>
      </div>

      <div class="grid-2">
        <div class="card">
          <div class="card-header"><h3 class="card-title">实例运行守护策略</h3></div>
          <div style="display:flex;flex-direction:column;gap:10px">
            <label class="toggle-line">
              <div>
                <div style="font-weight:600">随管理器启动</div>
                <div style="font-size:11px;color:var(--text-muted)">QMT Proxy Manager 打开时自动启动本实例 Proxy</div>
              </div>
              <input type="checkbox" id="chk-start-with-mgr" ${inst.start_with_manager ? 'checked' : ''}>
            </label>
            <label class="toggle-line">
              <div>
                <div style="font-weight:600">崩溃自动拉起守护</div>
                <div style="font-size:11px;color:var(--text-muted)">非人工停止情况下检测到 Proxy 异常退出时指数退避拉起</div>
              </div>
              <input type="checkbox" id="chk-auto-restart" ${inst.auto_restart_guard ? 'checked' : ''}>
            </label>
          </div>
          <div style="margin-top:12px">
            <div class="form-label" style="margin-bottom:4px">近期守护记录</div>
            ${guardianHtml}
          </div>
        </div>

        <div class="card">
          <div class="card-header"><h3 class="card-title">诊断信息</h3></div>
          <div class="kv-list">
            <div class="kv-key">实例 ID</div><div class="kv-val mono">${esc(inst.instance_id)}</div>
            <div class="kv-key">路由标识 (route_id)</div><div class="kv-val mono">${esc(inst.route_id || '—')}</div>
            <div class="kv-key">当前运行代</div><div class="kv-val mono">${esc(rt.generation || '—')}</div>
            <div class="kv-key">私有日志</div><div class="kv-val mono">${esc(rt.log_file || '—')}</div>
            <div class="kv-key">公开状态目录</div><div class="kv-val mono">${esc(rt.public_dir || '—')}</div>
            <div class="kv-key">期望托管状态</div><div class="kv-val">${inst.desired_running ? '应当运行' : '人工停止'}</div>
          </div>
        </div>
      </div>

      <div class="card">
        <div class="card-header"><h3 class="card-title">最近客户端调用</h3></div>
        <table class="data-table">
          <thead><tr><th>客户端 ID</th><th>活动流</th><th>最近接口</th><th>最近活动时间</th></tr></thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>
    `;
  }

  function renderBusinessDomainTab(inst) {
    const tr = inst.trade_route || {};
    const isPaper = tr.mode === 'local_paper';
    const isCounter = tr.mode === 'qmt_counter';
    const switchFailed = tr.switch_state === 'failed'
      || (tr.switch_state === 'switching' && (inst.runtime || {}).state !== 'starting');
    const pb = tr.paper_broker || {};
    const ledger = tr.paper_ledger || {};
    const legacyOnly = Boolean(tr.legacy_paper_only);
    const failedTargetLabel = tr.pending_mode === 'qmt_counter' ? '直连 QMT 柜台' : 'Proxy 本地仿真';
    const failedBanner = switchFailed ? `
      <div style="margin-bottom:12px;padding:10px 12px;border-radius:var(--radius);border:1px solid var(--danger);background:var(--bg-soft);font-size:12px">
        <strong style="color:var(--danger)">上次切换至「${esc(failedTargetLabel)}」未能确认启动：</strong>
        <span>${esc(tr.switch_error || '重启超时或异常')}</span>
        <div style="color:var(--text-muted);margin-top:4px">为防止误入未确认路由，已阻断自动拉起与启动操作；请先点击下方按钮重新确认当前使用的交易路由。</div>
      </div>` : '';

    return `
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">运行时交易路由切换</h3>
            <div class="card-subtitle">切换模式仅改变 Proxy 路由与账本挂载并自动重启 Proxy，无需修改或重新编译 QMT Agent。旧回报游标重连将触发 OUT_OF_RANGE 熔断保护。</div>
          </div>
        </div>
        ${failedBanner}
        <div class="route-cards">
          <div class="route-card ${isPaper ? 'active-paper' : ''}">
            <div>
              <div style="display:flex;justify-content:space-between;align-items:center">
                <strong>Proxy 本地仿真撮合</strong>
                ${isPaper ? '<span class="pill pill-warn">当前生效</span>' : '<span class="pill pill-neutral">未激活</span>'}
              </div>
              <p style="font-size:12px;color:var(--text-muted);margin:6px 0 0">
                拦截所有下单/撤单/查资金接口并在 Proxy 内部由 PaperBroker 撮合，挂载独立账本 <span class="mono">trade_paper.sqlite3</span>；绝不向 QMT 终端发送任何交易 SHM 请求。
              </p>
            </div>
            <div>
              <button type="button" class="btn ${(isPaper && !switchFailed) ? 'btn-ghost' : 'btn-primary'}"
                data-switch-route="local_paper" ${(isPaper && !switchFailed) ? 'disabled' : ''}>
                ${isPaper ? (switchFailed ? '重新确认使用本地仿真' : '当前使用此路由') : '切换为本地仿真并重启'}
              </button>
            </div>
          </div>

          <div class="route-card ${isCounter ? 'active-qmt' : ''}">
            <div>
              <div style="display:flex;justify-content:space-between;align-items:center">
                <strong>直连 QMT 柜台</strong>
                ${isCounter ? '<span class="pill pill-ok">当前生效</span>' : '<span class="pill pill-neutral">未激活</span>'}
              </div>
              <p style="font-size:12px;color:var(--text-muted);margin:6px 0 0">
                委托与持仓/成交查询直连 QMT 终端并启动柜台回报采集线程，挂载独立账本 <span class="mono">trade_qmt.sqlite3</span>（与策略 <span class="mono">enable_execution</span> 互为双重保护）。
              </p>
            </div>
            <div>
              <button type="button" class="btn ${(isCounter && !switchFailed) ? 'btn-ghost' : 'btn-primary'}"
                data-switch-route="qmt_counter" ${((isCounter && !switchFailed) || legacyOnly) ? 'disabled' : ''}>
                ${legacyOnly ? '旧版纯仿真配对不支持' : (isCounter ? (switchFailed ? '重新确认使用柜台直连' : '当前使用此路由') : '切换为柜台直连并重启')}
              </button>
            </div>
          </div>
        </div>
      </div>

      <div class="grid-2">
        <div class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">本地仿真账本与撮合参数</h3>
              <div class="card-subtitle">文件：<span class="mono">${esc(ledger.db || 'trade_paper.sqlite3')}</span> · 代号：<span class="mono">${esc(ledger.generation || '初始未重置')}</span></div>
            </div>
          </div>
          <div class="form-grid">
            <div class="form-row">
              <label class="form-label">初始资金（元）</label>
              <input class="input" id="pb-initial-cash" value="${esc(pb.initial_cash || '1000000')}">
            </div>
            <div class="form-row">
              <label class="form-label">佣金（万分比）</label>
              <input class="input" id="pb-commission" value="${esc(pb.commission_bps || '3')}">
            </div>
            <div class="form-row">
              <label class="form-label">每单最低佣金（元）</label>
              <input class="input" id="pb-min-fee" value="${esc(pb.minimum_fee || '5')}">
            </div>
            <div class="form-row">
              <label class="form-label">卖出印花税（万分比）</label>
              <input class="input" id="pb-sell-tax" value="${esc(pb.sell_tax_bps || '5')}">
            </div>
            <div class="form-row span-2">
              <label class="form-label">T+0 ETF 代码（逗号分隔）</label>
              <input class="input mono" id="pb-t0-etfs" value="${esc((pb.t0_etfs || []).join(', '))}" placeholder="例如 513100.SH, 159941.SZ">
            </div>
          </div>
          <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap">
            <button type="button" id="btn-save-paper" class="btn btn-primary" ${legacyOnly ? 'disabled' : ''}>保存参数</button>
            <button type="button" id="btn-reset-paper" class="btn btn-danger-outline">归档并重置仿真账本…</button>
          </div>
        </div>

        <div class="card">
          <div class="card-header"><h3 class="card-title">账户绑定与柜台账本</h3></div>
          <div class="kv-list">
            <div class="kv-key">绑定标识 (binding_id)</div><div class="kv-val mono">${esc(inst.static_capabilities.binding_id || '—')}</div>
            <div class="kv-key">资金账号 (account_id)</div><div class="kv-val mono">${esc(inst.static_capabilities.account_id || '—')}</div>
            <div class="kv-key">当前挂载账本</div><div class="kv-val mono">${esc(tr.ledger_db || '—')}</div>
            <div class="kv-key">策略写保护提示</div>
            <div class="kv-val">实盘执行权限同时受策略侧 <span class="mono">online.local.json</span> 中的 <span class="mono">enable_execution</span> 控制。</div>
          </div>
        </div>
      </div>
    `;
  }

  function renderCollectionDomainTab(inst) {
    const count = inst.static_capabilities?.collection_symbol_count;
    const scope = !inst.manifest_ok ? '无法核验配对' : count
      ? `旧版配对固定了 ${esc(count)} 个标的。请新建全推配对并重新安装模型，以支持动态订阅。`
      : '沪深股票和 ETF 按订阅分发。证券清单、行情存储和盘后任务由观衡管理器维护。';
    return `<div class="card"><h3 class="card-title">只读全推行情</h3>
      <p>${scope}</p>
      <p>在「QMT Agent 与配对」中安装并核验模型，在「对外接入与证书」中签发全推只读证书。</p>
    </div>`;
  }

  function renderAgentTab(inst) {
    const chk = inst.agent_check || { steps: [] };
    const caps = inst.static_capabilities || {};
    const stepCards = (chk.steps || []).map((s, idx) => `
      <div class="step-box ${s.ok ? 'ok' : ''}">
        <div class="step-box-head">
          <span>${idx + 1}. ${esc(s.label)}</span>
          <span class="pill ${s.ok ? 'pill-ok' : 'pill-warn'}">${esc(s.status_label || (s.ok ? '通过' : '待完成'))}</span>
        </div>
        <div class="step-box-detail">${esc(s.detail)}</div>
      </div>
    `).join('');

    const capTags = [];
    (caps.market_labels || []).forEach((l) => capTags.push(`<span class="pill pill-info">${esc(l)}</span>`));
    (caps.download_periods || []).forEach((p) => capTags.push(`<span class="pill pill-info">自动补数 ${esc(p)}</span>`));
    (caps.trade_operations || []).forEach((op) => capTags.push(`<span class="pill pill-ok">交易 ${esc(op)}</span>`));
    (caps.account_operations || []).forEach((op) => capTags.push(`<span class="pill pill-ok">账户 ${esc(op)}</span>`));
    if (inst.role === 'collection') {
      if (caps.collection_symbol_count) capTags.push(`<span class="pill pill-neutral">旧版固定范围 · ${esc(caps.collection_symbol_count)} 个标的</span>`);
      else if (inst.manifest_ok) capTags.push('<span class="pill pill-info">沪深股票与 ETF · 动态订阅</span>');
    }

    return `
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">QMT Agent 四步核验状态</h3>
            <div class="card-subtitle">切换「本地仿真」与「直连柜台」不改动 Agent 静态代码；仅在更换 QMT 目录、模型名或重新生成配对后需要重新同步。</div>
          </div>
          <button type="button" id="btn-install-agent" class="btn btn-primary">安装 / 更新 QMT Agent</button>
        </div>
        <div class="steps-grid">${stepCards}</div>
        <div class="form-grid" style="margin-top:14px">
          <div class="form-row">
            <label class="form-label">本实例 QMT 安装目录</label>
            <input class="input mono" id="agent-qmt" value="${esc(inst.qmt || '')}" placeholder="例如 C:\\gjzqqmt">
          </div>
          <div class="form-row">
            <label class="form-label">QMT Python 模型名</label>
            <input class="input mono" id="agent-model" value="${esc(inst.model || '')}">
          </div>
        </div>
        <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
          <button type="button" id="btn-save-agent-meta" class="btn btn-secondary">保存目录与模型设置</button>
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">配对固化静态能力矩阵（strategy.py）</h3>
            <div class="card-subtitle">由实例角色在生成配对时冻结写入，不再提供零散勾选。</div>
          </div>
        </div>
        <div class="tags-wrap">${capTags.join('') || '<span class="pill pill-neutral">无能力清单</span>'}</div>
      </div>

      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">配对目录绑定</h3>
            <div class="card-subtitle">升级 Agent 时可在原目录重新生成脚本和 Python SDK，继续使用现有凭据与权限。</div>
          </div>
          <button type="button" id="btn-refresh-agent-pair" class="btn btn-secondary">原地更新配对</button>
        </div>
        <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">
          <input class="input mono" id="attach-pair-path" style="flex:1 1 340px" placeholder="输入已有合法 pair 目录路径进行切换绑定">
          <button type="button" id="btn-attach-pair" class="btn btn-secondary">切换绑定配对目录</button>
        </div>
      </div>
    `;
  }

  function renderNetworkTab(inst) {
    const net = inst.network || {};
    const clients = inst.clients || [];
    const clientRows = clients.map((c) => `
      <tr>
        <td>
          <strong>${esc(c.alias || (c.local ? '本机内置客户端' : '未命名客户端'))}</strong>
          <div class="mono" style="font-size:11px;color:var(--text-faint)">${esc(c.client_id)}</div>
        </td>
        <td>
          ${c.local ? '<span class="pill pill-info">本机内置(固定只读)</span>' : ''}
          ${c.writes_enabled
            ? '<span class="pill pill-warn">可交易(下单/撤单)</span>'
            : '<span class="pill pill-neutral">只读</span>'}
          ${(c.bindings || []).length ? `<span class="pill pill-ok">绑定 ${esc(c.bindings.join(','))}</span>` : '<span class="pill pill-neutral">纯行情</span>'}
          ${c.download ? '<span class="pill pill-info">补数</span>' : ''}
          ${c.revoked ? '<span class="pill pill-danger">已撤销</span>' : ''}
        </td>
        <td class="mono">${esc((c.expires_at || '').slice(0, 10))}</td>
        <td>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            <button type="button" class="btn btn-sm btn-ghost" data-edit-alias="${esc(c.client_id)}" data-cur-alias="${esc(c.alias || '')}">改别名</button>
            ${(!c.local && !c.revoked && inst.role === 'business' && (c.bindings || []).length)
              ? `<button type="button" class="btn btn-sm btn-ghost" data-toggle-writes="${esc(c.client_id)}" data-cur-writes="${c.writes_enabled ? '1' : '0'}">${c.writes_enabled ? '设为只读' : '开启下单'}</button>`
              : ''}
            ${inst.role === 'business' && !c.revoked ? `<button type="button" class="btn btn-sm btn-ghost" data-use-snippet="${esc(c.client_id)}">生成配置</button>` : ''}
            ${(!c.local && !c.revoked) ? `<button type="button" class="btn btn-sm btn-danger-outline" data-revoke-client="${esc(c.client_id)}" data-fp="${esc(c.fingerprint)}">撤销</button>` : ''}
          </div>
        </td>
      </tr>
    `).join('');

    return `
      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">对外监听网络设置</h3>
            <div class="card-subtitle">只修改 gRPC · mTLS 对外暴露地址与端口，改动需重启 Proxy 生效。</div>
          </div>
        </div>
        <div class="form-grid">
          <div class="form-row">
            <label class="form-label">监听地址 (listen)</label>
            <input class="input mono" id="net-listen" value="${esc(net.listen || '127.0.0.1')}">
          </div>
          <div class="form-row">
            <label class="form-label">客户端访问地址 (server)</label>
            <input class="input mono" id="net-server" value="${esc(net.server || 'localhost')}">
          </div>
          <div class="form-row">
            <label class="form-label">监听端口 (port)</label>
            <input class="input mono" id="net-port" value="${esc(net.port || 18443)}">
          </div>
        </div>
        <div style="margin-top:12px;display:flex;gap:8px">
          <button type="button" id="btn-save-net" class="btn btn-secondary">保存网络设置</button>
          <button type="button" id="btn-save-net-restart" class="btn btn-primary">保存并立即重启 Proxy</button>
        </div>
      </div>

      <div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">mTLS 客户端身份与别名授权</h3>
            <div class="card-subtitle">支持为观衡、WT 实盘策略或只读采集器分别签发独立证书并设置易于识别的别名。</div>
          </div>
          <div style="display:flex;gap:8px">
            <button type="button" id="btn-show-audit" class="btn btn-ghost btn-sm">审计日志</button>
            <button type="button" id="btn-issue-client" class="btn btn-primary btn-sm">+ 签发客户端证书</button>
          </div>
        </div>
        <table class="data-table">
          <thead><tr><th>别名 / 客户端 ID</th><th>权限范围</th><th>有效期</th><th>操作</th></tr></thead>
          <tbody>${clientRows}</tbody>
        </table>
      </div>

      ${inst.role === 'business' ? `<div class="card">
        <div class="card-header">
          <div>
            <h3 class="card-title">三类接入端配置片段生成</h3>
            <div class="card-subtitle">同机诊断用配置片段。异机部署请使用 CSR 签发，在观衡管理器激活。</div>
          </div>
          <div style="display:flex;gap:6px">
            <button type="button" class="btn btn-sm ${state.snippetTarget === 'wt_online' ? 'btn-primary' : 'btn-ghost'}" data-snippet-target="wt_online">WT online.local.json</button>
            <button type="button" class="btn btn-sm ${state.snippetTarget === 'guanheng' ? 'btn-primary' : 'btn-ghost'}" data-snippet-target="guanheng">观衡 guanheng.local.json</button>
            <button type="button" class="btn btn-sm ${state.snippetTarget === 'readonly_observer' ? 'btn-primary' : 'btn-ghost'}" data-snippet-target="readonly_observer">只读账户诊断</button>
          </div>
        </div>
        <div id="snippet-note" style="font-size:12px;color:var(--text-muted);margin-bottom:8px"></div>
        <div id="snippet-box" class="code-block">加载配置片段中…</div>
        <div id="snippet-cmd-box" class="code-block hidden" style="margin-top:8px"></div>
        <div style="margin-top:8px">
          <button type="button" id="btn-copy-snippet" class="btn btn-secondary btn-sm">复制配置片段</button>
        </div>
      </div>` : ''}
    `;
  }

  function render({ skipTab = false } = {}) {
    if (!state.connected || !state.bootstrap) return;
    applyTheme(state.bootstrap.preferences.theme);
    renderSidebar();
    const inst = currentInstance();
    renderHeroAndTabs(inst);
    if (!inst || skipTab) return;

    const container = el('tab-content');
    if (state.activeTab === 'runtime') {
      container.innerHTML = renderRuntimeTab(inst);
      bindRuntimeTabEvents(inst);
    } else if (state.activeTab === 'domain') {
      container.innerHTML = inst.role === 'collection' ? renderCollectionDomainTab(inst) : renderBusinessDomainTab(inst);
      if (inst.role === 'business') bindBusinessTabEvents(inst);
    } else if (state.activeTab === 'agent') {
      container.innerHTML = renderAgentTab(inst);
      bindAgentTabEvents(inst);
    } else if (state.activeTab === 'network') {
      container.innerHTML = renderNetworkTab(inst);
      bindNetworkTabEvents(inst);
      if (inst.role === 'business') loadSnippets(inst);
    }
    for (const [id, value] of state.tabDraft) {
      const input = el(id);
      if (input && container.contains(input)) input.value = value;
    }
  }

  async function refreshBootstrap({ background = false } = {}) {
    if (state.exited || (background && state.refreshing)) return;
    const revision = ++state.revision;
    state.refreshing = revision;
    let data;
    try {
      data = await api('/api/bootstrap');
      if (revision !== state.revision) return;
      if (data.schema !== 'qmt.manager-ui.v1' || !Array.isArray(data.instances) || !data.guardian || !data.preferences) {
        throw new Error('管理服务返回的状态无效。');
      }
    } catch (err) {
      if (revision !== state.revision) return;
      setConnected(false, err.message);
      if (!background) throw err;
      return;
    } finally {
      if (state.refreshing === revision) state.refreshing = 0;
    }
    const previous = currentInstance();
    const sameInstance = previous && data.instances.some(inst => inst.instance_id === previous.instance_id && inst.role === previous.role);
    const heroOpen = !el('hero-menu-dropdown').classList.contains('hidden');
    const modalOpen = !el('modal-backdrop').classList.contains('hidden');
    const skipTab = state.connected && background && sameInstance && (isEditingTab() || heroOpen || modalOpen);
    if (!sameInstance) state.tabDraft = new Map();
    state.bootstrap = data;
    state.lastRefresh = Date.now();
    setConnected(true);
    try { render({ skipTab }); }
    catch (err) { toast('页面更新失败：' + err.message, true); }
  }

  function applyActionResult(res) {
    if (!res || typeof res !== 'object') return;
    if (res.bootstrap) {
      state.bootstrap = res.bootstrap;
      render();
      return;
    }
    if (!state.bootstrap) return;
    if (res.preferences && typeof res.preferences === 'object') {
      state.bootstrap.preferences = Object.assign({}, state.bootstrap.preferences || {}, res.preferences);
    }
    if (res.removed) {
      state.bootstrap.instances = (state.bootstrap.instances || []).filter((i) => i.instance_id !== res.removed);
      if (state.selectedId === res.removed) state.selectedId = null;
    }
    const nextInst = (res.instance && res.instance.instance_id)
      ? res.instance
      : (res.instance_id && res.role ? res : null);
    if (nextInst) {
      const list = state.bootstrap.instances || [];
      const idx = list.findIndex((i) => i.instance_id === nextInst.instance_id);
      if (idx >= 0) {
        const prev = list[idx];
        const merged = Object.assign({}, prev, nextInst);
        if (nextInst.trade_route) {
          merged.trade_route = Object.assign({}, prev.trade_route || {}, nextInst.trade_route);
        }
        list[idx] = merged;
      } else {
        list.push(nextInst);
      }
      state.bootstrap.instances = list;
    }
    render();
  }

  async function runAction(promise, okMessage, savedFields = []) {
    const draft = state.tabDraft;
    const saved = savedFields.map(id => [id, draft.get(id)]);
    let res;
    try {
      res = await promise;
    } catch (err) {
      toast(err.message, true);
      return;
    }
    if (draft === state.tabDraft) {
      for (const [id, value] of saved) {
        if (draft.get(id) === value) draft.delete(id);
      }
    }
    try { applyActionResult(res); }
    catch (err) { toast('页面更新失败：' + err.message, true); }
    const warnText = res && Array.isArray(res.warnings) && res.warnings.length
      ? res.warnings.join('；')
      : (res && res.sync_warning ? res.sync_warning : '');
    if (warnText) {
      toast(warnText, true);
    } else if (okMessage) {
      toast(okMessage);
    }
    try {
      await refreshBootstrap();
    } catch (refreshErr) {
      toast('操作已生效，但刷新状态失败：' + refreshErr.message, true);
    }
    return res;
  }

  function openModal(title, bodyHtml, footerButtons) {
    el('modal-title').textContent = title;
    el('modal-body').innerHTML = bodyHtml;
    const footer = el('modal-footer');
    footer.innerHTML = '';
    footerButtons.forEach((btnDef) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = btnDef.className || 'btn';
      b.textContent = btnDef.label;
      b.addEventListener('click', btnDef.onClick);
      footer.appendChild(b);
    });
    el('modal-backdrop').classList.remove('hidden');
  }

  function closeModal() {
    el('modal-backdrop').classList.add('hidden');
  }

  function bindRuntimeTabEvents(inst) {
    const gotoBtn = el('btn-goto-confirm-route');
    if (gotoBtn) {
      gotoBtn.addEventListener('click', () => {
        state.activeTab = 'domain';
        state.tabDraft = new Map();
        render();
      });
    }
    el('chk-start-with-mgr').addEventListener('change', (e) => {
      runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/update`, {
        method: 'POST', body: { start_with_manager: e.target.checked },
      }), '已更新随管理器启动设置');
    });
    el('chk-auto-restart').addEventListener('change', (e) => {
      runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/update`, {
        method: 'POST', body: { auto_restart_guard: e.target.checked },
      }), '已更新崩溃自动拉起守护');
    });
  }

  function collectPaperFields() {
    return {
      initial_cash: el('pb-initial-cash').value.trim(),
      commission_bps: el('pb-commission').value.trim(),
      minimum_fee: el('pb-min-fee').value.trim(),
      sell_tax_bps: el('pb-sell-tax').value.trim(),
      t0_etfs: el('pb-t0-etfs').value.split(/[,，]/).map((s) => s.trim().toUpperCase()).filter(Boolean),
    };
  }
  const paperFields = ['pb-initial-cash', 'pb-commission', 'pb-min-fee', 'pb-sell-tax', 'pb-t0-etfs'];

  function bindBusinessTabEvents(inst) {
    document.querySelectorAll('[data-switch-route]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const target = btn.dataset.switchRoute;
        const label = target === 'qmt_counter' ? '直连 QMT 柜台' : 'Proxy 本地仿真撮合';
        openModal(`确认切换为「${label}」`, `
          <p>切换后系统将：</p>
          <ul>
            <li>将路由配置文件更新为 <span class="mono">${esc(target)}</span>；</li>
            <li>自动平滑重启本实例 Proxy 并挂载独立 SQLite 账本（<span class="mono">${target === 'qmt_counter' ? 'trade_qmt.sqlite3' : 'trade_paper.sqlite3'}</span>）；</li>
            <li>旧运行游标自动触发 <span class="mono">OUT_OF_RANGE</span> 熔断保护，避免策略混淆仿真与实盘状态。</li>
          </ul>
        `, [
          { label: '取消', className: 'btn btn-ghost', onClick: closeModal },
          {
            label: '确认切换并重启', className: 'btn btn-primary',
            onClick: async () => {
              closeModal();
              await runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/trade-route`, {
                method: 'POST', body: { mode: target, paper_broker: collectPaperFields() },
              }), `已切换至${label}`, paperFields);
            },
          },
        ]);
      });
    });

    el('btn-save-paper').addEventListener('click', () => {
      runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/paper-broker`, {
        method: 'POST', body: collectPaperFields(),
      }), '本地仿真参数已保存', paperFields);
    });

    el('btn-reset-paper').addEventListener('click', () => {
      const ledger = (inst.trade_route && inst.trade_route.paper_ledger) || {};
      const params = collectPaperFields();
      openModal('归档并重置仿真账本', `
        <p>重置操作要求本实例 Proxy 处于停止状态。当前仿真账本（代号 <span class="mono">${esc(ledger.generation || '初始')}</span>）将完整备份至 <span class="mono">.manager/</span> 归档文件，随后以当前初始资金 <span class="mono">${esc(params.initial_cash)}</span> 元重置。</p>
      `, [
        { label: '取消', className: 'btn btn-ghost', onClick: closeModal },
        {
          label: '确认归档并重置', className: 'btn btn-danger-outline',
          onClick: async () => {
            closeModal();
            await runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/paper-ledger/reset`, {
              method: 'POST', body: { paper_broker: params, expected_generation: ledger.generation || '' },
            }), '仿真账本已归档并重置', paperFields);
          },
        },
      ]);
    });
  }

  function bindAgentTabEvents(inst) {
    el('btn-save-agent-meta').addEventListener('click', () => {
      runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/update`, {
        method: 'POST',
        body: { qmt: el('agent-qmt').value.trim(), model: el('agent-model').value.trim() },
      }), 'QMT 目录与模型设置已保存', ['agent-qmt', 'agent-model']);
    });
    el('btn-install-agent').addEventListener('click', async () => {
      try {
        await api(`/api/instances/${encodeURIComponent(inst.instance_id)}/update`, {
          method: 'POST',
          body: { qmt: el('agent-qmt').value.trim(), model: el('agent-model').value.trim() },
        });
      } catch (err) { toast(err.message, true); return; }
      await runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/agent/install`, {
        method: 'POST', body: {},
      }), 'QMT Agent 脚本已安装并核验');
    });
    el('btn-refresh-agent-pair').addEventListener('click', () => {
      openModal('原地更新配对', `
        <p>请先停止本实例的 Proxy，在 QMT 中停止同名模型并关闭编辑器。</p>
        <p>管理器将备份旧文件，再用当前版本更新配对目录里的 Agent 脚本和 Python SDK。</p>
        <p>完成后点击「安装 / 更新 QMT Agent」，再启动 Proxy 并在 QMT 中运行模型。</p>
      `, [
        { label: '取消', className: 'btn btn-ghost', onClick: closeModal },
        { label: '确认更新', className: 'btn btn-primary', onClick: async (event) => {
          event.currentTarget.disabled = true;
          const res = await runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/agent/refresh-pair`, {
            method: 'POST', body: {},
          }));
          closeModal();
          if (res) toast(res.updated ? '配对已更新，请安装新版 QMT Agent' : '配对已是当前版本');
        } },
      ]);
    });
    el('btn-attach-pair').addEventListener('click', () => {
      const p = el('attach-pair-path').value.trim();
      if (!p) { toast('请输入要绑定的 pair 目录路径', true); return; }
      runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/attach-pair`, {
        method: 'POST', body: { pair: p },
      }), '已切换绑定的配对目录', ['attach-pair-path']);
    });
  }

  async function loadSnippets(inst) {
    const box = el('snippet-box');
    const isCurrent = () => state.connected && state.selectedId === inst.instance_id && state.activeTab === 'network' && el('snippet-box') === box;
    try {
      const q = state.snippetClientId ? `?client_id=${encodeURIComponent(state.snippetClientId)}` : '';
      const data = await api(`/api/instances/${encodeURIComponent(inst.instance_id)}/snippets${q}`);
      if (!isCurrent()) return;
      state.snippetsCache = data;
      const note = el('snippet-note');
      const cmdBox = el('snippet-cmd-box');
      if (box) box.textContent = data[state.snippetTarget] || '';
      if (note) {
        if (state.snippetTarget === 'wt_online') {
          note.textContent = `当前匹配客户端：${data.client_alias || data.client_id || '默认'}（${data.client_writes_enabled ? '可下单写权限' : '只读权限，实盘下单前需开启证书写权限与 enable_execution'}）`;
        } else {
          note.textContent = `安全隔离：已自动筛选只读证书（${data.readonly_client_alias || data.readonly_client_id || '无可用只读证书'}），观衡与采集器绝不使用可交易证书。`;
        }
      }
      if (cmdBox) {
        if (state.snippetTarget === 'readonly_observer' && data.readonly_observer_cmd) {
          cmdBox.classList.remove('hidden');
          cmdBox.textContent = '启动命令：' + data.readonly_observer_cmd;
        } else {
          cmdBox.classList.add('hidden');
          cmdBox.textContent = '';
        }
      }
    } catch (err) {
      if (box && isCurrent()) box.textContent = '配置片段生成失败：' + err.message;
    }
  }

  function bindNetworkTabEvents(inst) {
    const saveNet = (restart) => {
      runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/network`, {
        method: 'POST',
        body: {
          listen: el('net-listen').value.trim(),
          server: el('net-server').value.trim(),
          port: Number(el('net-port').value.trim()),
          expected_revision: inst.network_revision,
          restart,
        },
      }), restart ? '网络设置已保存并重启 Proxy' : '网络设置已保存', ['net-listen', 'net-server', 'net-port']);
    };
    el('btn-save-net').addEventListener('click', () => saveNet(false));
    el('btn-save-net-restart').addEventListener('click', () => saveNet(true));

    el('btn-issue-client').addEventListener('click', () => {
      openModal('签发新客户端证书', `
        <div class="form-grid">
          <div class="form-row span-2">
            <label class="form-label">客户端别名（例如：观衡实盘服务、WT主策略）</label>
            <input class="input" id="iss-alias" placeholder="例如：WT 策略进程 A">
          </div>
          <div class="form-row span-2">
            <label class="form-label" for="iss-csr">粘贴观衡管理器生成的 CSR（仅公钥请求）</label>
            <textarea class="input mono" id="iss-csr" rows="5" placeholder="-----BEGIN CERTIFICATE REQUEST-----"></textarea>
            <label class="toggle-line"><span>同机快捷接入，在本机生成独立凭据</span>
              <input type="checkbox" id="iss-local"></label>
          </div>
          <div class="form-row span-2">
            <label class="toggle-line">
              <span>允许历史行情按需下载（PrepareHistory）</span>
              <input type="checkbox" id="iss-download" checked>
            </label>
          </div>
          ${inst.role === 'business' ? `
          <div class="form-row span-2">
            <label class="toggle-line">
              <div>
                <div style="font-weight:600">允许下单与撤单（可交易证书，默认关闭）</div>
                <div style="font-size:11px;color:var(--text-muted)">仅 WT 实盘/仿真策略需要勾选；观衡与只读账户诊断应保持关闭</div>
              </div>
              <input type="checkbox" id="iss-writes">
            </label>
          </div>` : ''}
        </div>
      `, [
        { label: '取消', className: 'btn btn-ghost', onClick: closeModal },
        {
          label: '立即签发', className: 'btn btn-primary',
          onClick: async () => {
            const alias = el('iss-alias').value.trim();
            const csr = el('iss-csr').value.trim();
            const local = el('iss-local').checked;
            if (local === Boolean(csr)) {
              toast('请粘贴 CSR，或单独勾选同机快捷接入', true);
              return;
            }
            const download = el('iss-download').checked;
            const writesEnabled = el('iss-writes') ? el('iss-writes').checked : false;
            closeModal();
            const res = await runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/clients/issue`, {
              method: 'POST',
              body: { alias, csr, download, writes_enabled: writesEnabled },
            }), '客户端证书已签发');
            if (!res?.client_id) return;
            state.snippetClientId = res.client_id;
            const materials = local
              ? `<p>仅限同机导入，请在观衡管理器中填写凭据目录。</p><div class="code-block">${esc(res.bundle_dir)}</div>`
              : `<label class="form-label">客户端证书</label><textarea class="input mono" rows="5" readonly>${esc(res.certificate)}</textarea>
                 <label class="form-label">CA 公钥证书</label><textarea class="input mono" rows="5" readonly>${esc(res.ca)}</textarea>`;
            openModal('签发完成', `<p>客户端访问地址为 ${esc(res.server)}，端口为 ${esc(res.port)}。请通过独立渠道核对 CA 的 SHA-256 指纹。</p>
              <div class="code-block">${esc(res.ca_sha256)}</div>${materials}`,
              [{label: '关闭', className: 'btn btn-primary', onClick: closeModal}]);
          },
        },
      ]);
    });

    el('btn-show-audit').addEventListener('click', () => {
      const rows = (inst.client_audit || []).map((a) => `
        <tr><td class="mono">${esc(a.at.slice(0, 19))}</td><td>${esc(a.action)}</td><td class="mono">${esc(a.client_id)}</td><td>${esc(a.actor)}</td></tr>
      `).join('') || '<tr><td colspan="4">暂无授权审计记录</td></tr>';
      openModal('客户端证书审计日志', `
        <table class="data-table">
          <thead><tr><th>时间 (UTC)</th><th>动作</th><th>客户端 ID</th><th>操作人</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      `, [{ label: '关闭', className: 'btn btn-primary', onClick: closeModal }]);
    });

    document.querySelectorAll('[data-edit-alias]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const cid = btn.dataset.editAlias;
        const cur = btn.dataset.curAlias || '';
        openModal('编辑客户端别名', `
          <div class="form-row">
            <label class="form-label">客户端 ID: <span class="mono">${esc(cid)}</span></label>
            <input class="input" id="alias-input" value="${esc(cur)}">
          </div>
        `, [
          { label: '取消', className: 'btn btn-ghost', onClick: closeModal },
          {
            label: '保存别名', className: 'btn btn-primary',
            onClick: async () => {
              const alias = el('alias-input').value.trim();
              closeModal();
              await runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/clients/alias`, {
                method: 'POST', body: { client_id: cid, alias },
              }), '客户端别名已更新');
            },
          },
        ]);
      });
    });

    document.querySelectorAll('[data-toggle-writes]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const cid = btn.dataset.toggleWrites;
        const enable = btn.dataset.curWrites !== '1';
        runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/clients/writes`, {
          method: 'POST', body: { client_id: cid, writes_enabled: enable },
        }), enable ? '已开启该证书下单写权限（实时生效）' : '已收回下单权限，该证书恢复只读');
      });
    });

    document.querySelectorAll('[data-use-snippet]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.snippetClientId = btn.dataset.useSnippet;
        loadSnippets(inst);
        toast('已按所选客户端凭据更新配置片段');
      });
    });

    document.querySelectorAll('[data-revoke-client]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const cid = btn.dataset.revokeClient;
        const fp = btn.dataset.fp;
        openModal('撤销客户端证书', `<p>撤销后客户端 <span class="mono">${esc(cid)}</span> 将立即被 Proxy 拒绝握手，确认继续？</p>`, [
          { label: '取消', className: 'btn btn-ghost', onClick: closeModal },
          {
            label: '确认撤销', className: 'btn btn-danger-outline',
            onClick: async () => {
              closeModal();
              await runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/clients/revoke`, {
                method: 'POST', body: { client_id: cid, fingerprint: fp },
              }), '客户端证书已撤销');
            },
          },
        ]);
      });
    });

    document.querySelectorAll('[data-snippet-target]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.snippetTarget = btn.dataset.snippetTarget;
        render();
      });
    });

    el('btn-copy-snippet')?.addEventListener('click', async () => {
      const txt = el('snippet-box').textContent;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(txt);
        toast('配置片段已复制到剪贴板');
      } else {
        toast('请手动选中文本框复制配置片段');
      }
    });
  }

  function openNewInstanceWizard() {
    const prefs = (state.bootstrap && state.bootstrap.preferences) || {};
    const existing = (state.bootstrap && state.bootstrap.instances) || [];
    const usedPorts = new Set(existing.map((i) => Number(i.network && i.network.port)).filter((n) => n > 0));
    let nextPort = 18443;
    while (usedPorts.has(nextPort)) nextPort += 1;
    const usedModels = new Set(existing.map((i) => String(i.model || '').toLowerCase()));
    let defaultModel = 'WT_QMT_PROXY';
    let midx = 2;
    while (usedModels.has(defaultModel.toLowerCase())) {
      defaultModel = `WT_QMT_PROXY_${midx}`;
      midx += 1;
    }
    let step = 1;
    const draft = {
      role: 'business',
      name: '国金实盘主通道',
      qmt: prefs.default_qmt_dir || 'C:\\gjzqqmt',
      model: defaultModel,
      port: String(nextPort),
      listen: '127.0.0.1',
      server: 'localhost',
      account_id: '',
      binding_id: 'gjzq-live',
      environment: 'live',
      initial_route: 'local_paper',
    };

    function renderWizard() {
      if (step === 1) {
        openModal('新建托管实例 — 第 1 / 2 步：角色与 QMT 路径', `
          <div class="form-grid">
            <div class="form-row span-2">
              <label class="form-label">实例角色（决定 Agent 静态能力与标签页形态）</label>
              <select class="select" id="wiz-role">
                <option value="business" ${draft.role === 'business' ? 'selected' : ''}>业务交易主通道（行情+历史+账户+下单，支持本地仿真/柜台路由切换）</option>
                <option value="collection" ${draft.role === 'collection' ? 'selected' : ''}>全推行情网关（只读沪深股票与 ETF 行情）</option>
              </select>
            </div>
            <div class="form-row">
              <label class="form-label">实例显示名称</label>
              <input class="input" id="wiz-name" value="${esc(draft.name)}">
            </div>
            <div class="form-row">
              <label class="form-label">对外监听端口</label>
              <input class="input mono" id="wiz-port" value="${esc(draft.port)}">
            </div>
            <div class="form-row span-2">
              <label class="form-label">本机 QMT 安装目录（请核对实际路径）</label>
              <input class="input mono" id="wiz-qmt" value="${esc(draft.qmt)}">
              <div class="card-subtitle">生成配对时只读取 QMT 的 SDK 信息。请先在 QMT 创建、保存并编译同名模型，再到「QMT Agent 与配对」手动安装。</div>
            </div>
            <div class="form-row">
              <label class="form-label">QMT Python 模型名</label>
              <input class="input mono" id="wiz-model" value="${esc(draft.model)}">
            </div>
            <div class="form-row">
              <label class="form-label">监听 IP</label>
              <input class="input mono" id="wiz-listen" value="${esc(draft.listen)}">
            </div>
            <div class="form-row span-2">
              <label class="form-label" for="wiz-server">客户端实际访问的 DNS 名称或 IP</label>
              <input class="input mono" id="wiz-server" value="${esc(draft.server)}">
            </div>
          </div>
        `, [
          { label: '取消', className: 'btn btn-ghost', onClick: closeModal },
          {
            label: '下一步：确认网关参数', className: 'btn btn-primary',
            onClick: () => {
              draft.role = el('wiz-role').value;
              draft.name = el('wiz-name').value.trim();
              draft.port = el('wiz-port').value.trim();
              draft.qmt = el('wiz-qmt').value.trim();
              if (!draft.qmt) {
                toast('请填写本机 QMT 安装目录', true);
                return;
              }
              draft.model = el('wiz-model').value.trim();
              draft.listen = el('wiz-listen').value.trim();
              draft.server = el('wiz-server').value.trim();
              step = 2;
              renderWizard();
            },
          },
        ]);
        el('wiz-role').addEventListener('change', () => {
          const full = el('wiz-role').value === 'collection';
          const name = el('wiz-name');
          if (['国金实盘主通道', '全推行情网关'].includes(name.value)) name.value = full ? '全推行情网关' : '国金实盘主通道';
          const model = el('wiz-model');
          if (model.value === defaultModel || /^WT_QMT_COLLECTION(_[0-9]+)?$/.test(model.value)) {
            let next = 'WT_QMT_COLLECTION';
            for (let idx = 2; usedModels.has(next.toLowerCase()); idx += 1) next = 'WT_QMT_COLLECTION_' + idx;
            model.value = full ? next : defaultModel;
          }
          let port = 18444;
          while (usedPorts.has(port)) port += 1;
          const input = el('wiz-port');
          if ([port, nextPort].includes(Number(input.value))) input.value = String(full ? port : nextPort);
        });
      } else if (draft.role === 'business') {
        openModal('新建托管实例 — 第 2 / 2 步：业务账户与初始路由', `
          <div class="form-grid">
            <div class="form-row">
              <label class="form-label">策略路由 ID (binding_id)</label>
              <input class="input mono" id="wiz-binding" value="${esc(draft.binding_id)}">
            </div>
            <div class="form-row">
              <label class="form-label">QMT 资金账号 (account_id)</label>
              <input class="input mono" id="wiz-account" value="${esc(draft.account_id)}" placeholder="000000">
              <div class="card-subtitle">000000 仅为示例。请填写本机 QMT 的资金账号，换账号需重新生成配对。</div>
            </div>
            <div class="form-row span-2">
              <label class="form-label">初始交易路由（创建后可在「交易路由与账本」随时切换，无需改 Agent）</label>
              <select class="select" id="wiz-route">
                <option value="local_paper" ${draft.initial_route === 'local_paper' ? 'selected' : ''}>Proxy 本地仿真撮合（推荐先安全验证策略）</option>
                <option value="qmt_counter" ${draft.initial_route === 'qmt_counter' ? 'selected' : ''}>直连 QMT 柜台</option>
              </select>
            </div>
          </div>
        `, [
          { label: '上一步', className: 'btn btn-ghost', onClick: () => { step = 1; renderWizard(); } },
          {
            label: '生成配对并纳管', className: 'btn btn-primary',
            onClick: async () => {
              draft.binding_id = el('wiz-binding').value.trim();
              draft.account_id = el('wiz-account').value.trim();
              if (!draft.account_id || draft.account_id === '000000') {
                toast('请填写本机 QMT 的资金账号，不能使用示例值 000000', true);
                el('wiz-account').focus();
                return;
              }
              draft.initial_route = el('wiz-route').value;
              closeModal();
              const created = await runAction(api('/api/instances', { method: 'POST', body: draft }), '已创建并纳管新业务实例');
              if (created && created.instance_id) state.selectedId = created.instance_id;
              render();
            },
          },
        ]);
      } else {
        openModal('新建托管实例 — 第 2 / 2 步：确认全推网关', `
          <p>${esc(draft.name)} · ${esc(draft.model)} · 端口 ${esc(draft.port)}</p>
          <p>此网关只提供沪深股票与 ETF 的动态行情订阅和历史查询，无账户及交易权限。请在观衡管理器维护证券清单。</p>
        `, [
          { label: '上一步', className: 'btn btn-ghost', onClick: () => { step = 1; renderWizard(); } },
          {
            label: '生成全推配对并纳管', className: 'btn btn-primary',
            onClick: async () => {
              closeModal();
              const created = await runAction(api('/api/instances', { method: 'POST', body: draft }), '已创建并纳管全推行情实例');
              if (created && created.instance_id) state.selectedId = created.instance_id;
              render();
            },
          },
        ]);
      }
    }
    renderWizard();
  }

  function openGlobalSettingsModal() {
    const prefs = (state.bootstrap && state.bootstrap.preferences) || {};
    openModal('管理器全局设置与配置导入导出', `
      <div class="form-grid">
        <div class="form-row span-2">
          <label class="toggle-line">
            <span>Windows 登录时自动后台启动管理器（托盘静默运行）</span>
            <input type="checkbox" id="pref-autostart" ${prefs.manager_autostart ? 'checked' : ''}>
          </label>
        </div>
        <div class="form-row span-2">
          <label class="form-label">默认 QMT 目录模板</label>
          <input class="input mono" id="pref-qmt" value="${esc(prefs.default_qmt_dir || '')}">
        </div>
        <div class="form-row span-2" style="font-size:12px;color:var(--text-muted)">
          关闭浏览器窗口后，管理器默认最小化至系统托盘继续守护；如需彻底退出管理器，请使用顶部或托盘菜单中的「退出管理器」。
        </div>
        <div class="form-row span-2">
          <label class="form-label">多实例脱敏配置 JSON（导入或导出查看，不含私钥和账户密码）</label>
          <textarea class="textarea" id="pref-bundle-json" placeholder="点击「导出当前配置」或在此粘贴 JSON 进行导入…"></textarea>
        </div>
      </div>
    `, [
      {
        label: '导出当前配置', className: 'btn btn-ghost',
        onClick: async () => {
          let bundle;
          try { bundle = await api('/api/config/export'); }
          catch (err) { toast(err.message, true); return; }
          el('pref-bundle-json').value = JSON.stringify(bundle, null, 2);
          toast('已生成多实例脱敏配置 JSON');
        },
      },
      {
        label: '导入并应用配置', className: 'btn btn-secondary',
        onClick: async () => {
          const raw = el('pref-bundle-json').value.trim();
          if (!raw) { toast('请先粘贴配置 JSON', true); return; }
          const res = await runAction(api('/api/config/import', { method: 'POST', body: { raw } }));
          if (res) {
            const u = (res.updated || []).length;
            const r = (res.registered || []).length;
            const p = (res.unpaired_templates || []).length;
            if (u === 0 && r === 0 && p > 0) {
              toast(`已读取 ${p} 条模板配置，但本机无匹配配对目录，请先用「新建实例」生成配对`, true);
            } else {
              toast(`导入完成：更新 ${u} 个，新认领 ${r} 个${p ? `，另有 ${p} 个未找到配对目录` : ''}`);
            }
          }
        },
      },
      {
        label: '保存偏好设置', className: 'btn btn-primary',
        onClick: async () => {
          const patch = {
            default_qmt_dir: el('pref-qmt').value.trim(),
            manager_autostart: el('pref-autostart').checked,
          };
          closeModal();
          await runAction(api('/api/preferences', { method: 'POST', body: patch }), '全局偏好设置已保存');
        },
      },
    ]);
  }

  function wireStaticEvents() {
    el('modal-close').addEventListener('click', closeModal);
    el('modal-backdrop').addEventListener('click', (e) => { if (e.target === el('modal-backdrop')) closeModal(); });
    const rememberDraft = (e) => {
      const input = e.target;
      if (input?.id && /^(INPUT|TEXTAREA|SELECT)$/.test(input.tagName) && input.type !== 'checkbox') {
        state.tabDraft.set(input.id, input.value);
      }
    };
    el('tab-content').addEventListener('input', rememberDraft);
    el('tab-content').addEventListener('change', rememberDraft);

    const reconnect = async () => {
      try {
        await refreshBootstrap();
        if (state.connected) toast('已刷新实时状态');
      } catch (err) { toast(err.message, true); }
    };
    el('btn-refresh').addEventListener('click', reconnect);
    el('btn-reconnect').addEventListener('click', reconnect);
    el('btn-new-instance').addEventListener('click', openNewInstanceWizard);
    el('btn-empty-create').addEventListener('click', openNewInstanceWizard);
    el('btn-global-settings').addEventListener('click', openGlobalSettingsModal);

    el('btn-shutdown').addEventListener('click', () => {
      openModal('退出 QMT Proxy 管理器', '<p>确定停止所有受管 Proxy 并退出管理器？业务和全推连接将断开。QMT 终端及其中的模型会继续运行。</p>', [
        { label: '取消', className: 'btn btn-ghost', onClick: closeModal },
        {
          label: '确定', className: 'btn btn-danger-outline',
          onClick: async () => {
            closeModal();
            try {
              await api('/api/system/shutdown', { method: 'POST', body: {} });
              showExit();
            } catch (err) { toast(err.message, true); }
          },
        },
      ]);
    });

    document.querySelectorAll('[data-theme-choice]').forEach((btn) => {
      btn.addEventListener('click', () => {
        runAction(api('/api/preferences', { method: 'POST', body: { theme: btn.dataset.themeChoice } }));
      });
    });

    document.querySelectorAll('#tabs-bar .tab-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (state.activeTab === btn.dataset.tab) return;
        state.activeTab = btn.dataset.tab;
        state.tabDraft = new Map();
        render();
      });
    });

    el('btn-proxy-start').addEventListener('click', () => {
      const inst = currentInstance();
      if (inst) runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/start`, { method: 'POST', body: {} }), 'Proxy 已启动');
    });
    el('btn-proxy-restart').addEventListener('click', () => {
      const inst = currentInstance();
      if (inst) runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/restart`, { method: 'POST', body: {} }), 'Proxy 已重启');
    });
    el('btn-proxy-stop').addEventListener('click', () => {
      const inst = currentInstance();
      if (inst) runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/stop`, { method: 'POST', body: { wait: true } }), 'Proxy 已停止');
    });

    const closeHeroMenu = () => {
      const menu = el('hero-menu-dropdown');
      const btn = el('btn-hero-menu');
      if (menu) menu.classList.add('hidden');
      if (btn) btn.setAttribute('aria-expanded', 'false');
    };

    el('btn-hero-menu').addEventListener('click', (e) => {
      e.stopPropagation();
      const menu = el('hero-menu-dropdown');
      const nextHidden = !menu.classList.contains('hidden');
      menu.classList.toggle('hidden', nextHidden);
      el('btn-hero-menu').setAttribute('aria-expanded', String(!nextHidden));
    });

    document.addEventListener('click', (e) => {
      const wrap = el('btn-hero-menu') && el('btn-hero-menu').closest('.hero-menu-wrap');
      if (wrap && !wrap.contains(e.target)) closeHeroMenu();
    });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeHeroMenu(); });

    el('btn-menu-rename-inst').addEventListener('click', () => {
      closeHeroMenu();
      const inst = currentInstance();
      if (!inst) return;
      openModal('修改实例显示名称', `
        <div class="form-row">
          <label class="form-label">新实例名称</label>
          <input class="input" id="rename-inst-input" value="${esc(inst.name)}">
        </div>
      `, [
        { label: '取消', className: 'btn btn-ghost', onClick: closeModal },
        {
          label: '保存名称', className: 'btn btn-primary',
          onClick: async () => {
            const name = el('rename-inst-input').value.trim();
            if (!name) { toast('实例名称不能为空', true); return; }
            closeModal();
            await runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/update`, {
              method: 'POST', body: { name },
            }), '实例名称已更新');
          },
        },
      ]);
    });

    el('btn-menu-remove-inst').addEventListener('click', () => {
      closeHeroMenu();
      const inst = currentInstance();
      if (!inst) return;
      openModal('移除托管实例', `<p>确定将实例 <strong>${esc(inst.name)}</strong> 从管理器清单移除吗？（硬盘上的配对目录与账本文件不会删除）</p>`, [
        { label: '取消', className: 'btn btn-ghost', onClick: closeModal },
        {
          label: '确认移除', className: 'btn btn-danger-outline',
          onClick: async () => {
            closeModal();
            await runAction(api(`/api/instances/${encodeURIComponent(inst.instance_id)}/delete`, {
              method: 'POST', body: {},
            }), '实例已移除');
          },
        },
      ]);
    });
  }

  // 让后台窗口也能收到前台窗口已确认的退出事件。断网不会触发此消息。
  const exitChannel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('qmt.manager.exit') : null;
  if (exitChannel) exitChannel.onmessage = event => {
    if (event.data === 'stopped') showExit(false);
  };

  function showExit(notify = true) {
    if (state.exited) return;
    state.exited = true;
    if (notify) exitChannel?.postMessage('stopped');
    exitChannel?.close();
    clearInterval(state.pollTimer);
    setConnected(false, '已停止所有受管 Proxy，可以关闭此窗口。');
    window.close?.();
  }

  async function watchExit() {
    while (!state.exited) {
      try {
        const response = await fetch('/api/system/exit-notice', {signal: AbortSignal.timeout(8000)});
        if (response.ok) {
          const {closing} = await response.json();
          if (closing === true) return showExit();
          if (closing === false) continue;
        }
      } catch (_) { /* 状态刷新负责提示断连。 */ }
      if (!state.exited) setTimeout(watchExit, 3000);
      return;
    }
  }

  async function init() {
    wireStaticEvents();
    const poll = () => {
      if (state.exited) return;
      if (state.connected && Date.now() - state.lastRefresh > 15000) {
        setConnected(false, '上次状态已过期，正在重新核实。');
      }
      return refreshBootstrap({ background: true });
    };
    document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
    state.pollTimer = setInterval(poll, 3000);
    await poll();
    watchExit();
  }

  init();
})();
