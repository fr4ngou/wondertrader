"""统一观衡服务监督、上游探测与可恢复的退出意图。"""

from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
import json
from pathlib import Path
import os
import sqlite3
from secrets import token_urlsafe
import sys
from threading import Event, RLock, Thread
from time import monotonic, time
from uuid import uuid4

from .availability import missing
from .connections import Connections, RuntimeUnavailable, runtime, verify_runtime_role
from .guardian import Guardian, loopback_http, observation_owner
from .preflight import Conflict, Preflight
from .state import ROOT, ROLES, SERVICES, _write, read, write


EXIT_PENDING = {'prepared', 'waiting', 'stopping'}
UNAVAILABLE = (OSError, HTTPException, ValueError, RuntimeError, KeyError, TypeError, ImportError)


def token(private, name):
    path = private / name
    if not path.exists():
        _write(path, (token_urlsafe(48) + '\n').encode(), private=True)
    value = path.read_text(encoding='ascii').strip()
    if len(value) < 48:
        raise RuntimeError('本机服务身份文件无效')
    return value


class Manager:
    def __init__(self, store, private, mock=False, runtime_info=None, *, server_version=None):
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
        self.internal_port = None
        self.loaded_web_configuration = None
        self.monitor = None
        self.wake = lambda: None
        self.intent_file = private / 'exit.json'
        self.pause_file = private / 'service-pause.json'
        self.drain_warning = ''
        self.checked_web = None
        self.upstream_observation = (None, None, None, {role: {'state': 'unconfigured'} for role in ROLES})
        self.stop_refresh = Event()
        self.refresh = Thread(target=self._refresh, name='guanheng-upstreams', daemon=True)
        _version, config = store.current()
        self.server_version = server_version
        self.services = tuple(s for s in SERVICES if not server_version or s != 'web')
        self.guardian = Guardian(store.root, private, self.spec, self.probe, config['autostart_services'],
                                 services=self.services)
        self.guardian.tuning = config
        state = self.intent().get('state')
        if state == 'completed' or (server_version and state not in EXIT_PENDING | {'resuming'}):
            for name in config['autostart_services']:
                if name in self.services and not self.guardian.units[name].wanted:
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
            with self.mutation:
                try:
                    self.reconcile_exit()
                except Conflict as error:
                    self.drain_warning = str(error)
                except UNAVAILABLE:
                    self.drain_warning = '无法核实 Web 退出暂停状态，请检查服务后重新核对'
            try:
                self.refresh_runtime()
            except UNAVAILABLE:
                pass
            self.stop_refresh.wait(5)

    def exit_status(self):
        intent = self.intent()
        return {'state': intent.get('state', 'idle'), 'close': intent.get('close', True),
                'remaining': intent.get('remaining', []), 'warning': self.drain_warning}

    def reconcile_exit(self):
        """重启后只核对暂停状态。仅已完成退出或用户明确取消时解除匹配的暂停。"""
        if self.web_status()['state'] == 'starting':
            return
        self.release_service_pause()
        intent = self.intent()
        state = intent.get('state')
        web = self.web_status()
        if state in {'completed', 'resuming'}:
            self._resume(intent)
            return
        if not web['pid']:
            self.checked_web = None
            if state in EXIT_PENDING and intent.get('web_drained'):
                self.drain_warning = 'Web 已停止，可取消退出以恢复任务准入，或重新核对剩余服务'
            return
        key = (web['pid'], web['config_version'], intent.get('id'))
        if self.checked_web == key and state not in EXIT_PENDING:
            return
        activity = self.web('GET', '/internal/activity')
        current = activity['active_drain_id']
        if current and (state not in EXIT_PENDING or current != intent['id']):
            self.drain_warning = 'Web 已登记其他退出暂停，请核实退出编号'
            return
        if current and not intent.get('web_drained'):
            write(self.intent_file, intent | {'web_drained': True}, private=True)
        self.checked_web = key
        self.drain_warning = ''
        if state in EXIT_PENDING:
            if not current:
                self.drain_warning = 'Web 尚未确认退出暂停，请重新核对'
            elif not activity['complete']:
                self.drain_warning = 'Web 已暂停，活动清单待核实'

    def _resume(self, intent, *, explicit=False):
        web = self.web_status()
        if intent.get('web_drained') or intent.get('drain_requested'):
            if not web['pid']:
                retry = explicit and web['state'] == 'circuit_open'
                if intent['state'] == 'resuming' and (not web['desired'] or retry):
                    self.guardian.start('web')
                if web['state'] == 'circuit_open':
                    self.drain_warning = 'Web 启动失败，请核实日志后手动启动 Web 以完成恢复'
                return {'state': intent['state']}
            status = self.web('GET', '/internal/activity')
            if status['active_drain_id'] == intent['id']:
                status = self.web('DELETE', '/internal/drain/' + intent['id'])
            # 任务清单未核实会阻止退出，但不影响用户显式放弃退出。
            if status['active_drain_id'] is not None:
                raise Conflict('退出编号不一致，暂停状态待人工核实')
        write(self.intent_file, intent | {'state': 'resumed'}, private=True)
        self.drain_warning = ''
        return {'state': 'resumed'}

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
            except RuntimeUnavailable as error:
                results[role] = {'state': 'unreachable', 'reason': str(error)}
            except (ValueError, OSError, RuntimeError, ImportError, KeyError):
                results[role] = {'state': 'unreachable'}
        if self.store.current()[0] == version:
            self.upstream_observation = (version, time(), monotonic(), results)
        return self.upstreams

    @property
    def upstreams(self):
        return self.upstream_observation[3]

    def deployment_status(self):
        """供普通工作区读取的状态投影，字段与管理接口独立。"""
        version, config = self.store.current()
        checked_version, checked_at, checked_monotonic, upstreams = self.upstream_observation
        current = checked_version == version and checked_monotonic is not None and monotonic() - checked_monotonic < 60
        units = self.service_status(config)
        services = {name: {'state': unit['state']} for name, unit in units.items()}
        services['web'] = {'state': 'ready'}  # 当前 Server 正在响应。
        collection = units.get('collection', {})
        if collection.get('state') == 'ready' and collection.get('reason') in (
                '采集调度已就绪，等待交易时段', '等待开市'):
            services['collection'] = {'state': 'idle'}
        return dict(services=services,
                    gateways={role: {'state': upstreams[role]['state'] if current else 'unknown'} for role in ROLES},
                    gateway_observed_at=datetime.fromtimestamp(checked_at, timezone.utc).isoformat() if current else None)

    def web_status(self):
        if self.server_version:
            return dict(state='ready', desired=True, pid=os.getpid(), config_version=self.server_version)
        return self.guardian.snapshot()['web']

    def web_configuration(self, version, config):
        folder = self.store.config / str(version)
        settings = read(folder / 'guanheng.local.json')
        monitor = (read(Path(settings['native_wt_monitor_config']))
                   if settings.get('native_wt_monitor_config') else None)
        market = read(Path(settings['market_data_config']))
        market.pop('version', None)
        # Published filenames include the revision even when their effective settings are unchanged.
        settings.update(native_wt_monitor_config=monitor, market_data_config=market)
        public_origin = config.get('public_origin', '')
        public_port = config['public_proxy_port'] if public_origin else None
        return config['web_port'], config['web_python'], config['static_directory'], public_origin, public_port, settings

    def web_restart_required(self, version, config):
        return (self.loaded_web_configuration is not None
                and self.web_configuration(version, config) != self.loaded_web_configuration)

    def strategy_config_version(self):
        version, config = self.store.current()
        return None if self.web_restart_required(version, config) else version

    def web_env(self, version):
        return {'GUANHENG_MANAGER_URL': f'http://127.0.0.1:{self.port}',
                'GUANHENG_MANAGER_TOKEN_FILE': str(self.private / 'web-to-manager.token'),
                'GUANHENG_WEB_TOKEN_FILE': str(self.private / 'manager-to-web.token'),
                'GUANHENG_RUNS_ROOT': str(self.store.root / 'runs'), 'GUANHENG_CONFIG_VERSION': str(version)}

    def service_status(self, config=None):
        units = self.guardian.snapshot()
        if config is None:
            _, config = self.store.current()
        for name, unit in units.items():
            if not unit['pid'] and not unit['desired']:
                problem = missing(name, self.store, config, self.mock)
                if problem:
                    unit['state'], unit['reason'] = problem
        return units

    def start_services(self, name):
        _, config = self.store.current()
        skipped = {}
        if name != 'all' and name not in self.services:
            raise ValueError('未知受管服务')
        for service in self.services if name == 'all' else (name,):
            if self.guardian.snapshot()[service]['pid']:
                continue
            problem = missing(service, self.store, config, self.mock)
            if problem:
                if name != 'all':
                    raise Conflict(problem[1])
                skipped[service] = problem[1]
                continue
            self.guardian.start(service)
        return {'requested': 'start', 'skipped': skipped}

    def spec(self, name):
        version, config = self.store.current()
        problem = missing(name, self.store, config, self.mock)
        if problem:
            return problem
        if name == 'collection' and not self.mock and self.upstreams['fullpush']['state'] != 'ready':
            return 'waiting', '等待全推只读连接和采集 Agent 就绪'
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
        python = (config['wt_python'] if name in ('collection', 'wt_monitor') else config['web_python']
                  if name in ('web', 'observation') else worker)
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
            # 管理器的 wtpy 环境没有 Web 采集依赖。只读观察进程写入的心跳。
            path = self.store.root / 'observations/state.sqlite3'
            if not path.is_file():
                return 'waiting', '等待市场观察首次心跳'
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.5)) as db:
                record = db.execute("SELECT value FROM kv_state WHERE key='daemon_heartbeat'").fetchone()
            if not record:
                return 'waiting', '等待市场观察首次心跳'
            row = json.loads(record[0])
            if row.get('state') != 'running' or not observation_owner(self.store.root, pid, row.get('pid')):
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
        return json.loads(row[0])[service + '_port']

    def _empty_local_monitor(self, monitor, *, stopped=False):
        """核对本机 WT 空登记。已停止时仅信任本机初始化的监控配置。"""
        version = self.store.current()[0] if stopped else monitor['config_version']
        if not version or (not stopped and not monitor['pid']) or monitor['state'] in ('unknown', 'starting'):
            return False
        try:
            with self.store.connect() as db:
                row = db.execute('SELECT body FROM versions WHERE version=?', (version,)).fetchone()
            if not row:
                return False
            for config in (json.loads(row[0]), self.store.current()[1]):
                expected = str(self.store.root / 'defaults/wt-login.json') if stopped else ''
                if config['wt_credentials_file'] != expected or config['strategies'] != {}:
                    return False
            # wtpy 0.9.9.3 在受管工作目录使用 data.db。缺文件、缺表和读锁冲突均不能推断为空。
            path = self.store.root / 'wt-monitor' / 'data.db'
            if path.is_symlink() or path.parent.is_symlink() or path.parent.is_junction():
                return False
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=.5)) as db:
                empty = db.execute('SELECT NOT EXISTS(SELECT groupid FROM groups) '
                                   'AND NOT EXISTS(SELECT appid FROM schedules)').fetchone()
            return empty == (1,)
        except (sqlite3.Error, *UNAVAILABLE):
            return False

    def read_wt(self, version, timeout):
        if self.mock:
            return {'running': False}
        path = self.store.config / str(version) / 'native_wt_monitor_config.json'
        if not read(path).get('loginid'):
            return None
        from guanheng_app.native_wt_monitor import NativeWtMonitor
        if self.monitor is None or self.monitor.config_path != path:
            self.monitor = NativeWtMonitor(path)
        return self.monitor.registration(monotonic() + timeout)

    def web(self, method, route):
        web = self.web_status()
        if not web['pid']:
            raise Conflict('观衡 Web 活动清单暂不可达')
        port = self.internal_port if self.server_version else self.port_for('web', web['config_version'])
        if port is None:
            raise Conflict('观衡进程通道尚未就绪')
        value = loopback_http(port, method, route, self.web_token)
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

    def release_service_pause(self):
        """只解除本次单项停止留下的暂停。Web 已停时等下次启动再解除。"""
        if not self.pause_file.exists():
            return
        web = self.web_status()
        if not web['pid'] or not web['desired']:
            return
        identifier = read(self.pause_file)['id']
        active = self.web('GET', '/internal/activity')['active_drain_id']
        if active == identifier:
            self.web('DELETE', '/internal/drain/' + identifier)
        self.pause_file.unlink(missing_ok=True)
        self.drain_warning = ''

    def stop_service(self, name):
        with self.mutation:
            if name not in self.services:
                raise ValueError('未知受管服务')
            if name == 'observation':
                return self.guardian.stop(name)
            if name == 'collection':
                if self.archive_busy():
                    raise Conflict('行情归档正在执行，请稍后停止采集')
                return self.guardian.stop(name)
            if name not in ('web', 'wt_monitor'):
                raise ValueError('未知服务')
            if self.closing.is_set() or self.intent().get('state') in EXIT_PENDING | {'resuming'}:
                raise Conflict('请先完成退出核对')
            self.release_service_pause()
            intent = dict(id=uuid4().hex, state='single', web_drained=False)
            try:
                activity = self.activity(intent)
                if activity['wt_running'] or activity['active_strategies'] and not activity['wt_unknown']:
                    raise Conflict('在线策略正在运行，请先在观衡 Web 停止策略')
                if activity['backtest_tasks'] or activity['pending_operations']:
                    raise Conflict('仍有回测或策略操作，请等待任务结束')
                if not activity['complete'] or activity['wt_unknown'] or activity['active_strategies']:
                    raise Conflict('无法确认活动任务，请检查观衡 Web 和 WT 策略服务')
                return self.guardian.stop(name)
            finally:
                try:
                    self.release_service_pause()
                except UNAVAILABLE:
                    self.drain_warning = '等待 Web 恢复任务准入'

    def activity(self, intent):
        pause = self.pause_file if intent['state'] == 'single' else self.intent_file
        units = self.guardian.snapshot()
        web = self.web_status()
        stopping_started = intent.get('stop_started') or intent['state'] == 'stopping'
        web_stopped = (stopping_started and not web['desired']
                       and web['pid'] is None and web['state'] == 'stopped')
        result = {'complete': True, 'active_strategies': [], 'backtest_tasks': [],
                  'pending_operations': [], 'active_drain_id': None, 'drain_started_at': None}
        if not web_stopped and (web['pid'] or web['desired'] or intent.get('drain_requested') or intent['web_drained']):
            try:
                previous = self.web('GET', '/internal/activity')
                if previous['active_drain_id'] not in (None, intent['id']):
                    raise Conflict('Web 已登记另一个退出编号，请人工核实')
                if not intent.get('drain_requested'):
                    intent['drain_requested'] = True
                    write(pause, intent, private=True)
                result = previous if previous['active_drain_id'] else self.web('PUT', '/internal/drain/' + intent['id'])
                if result['active_drain_id'] != intent['id']:
                    raise Conflict('观衡 Web 尚未确认本次退出暂停')
                if not intent['web_drained']:
                    intent['web_drained'] = True
                    write(pause, intent, private=True)
                self.drain_warning = ''
            except Conflict as error:
                self.drain_warning = str(error)
                result.update(complete=False, web_unknown=True)
            except UNAVAILABLE:
                result.update(complete=False, web_unknown=True)
        monitor = units['wt_monitor']
        version = monitor['config_version'] or self.store.current()[0]
        # 已按本次确认停妥的 WtMonSvr 无法再响应查询，避免停机后重新等待一个不存在的进程。
        wt_stopped = (stopping_started and not monitor['desired'] and not monitor['pid']
                      and monitor['state'] == 'stopped' and intent.get('wt_stop_requested'))
        # 未启用或已单独停妥的本机 WT，只有原生登记库也为空时才可排除在线任务。
        if (not self.mock and not monitor['pid'] and not monitor['desired'] and monitor['state'] == 'stopped'
                and self._empty_local_monitor(monitor, stopped=True)):
            wt_stopped = True
            active = result['active_strategies']
            if (result.get('local_complete') is True and len(active) == 1
                    and isinstance(active[0], dict) and active[0].get('state') == 'unknown' and not active[0].get('run_id')):
                result.update(complete=True, active_strategies=[])
        wt_running = wt_unknown = False
        if not wt_stopped:
            try:
                wt = self.read_wt(version, 2)
                configured = read(self.store.config / str(version) / 'native_wt_monitor_config.json').get('loginid')
                wt_running = isinstance(wt, dict) and wt.get('running') is True
                wt_unknown = bool((configured or monitor['pid']) and
                                  (not isinstance(wt, dict) or type(wt.get('running')) is not bool))
                if wt is None and not configured and monitor['pid']:
                    wt_unknown = not self._empty_local_monitor(monitor)
            except UNAVAILABLE:
                wt_unknown = True
        try:
            archiving = intent['state'] != 'single' and self.archive_busy()
        except UNAVAILABLE:
            archiving = True
            result['complete'] = False
        return {**result, 'web_stopped': web_stopped, 'wt_running': wt_running,
                'wt_unknown': wt_unknown, 'archiving': archiving}

    def tray_exit(self):
        """托盘已经确认完整退出。之前的「仅停止服务」不能吞掉本次退出请求。"""
        with self.mutation:
            previous = self.intent().get('state')
            result = self.exit('prepare', close=True)
            if result['state'] == 'prepared':
                result = self.exit('continue', close=True)
            if result['state'] == 'completed':
                return
            if result['state'] == 'stop_timeout':
                raise Conflict('等待服务停止超时：' + '、'.join(result['remaining']) + '。请检查后重试。')
            activity = result.get('activity', {})
            reasons = []
            if activity.get('wt_running') or activity.get('active_strategies'):
                reasons.append('在线策略正在运行')
            if activity.get('backtest_tasks'):
                reasons.append('回测尚未结束')
            if activity.get('archiving'):
                reasons.append('归档尚未完成')
            if activity.get('wt_unknown'):
                reasons.append('无法核实策略状态，请检查 WT 策略服务及登录配置')
            if not activity.get('complete') or activity.get('pending_operations'):
                reasons.append('观衡 Web 活动清单有待核实项')
            current = self.intent()
            if previous not in EXIT_PENDING and current.get('state') == 'waiting' and not current.get('stop_started'):
                self.exit('cancel')
            raise Conflict('。'.join(reasons) or '请打开控制台核对退出状态')

    def exit(self, action, close=None):
        with self.mutation:
            if self.server_version:
                close = False
            if self.closing.is_set():
                raise Conflict('管理器正在退出')
            self.release_service_pause()
            intent = self.intent()
            state = intent.get('state')
            if action == 'cancel':
                if state not in EXIT_PENDING | {'resuming'}:
                    return {'state': 'resumed'}
                intent = intent | {'state': 'resuming'}
                write(self.intent_file, intent, private=True)
                try:
                    return self._resume(intent, explicit=True)
                except Conflict:
                    raise
                except UNAVAILABLE:
                    self.drain_warning = '等待 Web 核实恢复任务准入'
                    return {'state': 'resuming'}
            if action == 'prepare' and state in EXIT_PENDING and close is not None and close != intent['close']:
                intent = intent | {'close': close}
                write(self.intent_file, intent, private=True)
            if action == 'prepare' and state not in EXIT_PENDING:
                close = True if close is None else close
                if state == 'completed' and intent.get('web_drained') and all(
                        not row['pid'] and not row['desired'] for row in self.guardian.snapshot().values()):
                    # 「停止基础服务」后仍可单独确认退出管理器，保留下次开机要解除的暂停编号。
                    intent = intent | {'state': 'stopping', 'stop_started': True, 'close': close}
                    write(self.intent_file, intent, private=True)
                elif state == 'resuming' or (state == 'completed' and intent.get('web_drained')):
                    raise Conflict('请先恢复观衡 Web 并核对上次退出暂停')
                else:
                    intent = {'id': uuid4().hex, 'state': 'prepared', 'web_drained': False, 'close': close,
                              'created_at': int(time()), 'remaining': list(reversed(self.services))}
                    write(self.intent_file, intent, private=True)
            if action not in {'prepare', 'continue'} or intent.get('state') not in EXIT_PENDING:
                raise Conflict('没有待确认的退出操作')
            if action == 'continue' and close is not None and close != intent['close']:
                raise Conflict('退出范围已变化，请重新核对')
            activity = self.activity(intent)
            blocked = (not activity['complete'] or activity['wt_unknown'] or activity['wt_running']
                       or activity['archiving'] or any(activity[key] for key in
                                                       ('active_strategies', 'backtest_tasks', 'pending_operations')))
            if blocked or action == 'prepare':
                result = 'waiting' if blocked else 'prepared'
                if intent['state'] == 'stopping':
                    intent['stop_started'] = True  # Persist proof when continuing a legacy intent.
                write(self.intent_file, intent | {'state': result}, private=True)
                return {'state': result, 'activity': activity, 'close': intent['close']}

            # 重启时可能显式唤醒了之前已停的服务，不能漏掉这些新进程。
            units = self.guardian.snapshot()
            remaining = [name for name in reversed(self.services)
                         if name in intent['remaining'] or units[name]['pid'] or units[name]['desired']]
            intent = intent | {'state': 'stopping', 'stop_started': True, 'remaining': remaining}
            write(self.intent_file, intent, private=True)
            for name in tuple(intent['remaining']):
                if name == 'wt_monitor':
                    # 其他服务可能花了几秒才停止。最后再查一次 WatchDog，避免漏掉期间启动的任务。
                    latest = self.activity(intent)
                    if latest['wt_running'] or latest['wt_unknown']:
                        write(self.intent_file, intent | {'state': 'waiting'}, private=True)
                        return {'state': 'waiting', 'activity': latest, 'close': intent['close']}
                    intent['wt_stop_requested'] = True
                    write(self.intent_file, intent, private=True)
                if not self.guardian.stop(name):
                    return {'state': 'stop_timeout', 'remaining': [name]}
                intent['remaining'].remove(name)
                write(self.intent_file, intent, private=True)
            write(self.intent_file, intent | {'state': 'completed'}, private=True)
            if self.server_version:
                self._resume(intent | {'state': 'completed'})
                return {'state': 'completed'}
            if intent['close']:
                self.closing.set()
            return {'state': 'completed'}
