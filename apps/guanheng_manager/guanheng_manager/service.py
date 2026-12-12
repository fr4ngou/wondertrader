"""统一观衡服务监督、上游探测与可恢复的退出意图。"""

from pathlib import Path
import os
from secrets import token_urlsafe
import sys
from threading import Event, RLock, Thread
from time import monotonic, time
from uuid import uuid4

from .connections import Connections, runtime, verify_runtime_role
from .guardian import Guardian, loopback_http
from .preflight import Conflict, Preflight
from .state import ROOT, ROLES, SERVICES, _write, read, write


def token(private, name):
    path = private / name
    if not path.exists():
        _write(path, (token_urlsafe(48) + '\n').encode(), private=True)
    value = path.read_text(encoding='ascii').strip()
    if len(value) < 48:
        raise RuntimeError('本机服务身份文件无效')
    return value


class Manager:
    def __init__(self, store, private, mock=False, runtime_info=None):
        self.store, self.private, self.mock = store, private, mock
        self.mutation = RLock()
        self.closing = Event()
        if mock and runtime_info is None:
            from .mock import runtime_info
        self.runtime_info = runtime_info or runtime
        self.connections = Connections(store, self.runtime_info)
        self.preflight = Preflight(store, self.runtime_info)
        self.manager_token = token(private, 'web-to-manager.token')
        self.web_token = token(private, 'manager-to-web.token')
        self.wake_token = token(private, 'wake.token')
        self.port = None
        self.wake = lambda: None
        self.intent_file = private / 'exit.json'
        self.upstreams = {role: {'state': 'unconfigured'} for role in ROLES}
        self.stop_refresh = Event()
        self.refresh = Thread(target=self._refresh, name='guanheng-upstreams', daemon=True)
        _version, config = store.current()
        self.guardian = Guardian(store.root, private, self.spec, self.probe, config['autostart_services'])
        self.guardian.tuning = config
        if self.intent().get('state') == 'completed':
            for name in config['autostart_services']:
                self.guardian.start(name)

    def start(self):
        self.guardian.thread.start()
        self.refresh.start()

    def close(self):
        self.stop_refresh.set()
        self.guardian.stop_event.set()
        self.guardian.thread.join(timeout=8)
        self.refresh.join(timeout=8)

    def _refresh(self):
        while not self.stop_refresh.is_set():
            try:
                self.refresh_runtime()
                with self.mutation:
                    intent = self.intent()
                    if intent.get('state') == 'completed' and intent['web_drained']:
                        activity = self.web('GET', '/internal/activity')
                        if activity['active_drain_id'] == intent['id']:
                            activity = self.web('DELETE', '/internal/drain/' + intent['id'])
                        if activity['active_drain_id'] is None and activity['complete'] is True:
                            write(self.intent_file, intent | {'state': 'resumed'}, private=True)
                    elif intent.get('state') == 'completed':
                        write(self.intent_file, intent | {'state': 'resumed'}, private=True)
            except (OSError, ValueError, RuntimeError, KeyError):
                pass
            self.stop_refresh.wait(5)

    def refresh_runtime(self):
        version, config = self.store.current()
        results = {}
        for role in ROLES:
            path = self.store.connection(config, role)
            if self.mock and path is None:
                results[role] = {'state': 'unconfigured'}
                continue
            if path is None:
                results[role] = {'state': 'unconfigured'}
                continue
            try:
                started = time()
                info = self.runtime_info(path, config['client_stubs'])
                finished = time()
                verify_runtime_role(info, role)
                route = info.get('account') or {}
                state = 'ready' if info.get('agent_ready') and route.get('route_committed', True) else 'waiting'
                clock = int(info.get('server_time_ms', 0))
                if clock and abs(clock - int((started + finished) * 500)) > 2000 + (finished - started) * 500:
                    state = 'degraded'
                results[role] = {'state': state, 'role': info.get('role', ''),
                                 'active_trade_route': route.get('active_trade_route', ''),
                                 'account_environment': route.get('account_environment', ''),
                                 'rtt_ms': int((finished - started) * 1000),
                                 'clock_offset_ms': clock - int((started + finished) * 500) if clock else None,
                                 'proxy_build': info.get('proxy_build', ''), 'version': version}
            except (ValueError, OSError, RuntimeError, ImportError, KeyError):
                results[role] = {'state': 'unreachable'}
        if self.store.current()[0] == version:
            self.upstreams = results
        return self.upstreams

    def web_env(self, version):
        return {'GUANHENG_MANAGER_URL': f'http://127.0.0.1:{self.port}',
                'GUANHENG_MANAGER_TOKEN_FILE': str(self.private / 'web-to-manager.token'),
                'GUANHENG_WEB_TOKEN_FILE': str(self.private / 'manager-to-web.token'),
                'GUANHENG_RUNS_ROOT': str(self.store.root / 'runs'), 'GUANHENG_CONFIG_VERSION': str(version)}

    def spec(self, name):
        version, config = self.store.current()
        if name == 'collection' and not config['collection_enabled']:
            return None
        if name == 'observation' and not (config['observation_config'] or self.mock):
            return None
        if name == 'collection' and not self.mock:
            if not config['collection_config'] or not self.store.connection(config, 'fullpush'):
                return None
            if self.upstreams['fullpush']['state'] != 'ready':
                return None
        root = self.store.root
        folder = self.store.config / str(version)
        env = os.environ.copy()
        if name == 'web':
            env.update(self.web_env(version))
        # Windows CRT 不解析 IANA 区域名，错误的 TZ 会令 WT 使用 UTC。
        env['TZ'] = 'CST-8' if os.name == 'nt' else 'Asia/Shanghai'
        launcher = ROOT / 'scripts/guanheng_manager.py'
        # 托盘入口使用 pythonw，子服务需要独立的隐藏控制台接收停止事件。
        worker = str(Path(sys.executable).with_name('python.exe')) if os.name == 'nt' else sys.executable
        if self.mock:
            return version, [worker, '-B', str(launcher), 'mock-unit', name, str(root), str(folder),
                             str(config.get(f'{name}_port', 0))], root, env
        python = (config['wt_python'] if name == 'wt_monitor' else config['web_python']
                  if name in ('web', 'observation') else worker)
        if not Path(python).is_file():
            return None
        command = [python, '-B', str(launcher), 'unit', name, str(root), str(folder),
                   str(config.get(f'{name}_port', 0)), config['static_directory'], config['strategy_root'],
                   config['observation_config']]
        return version, command, root / 'wt-monitor' if name == 'wt_monitor' else root, env

    def probe(self, name, version, pid):
        folder = self.store.config / str(version)
        if name == 'web':
            loopback_http(self.port_for('web', version), 'GET', '/health', timeout=1)
        elif name == 'wt_monitor':
            if self.mock:
                loopback_http(self.port_for('wt_monitor', version), 'GET', '/health', timeout=1)
            else:
                monitor = self.read_wt(version, 1)
                if not monitor:
                    return 'degraded', '尚未设置 WtMonSvr 登录核验'
                if monitor.get('running') is None:
                    return 'unknown', '策略运行状态待核实'
        elif name == 'observation' and not self.mock:
            from datetime import datetime, timezone
            from guanheng_app.observation.simple_store import SimpleStore

            state = SimpleStore(self.store.root / 'observations', read_only=True)
            if not state.database.is_file():
                return 'waiting', '等待观察任务启动确认'
            row = state.get_state('daemon_heartbeat') or {}
            if row.get('pid') != pid or row.get('state') != 'running':
                return 'unknown', '观察进程身份待核实'
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row['updated_at'])
            if age.total_seconds() > 90:
                return 'degraded', '市场观察心跳超时'
        elif name == 'collection' and not self.mock:
            from .collection import collection_status
            return collection_status(read(folder / 'collection.json'))
        return 'ready', ''

    def port_for(self, service, version=None):
        if version is None:
            return self.store.current()[1][service + '_port']
        with self.store.connect() as db:
            row = db.execute('SELECT body FROM versions WHERE version=?', (version,)).fetchone()
        if not row:
            raise ValueError('服务配置版本不存在')
        import json
        return json.loads(row[0])[service + '_port']

    def read_wt(self, version, timeout):
        if self.mock:
            return {'running': False}
        path = self.store.config / str(version) / 'native_wt_monitor_config.json'
        if not read(path).get('loginid'):
            return None
        from guanheng_app.native_wt_monitor import NativeWtMonitor
        return NativeWtMonitor(path).registration(monotonic() + timeout)

    def web(self, method, route):
        web = self.guardian.snapshot()['web']
        if not web['pid']:
            raise Conflict('观衡 Web 活动清单暂不可达')
        value = loopback_http(self.port_for('web', web['config_version']), method, route, self.web_token)
        if (not isinstance(value, dict) or type(value.get('complete')) is not bool
                or 'active_drain_id' not in value or 'drain_started_at' not in value or any(
                    not isinstance(value.get(key), list)
                    for key in ('active_strategies', 'backtest_tasks', 'pending_operations'))):
            raise ValueError('观衡 Web 返回的活动清单不完整')
        return value

    def intent(self):
        return read(self.intent_file) if self.intent_file.exists() else {}

    def archive_busy(self):
        from .state import lease

        collection = self.guardian.snapshot()['collection']
        version = collection['config_version'] or self.store.current()[0]
        cfg = read(self.store.config / str(version) / 'collection.json')
        if not cfg['enabled']:
            return False
        receipts = Path(cfg['receipts_dir'] or Path(cfg['storage_root']) / 'history')
        if not receipts.exists():
            return False
        with lease(receipts / 'qmt-archive.lock') as lock:
            return lock is None

    def activity(self, intent, method='GET'):
        units = self.guardian.snapshot()
        web_drained = bool(intent.get('web_drained'))
        web = units['web']
        # 已核准并发送停止请求后，Web 可能在上一次等待超时后才退出。
        # 此时保留原暂停编号供下次启动恢复，继续独立核验 WT 与归档。
        web_stopped = (intent.get('state') == 'stopping' and not web['desired']
                       and web['pid'] is None and web['state'] == 'stopped')
        if not web_stopped and (web['pid'] or web['desired'] or web_drained):
            route = '/internal/activity' if method == 'GET' else '/internal/drain/' + intent['id']
            result = self.web(method, route)
            if method == 'PUT':
                if result['active_drain_id'] != intent['id']:
                    raise Conflict('观衡 Web 尚未确认本次退出暂停')
                write(self.intent_file, intent | {'web_drained': True}, private=True)
        else:
            result = {'complete': True, 'active_strategies': [], 'backtest_tasks': [],
                      'pending_operations': [], 'active_drain_id': None, 'drain_started_at': None}
        version = units['wt_monitor']['config_version'] or self.store.current()[0]
        wt = self.read_wt(version, 2)
        configured = read(self.store.config / str(version) / 'native_wt_monitor_config.json').get('loginid')
        wt_unknown = bool((configured or units['wt_monitor']['pid']) and (wt is None or type(wt.get('running')) is not bool))
        return {**result, 'web_stopped': web_stopped, 'wt_running': bool(wt and wt.get('running')),
                'wt_unknown': wt_unknown, 'archiving': self.archive_busy()}

    def exit(self, action, close=True):
        with self.mutation:
            intent = self.intent()
            state = intent.get('state')
            if action == 'cancel':
                if state not in {'prepared', 'waiting', 'stopping'}:
                    return {'state': 'resumed'}
                units = self.guardian.snapshot()
                if units['web']['pid'] or intent['web_drained']:
                    status = self.web('GET', '/internal/activity')
                    current = status['active_drain_id']
                    if current == intent['id']:
                        status = self.web('DELETE', '/internal/drain/' + intent['id'])
                    if status['active_drain_id'] is not None or not status['complete']:
                        raise Conflict('暂停状态待人工核实')
                write(self.intent_file, intent | {'state': 'resumed'}, private=True)
                return {'state': 'resumed'}
            if action == 'prepare' and state not in {'prepared', 'waiting', 'stopping'}:
                intent = {'id': uuid4().hex, 'state': 'prepared', 'web_drained': False, 'close': close,
                          'created_at': int(time()), 'remaining': list(reversed(SERVICES))}
                write(self.intent_file, intent, private=True)
            if intent.get('state') not in {'prepared', 'waiting', 'stopping'}:
                raise Conflict('没有待确认的退出操作')
            if intent['state'] != 'stopping':
                # 持久化意图后发送同一编号；失败保留状态，重试不会自动解冻。
                previous = self.web('GET', '/internal/activity') if self.guardian.snapshot()['web']['pid'] else None
                if previous and previous['active_drain_id'] not in (None, intent['id']):
                    raise Conflict('Web 已登记另一个退出编号，请人工核实')
                activity = self.activity(intent, 'PUT')
                intent = self.intent()
                if (not activity['complete'] or (intent['web_drained'] and activity['active_drain_id'] != intent['id'])
                        or activity['wt_unknown'] or activity['wt_running'] or activity['archiving']
                        or any(activity[key] for key in ('active_strategies', 'backtest_tasks', 'pending_operations'))):
                    write(self.intent_file, intent | {'state': 'waiting'}, private=True)
                    return {'state': 'waiting', 'activity': activity}
                if action == 'prepare':
                    return {'state': 'prepared', 'activity': activity}

            # On continuation after a stop timeout or process restart, recheck admission and
            # affected owners before acting on any unit that has not been stopped.
            if intent['state'] == 'stopping' and 'web' in intent['remaining']:
                state = self.activity(intent)
                if (not state['complete'] or state['wt_unknown'] or state['wt_running'] or state['archiving']
                        or (intent['web_drained'] and not state['web_stopped'] and state['active_drain_id'] != intent['id'])
                        or any(state[key] for key in ('active_strategies', 'backtest_tasks', 'pending_operations'))):
                    return {'state': 'waiting', 'activity': state}
            intent = intent | {'state': 'stopping'}
            write(self.intent_file, intent, private=True)
            for name in tuple(intent['remaining']):
                if not self.guardian.stop(name):
                    return {'state': 'stop_timeout', 'remaining': [name]}
                intent['remaining'].remove(name)
                write(self.intent_file, intent, private=True)
            write(self.intent_file, intent | {'state': 'completed'}, private=True)
            if intent['close']:
                self.closing.set()
            return {'state': 'completed'}
