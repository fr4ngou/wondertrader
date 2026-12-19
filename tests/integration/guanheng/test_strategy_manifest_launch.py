"""页面直接启动、CLI --group 互通与原生 wtpy 纯净策略构造函数的离线联测。"""
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep, time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from guanheng_app import wt_run_control as control
from guanheng_app.app import create_app
from guanheng_app.native_wt_monitor import NativeWtMonitor
from guanheng_app.process_evidence import identity
from guanheng_app.settings import ConsoleSettings, SettingsFileError
from guanheng_app.strategy_control import StrategyControl


CONTROL = '/v1/ui/strategy-control'


def eventually(client, url, expected):
    deadline = monotonic() + 10
    record = None
    while monotonic() < deadline:
        record = client.get(url).json()
        if record.get('state') == expected:
            return record
        if record.get('state') == 'failed' and expected != 'failed':
            break
        sleep(0.05)
    raise AssertionError(record)


def start_direct(client, body):
    command = {k: v for k, v in body.items() if k != 'tab_id'}
    command.update(action='start', operation_id=uuid4().hex)
    response = client.post(CONTROL, json=command)
    assert response.status_code == 200, response.text
    return command, eventually(client, CONTROL + '/operations/' + command['operation_id'], 'succeeded')


def write_calendar(path):
    markets = ('SH', 'SZ')
    path.write_text(
        json.dumps(
            dict(
                version='fixture',
                calendar_coverage={k: [20000101, 20991231] for k in markets},
                calendar_weekday_closures={k: [] for k in markets},
            )
        )
    )


@pytest.fixture
def deployment(tmp_path, monkeypatch, engine, key):
    original = Path(ConsoleSettings().strategy_root)
    monkeypatch.syspath_prepend(str(original.parent / 'apps/guanheng_manager'))
    from guanheng_manager.http import ManagerServer
    from guanheng_manager.service import Manager
    from guanheng_manager.state import Store, private_root, read, write

    root = tmp_path / 'strategies'
    demos = root / 'wtpy_demos'
    shutil.copytree(original / 'host', root / 'host')
    shutil.copytree(original / 'wtpy_demos' / engine, demos / engine)
    if engine != 'cta':
        shutil.copytree(original / 'wtpy_demos/cta', demos / 'cta')
    shutil.copytree(original / 'wtpy_demos/common', demos / 'common')
    (demos / 'storage/csv').mkdir(parents=True)

    lib = tmp_path / 'qmt-fixture.mock'
    lib.touch()
    pc = dict(endpoint='localhost:1', timeout_ms=100)
    store = Store(tmp_path)
    generation = uuid4().hex
    connection = tmp_path / 'connections/strategy' / generation
    connection.mkdir(parents=True)
    for name in ('ca_file', 'cert_file', 'key_file', 'client_id_file'):
        pc[name] = name
        (connection / name).write_text(name)
    write(connection / 'client.json', pc)

    storage = tmp_path / 'market-data'
    for sub in ('history/his', 'work/market'):
        (storage / sub).mkdir(parents=True)
    calendar = storage / 'calendar.json'
    write_calendar(calendar)

    write(
        demos / engine / 'online.local.json',
        dict(
            client=str(connection / 'client.json'),
            source_id='fixture',
            binding_id='mock',
            trade_route='local_paper',
            storage_root=str(storage),
            calendar_file=str(calendar),
            state_root=str(tmp_path),
            sdk_library=str(lib),
            parser_library=str(lib),
            trader_library=str(lib),
            stubs=str(tmp_path / 'fake'),
            holidays=str(demos / 'common/holidays.json'),
        ),
    )
    for filename in ('backtest_paths.py', 'market_data.py', 'online_runtime.py', 'attribution.py', 'runtime_paths.py', 'paper_allocation.py', 'account_allocation.py'):
        src_f = original / filename
        if src_f.is_file():
            shutil.copyfile(src_f, root / filename)
    ledger_src = original.parent / 'src/QmtAdapters/account_ledger.py'
    if ledger_src.is_file():
        shutil.copyfile(ledger_src, root / 'account_ledger.py')

    fake = tmp_path / 'fake'
    fake.mkdir()
    (fake / 'sitecustomize.py').write_text(
        "import ctypes\nfrom types import SimpleNamespace\noriginal=ctypes.CDLL\n"
        "mock=SimpleNamespace(qmtChannelState=lambda run: 20260901, qmtStopTrader=lambda run: 1)\n"
        "ctypes.CDLL=lambda name,*a,**k: mock if str(name).endswith('.mock') else original(name,*a,**k)\n"
    )
    (fake / 'numpy.py').touch()
    (fake / 'native_runtime.py').write_text('def check_strategy(locate): pass\ndef check_wheel(*modules): pass\n')
    for pkg in ('sdk', 'history'):
        (fake / pkg).mkdir()
        (fake / pkg / '__init__.py').touch()
    proto = fake / 'qmt/proxy/v1'
    proto.mkdir(parents=True)
    (proto / 'reference_pb2.py').write_text('class RuntimeInfoRequest: pass\n')
    (proto / 'accounts_pb2.py').write_text(
        'class AccountRequest:\n def __init__(self,**kw): pass\n'
        'class AccountListRequest:\n def __init__(self,**kw): pass\n'
    )
    (proto / 'orders_pb2.py').write_text('class GetCommandRequest:\n def __init__(self,**kw): pass\n')
    (fake / 'sdk/python_client.py').write_text(
        '''
from time import time
from types import SimpleNamespace

def _obs():
    return SimpleNamespace(
        trading_day=20260901,
        process_generation='proc',
        active_trade_route='local_paper',
        source_id='fixture',
        binding_id='mock',
        route_epoch=1,
        paper_ledger_generation='ledger',
        observed_at_ms=int(time() * 1000),
    )

class Client:
    def __init__(self, p):
        self.timeout = 1
        self.reference = self
        self.accounts = self
    def close(self):
        pass
    def GetRuntimeInfo(self, request, timeout=1):
        account = SimpleNamespace(
            binding_id='mock',
            active_trade_route='local_paper',
            route_epoch=1,
            paper_ledger_generation='ledger',
            route_committed=True,
            writes_enabled=True,
        )
        return SimpleNamespace(
            account=account,
            role='business',
            api_version=2,
            capabilities=['bound_commands', 'quote_tick', 'history_kline'],
            source_id='fixture',
            agent_ready=True,
            process_generation='proc',
            server_time_ms=int(time() * 1000),
            HasField=lambda k: k == 'account',
        )
    def GetAccount(self, request, timeout=1):
        return SimpleNamespace(
            observation=_obs(),
            available_cash='1000000',
            frozen_cash='0',
            HasField=lambda k: k in ('available_cash', 'frozen_cash'),
        )
    def ListPositions(self, request, timeout=1):
        return SimpleNamespace(info=SimpleNamespace(observation=_obs(), next_page_token=b''), positions=[])
    def ListOrders(self, request, timeout=1):
        return SimpleNamespace(info=SimpleNamespace(observation=_obs(), next_page_token=b''), orders=[])
    def ListFills(self, request, timeout=1):
        return SimpleNamespace(info=SimpleNamespace(observation=_obs(), next_page_token=b''), fills=[])
'''
    )
    (fake / 'history/bars.py').write_text(
        'from datetime import timezone\nSHANGHAI=timezone.utc\nclass HistorySource:\n def __init__(self,c): pass\n'
    )
    (fake / 'history/wtpy_loader.py').write_text(
        'class QmtHistoryLoader:\n def __init__(self,*a,**kw): pass\n'
        'def prepare_live_history(engine,config,calendar,runtime): config["basefiles"]["holiday"]="wt-range-holidays.json"\n'
    )

    wtpy_pkg = fake / 'wtpy'
    wrapper_dir = wtpy_pkg / 'wrapper' / ('x64' if os.name == 'nt' else 'linux')
    (wrapper_dir / 'executer').mkdir(parents=True)
    lib_fmt = (lambda n: f'{n}.dll') if os.name == 'nt' else (lambda n: f'lib{n}.so')
    manifest_files = {}
    for mod in ('WtBtPorter', 'WtDtHelper', 'WtDataStorage', 'WtMsgQue', 'WtPorter'):
        fname = lib_fmt(mod)
        (wrapper_dir / fname).write_bytes(fname.encode())
        manifest_files[fname] = sha256(fname.encode()).hexdigest()
    (wrapper_dir / 'manifest.json').write_text(json.dumps(dict(files=manifest_files, schema=1, wtpy_abi_revision=7)))
    (wtpy_pkg / '__init__.py').write_text(
        r"""
import json, os
from pathlib import Path

class BaseCtaStrategy:
    def __init__(self, name): self._name = name
    def name(self): return self._name
BaseHftStrategy = BaseCtaStrategy
CtaContext = HftContext = object
class EngineType:
    ET_CTA, ET_HFT = 'cta', 'hft'
class WtEngine:
    def __init__(self, engine, **kw): self.kw = kw
    def init(self, *args):
        if str(args[1]).endswith('wt.json'):
            assert Path(self.kw['logCfg']) == Path('logcfg.yaml')
            assert Path(self.kw['logCfg']).is_file()
            self.config = json.loads(Path(args[1]).read_bytes())
    def set_extended_data_loader(self, loader): self.loader = True
    def configBacktest(self, start, end): self.dates = [start, end]
    def commitConfig(self): self.committed = True
    def record(self, strategy, **options):
        self.strategy = strategy
        target = getattr(strategy, 'user_strategy', strategy)
        attrs = {
            k: v
            for k, v in vars(target).items()
            if isinstance(v, (str, int, float, bool, list, dict, type(None))) and k not in ('heartbeat', 'history')
        }
        Path(os.environ['MOCK_CAPTURE']).write_text(
            json.dumps(dict(attributes=attrs, options=options, config=getattr(self, 'config', None), loader=getattr(self, 'loader', False)))
        )
    set_hft_strategy = set_cta_strategy = add_cta_strategy = record
    def add_hft_strategy(self, strategy, **options):
        assert self.committed, 'WT can only bind the HFT Trader after commitConfig'
        self.record(strategy, **options)
    def run(self, *_): pass
    def run_backtest(self):
        result = Path(self.kw['outDir']) / self.strategy.name()
        result.mkdir()
        fields = 'tag,fee,barno' if self.strategy.name() == 'dual_thrust_etf' else 'fee,usertag'
        d_num = getattr(self, 'dates', [201901020930])[0] // 10000
        (result / 'trades.csv').write_text('code,time,direct,action,price,qty,' + fields + '\n')
        (result / 'funds.csv').write_text(f'date,closeprofit,positionprofit,dynbalance,fee\n{d_num},0,0,0,0\n')
    def release_backtest(self): pass
WtBtEngine = WtEngine
"""
    )

    monkeypatch.setenv(
        'PYTHONPATH',
        os.pathsep.join([str(fake), str(tmp_path), str(original.parent / 'apps/guanheng'), os.environ.get('PYTHONPATH', '')]),
    )
    monkeypatch.setenv('MOCK_CAPTURE', str(tmp_path / 'capture.json'))
    monkeypatch.setenv('GUANHENG_ACCOUNT_LOCK_ROOT', str(tmp_path / 'account-locks'))

    credentials = tmp_path / 'monitor.json'
    write(credentials, dict(loginid='mock', password='mock', group_id='mock-sim', allow_group_control=True))
    previous, config = store.current()
    registration = dict(strategy_id=key, strategy_version='v1', directory='wtpy_demos/' + engine)
    version = store.publish(
        config
        | dict(
            wt_credentials_file=str(credentials),
            strategy_root=str(root),
            wt_python=sys.executable,
            strategies={'mock-sim': registration},
            connections={'strategy': generation},
            storage_root=str(storage),
            calendar_file=str(calendar),
        ),
        previous,
    )
    generated = read(store.config / str(version) / 'guanheng.local.json')
    settings = ConsoleSettings(**dict(generated, backtest_archive_root=str(tmp_path / 'archive')))

    def runtime_info(path, _stubs):
        assert path == connection / 'client.json'
        return dict(
            role='business',
            api_version=2,
            capabilities=['bound_commands'],
            source_id='fixture',
            agent_ready=True,
            process_generation='proc',
            account=dict(
                binding_id='mock',
                active_trade_route='local_paper',
                route_epoch='1',
                paper_ledger_generation='ledger',
                route_committed=True,
                writes_enabled=True,
            ),
        )

    manager = Manager(store, private_root(tmp_path, mock=True), runtime_info=runtime_info)
    with ManagerServer(0, manager) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        children = []
        try:
            for name, value in manager.web_env(version).items():
                monkeypatch.setenv(name, value)
            with TestClient(
                create_app(settings),
                base_url='http://localhost',
                client=('127.0.0.1', 3000),
                headers={'origin': 'http://localhost'},
            ) as client:
                yield client, demos, children, manager
        finally:
            server.shutdown()
            worker.join()
            for child in children:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=4)


@pytest.mark.parametrize('engine,key,param,value', [('cta', 'dual_thrust_etf', 'days', 8), ('hft', 'hft_if', 'freq', 3)])
def test_defaults_custom_entry_and_effective_parameters(deployment, tmp_path, monkeypatch, engine, key, param, value):
    client, demos, children, manager = deployment
    folder = demos / engine
    file = folder / 'strategy.json'
    spec = json.loads(file.read_bytes())

    mode = 'backtest' if engine == 'cta' else 'online'
    default_bt = 'runBT.py'
    default_online = 'run.py'
    custom = 'custom.py'
    (folder / (default_bt if mode == 'backtest' else default_online)).rename(folder / custom)
    spec['market_data'][mode]['entry'] = custom
    spec['market_data']['backtest']['storage_root'] = 'private-directory'
    file.write_text(json.dumps(spec))

    choices = {c['id']: c for c in client.get('/v1/ui/backtest-jobs').json()}
    assert choices[key]['entry'] == (custom if mode == 'backtest' else default_bt)
    assert choices[key]['parameters'][param]['type'] == 'integer'
    assert choices[key]['market_data'] == {'mode': 'sample_csv'}

    options = dict(strategy=key, instruments=['TEST.CODE'], benchmarks=['REF1', 'REF2'], parameters={param: value})
    bt_sec = spec['market_data']['backtest']
    backtest = dict(options, start=bt_sec['start'], end=bt_sec['end'])
    if engine == 'cta':
        backtest['slippage'] = {'value': 3, 'unit': 'bps'}
    url = '/v1/ui/backtest-jobs/' + str(uuid4())
    assert client.put(url, json=backtest).status_code == 200
    job = eventually(client, url, 'completed')

    archive, = (tmp_path / 'archive' / key).glob('*/run-settings.json')
    saved = json.loads(archive.read_bytes())
    assert saved['parameters'][param] == value
    entry, = client.get('/v1/ui/backtest/archive-summaries').json()['runs']
    assert entry['run_id'] == job['run_id']
    report_url = '/v1/ui/backtest/archive/' + job['run_id'] + '/wtpy'
    query = dict(receipt_sha256=entry['receipt_sha256'])
    report = client.get(report_url, params=query).json()
    assert report['strategy'] == entry['summary']['strategy'] == dict(id=key, version='v1')
    assert report['native_engine'] == engine.upper()
    assert report['provenance']['parameters'] == saved['parameters']
    assert report['provenance']['kind'] == ('local_csv' if engine == 'cta' else 'local_archive')
    assert report['source'] == ('WT 示例 CSV' if engine == 'cta' else 'WT 示例逐笔 DSB')
    assert 'private-directory' not in json.dumps(report)

    del saved['replay']
    saved['strategy_version'] = 'v0'
    archive.write_text(json.dumps(saved))
    assert client.get(report_url, params=query).status_code == 409
    legacy, = client.get('/v1/ui/backtest/archive-summaries').json()['runs']
    old = client.get(report_url, params=dict(receipt_sha256=legacy['receipt_sha256'])).json()
    assert old['strategy']['version'] == 'v0' and old['provenance']['parameters'][param] == value
    assert old['source'] == '未记录' and old['provenance']['kind'] == 'unspecified'

    capture = tmp_path / 'capture.json'

    def check_capture(edited, code='TEST.CODE'):
        seen = json.loads(capture.read_bytes())
        assert any(k.endswith(f'__{param}__') and v == edited for k, v in seen['attributes'].items())
        assert any(k.endswith('__code__') and v == code for k, v in seen['attributes'].items())
        return seen

    if engine == 'cta':
        assert check_capture(value)['options'] == dict(slippage=3, isRatioSlp=True)
    else:
        check_capture(value)

    groups, watches, mutations = {}, {}, []

    def mock_post(self, route, body, deadline):
        if route == 'login':
            return {}
        if route == 'qrygrp':
            return {'groups': list(groups.values())}
        if route == 'qrymons':
            return {'schedules': watches}
        gid = body.get('groupid', 'mock-sim')
        if route == 'qrymon':
            if gid not in groups:
                raise ValueError('组合不存在')
            return {'config': watches.get(gid)}
        mutations.append(route)
        if route == 'addgrp':
            groups[gid] = dict(body, id=gid, running=False)
        elif route == 'cfgmon':
            watches[gid] = body['config']
        elif route == 'startgrp':
            w = watches[gid]
            child = subprocess.Popen([w['path'], *w['param'].split(' ')], cwd=w['folder'])
            children.append(child)
            status = tmp_path / 'runs' / json.loads((Path(w['folder']) / w['param'].split()[-1]).read_bytes())['run_id'] / 'status.json'
            deadline_t = monotonic() + 6
            while child.poll() is None and monotonic() < deadline_t and not (status.is_file() and capture.exists()):
                sleep(0.02)
            assert child.poll() is None and status.is_file() and capture.exists(), (
                status.read_text() if status.is_file() else 'missing status'
            )
            groups[gid].pop('pid', None)
            groups[gid]['running'] = True
        elif route == 'stopgrp':
            children[-1].terminate()
            children[-1].wait(timeout=4)
            groups[gid]['running'] = False
        else:
            pytest.fail(route)
        return {}

    monkeypatch.setattr(NativeWtMonitor, '_post', mock_post)
    version = manager.store.current()[0]
    assert manager.read_wt(version, 1)['running'] is False
    watches['mock-sim'] = {'id': 'mock-sim'}
    assert manager.read_wt(version, 1)['running'] is None
    assert client.get(CONTROL).json()['current_run']['state'] == 'unknown'
    watches.clear()

    online = dict(options, group_id='mock-sim', instruments=['SSE.STK.600000'])
    assert control.demo_manifest(demos.parent, key, 'online').describe()['instruments'] == ['SSE.ETF.510300']

    def post_start(overrides_dict):
        return client.post(CONTROL, json=dict(online, action='start', operation_id=uuid4().hex, **overrides_dict))

    assert post_start({'group_id': 'unknown'}).status_code == 403
    assert post_start({'parameters': {'unknown': 1}}).status_code == 422
    assert post_start({'parameters': {param: True}}).status_code == 422
    if engine == 'cta':
        assert post_start({'parameters': {'isForStk': False}}).status_code == 422
    assert not mutations

    bad_spec = json.loads(json.dumps(spec))
    bad_spec['market_data']['online']['entry'] = '../unsafe.py'
    file.write_text(json.dumps(bad_spec))
    assert post_start({}).status_code == 409
    assert not mutations
    file.write_text(json.dumps(spec))

    groups['mock-sim'] = dict(id='mock-sim', info='manual', running=False)
    # 存在非受管 WatchDog 登记时启动进入失败（StartNotSent），不触发 startgrp
    manual_attempt = post_start({})
    if manual_attempt.status_code == 200:
        eventually(client, CONTROL + '/operations/' + manual_attempt.json()['operation_id'], 'failed')
    groups.clear()
    mutations.clear()
    capture.unlink()

    command, started = start_direct(client, online)
    assert mutations == ['addgrp', 'cfgmon', 'startgrp']
    seen = check_capture(value, 'SSE.STK.600000')
    assert seen['config']['parsers'][0]['module'] == 'ParserQmtProxy'
    trader, = seen['config']['traders']
    assert trader['run_id'] == started['run_id']
    assert trader['expected'] == dict(
        source_id='fixture',
        binding_id='mock',
        active_trade_route='local_paper',
        route_epoch=1,
        paper_ledger_generation='ledger',
    )
    assert client.get(CONTROL).json()['current_run']['state'] == 'running'
    groups['mock-sim']['pid'] = os.getpid()
    assert client.get(CONTROL).json()['current_run']['target_conflict']
    del groups['mock-sim']['pid']
    assert trader['module'] == 'TraderQmtProxy' and trader['writes_enabled'] is False
    assert trader['binding_id'] == 'mock'
    assert seen['loader'] is True
    assert seen['config']['basefiles']['holiday'] == 'wt-range-holidays.json'
    shared_sessions = Path(__file__).resolve().parents[3] / 'dist/common/sessions.json'
    assert Path(seen['config']['basefiles']['session']) == shared_sessions
    data_store = seen['config']['data']['store']
    assert data_store['module'] == 'WtDataStorage'
    assert Path(data_store['path']) == tmp_path / 'market-data/work/market'
    assert Path(data_store['his_path']) == tmp_path / 'market-data/history/his'
    assert not {'range_loader', 'calendar_first', 'calendar_last'}.intersection(data_store)
    assert seen['config']['env']['product']['rollover'] is True
    if engine == 'hft':
        assert seen['options']['trader'] == trader['id']
        assert not trader['writes_enabled'] and seen['attributes']['__stock_lot__'] == 100
    else:
        assert seen['config']['executers'] == []
        assert trader['keep_market_on_day_change'] is True

    watch = watches['mock-sim']
    assert Path(groups['mock-sim']['path']) == Path(trader['state_db']).parent
    assert groups['mock-sim']['path'] != watch['folder']
    assert NativeWtMonitor._registered_settings(groups['mock-sim'], watch)['parameters'][param] == value

    original_ctrl = client.app.state.strategy_control
    reopened = StrategyControl(
        original_ctrl.settings,
        NativeWtMonitor(original_ctrl.monitor.config_path),
        original_ctrl.admission,
        None,
        runs_root=original_ctrl.runs_root,
    )
    assert reopened.current_run(monotonic() + 2)['state'] == 'running'

    argument = watch['param']
    previous_snap = folder / argument.split()[-1]
    changed = json.loads(previous_snap.read_bytes()) | {'parameters_digest': 'f' * 64}
    raw = json.dumps(changed, sort_keys=True).encode()
    replacement = previous_snap.with_name(sha256(b'mock-sim/' + raw).hexdigest() + '.json')
    replacement.write_bytes(raw)
    watch['param'] = argument.replace(previous_snap.name, replacement.name)
    conflict = reopened.current_run(monotonic() + 2)
    assert conflict['state'] == 'unknown' and conflict['target_conflict']
    watch['param'] = argument

    assert watch['path'] == sys.executable
    assert watch['param'].split()[0] == (custom if mode == 'online' else default_online)
    assert client.post(CONTROL, json=command).json() == started
    assert mutations.count('startgrp') == 1

    updated = dict(online, parameters={param: value + 1})
    # 运行中再次请求启动会被 409 拒绝
    assert client.post(CONTROL, json=dict(updated, action='start', operation_id=uuid4().hex)).status_code == 409

    stop = dict(group_id='mock-sim', action='stop', run_id=started['run_id'], operation_id=uuid4().hex)
    assert client.post(CONTROL, json=stop).status_code == 200
    eventually(client, CONTROL + '/operations/' + stop['operation_id'], 'succeeded')

    def stopped_report(request_doc):
        rep = json.loads((tmp_path / 'runs' / request_doc['run_id'] / 'status.json').read_bytes())
        assert rep['runtime_state'] == 'stopping' and rep['stop_ready']
        assert rep['stop_operation_id'] == request_doc['operation_id']

    stopped_report(stop)

    private = folder / 'online.local.json'
    dep_doc = dict(json.loads(private.read_bytes()), enable_execution=True)
    if engine == 'cta':
        alt_storage = tmp_path / 'storage'
        for sub in ('history/his', 'work/market'):
            (alt_storage / sub).mkdir(parents=True)
        alt_cal = alt_storage / 'old-calendar.json'
        write_calendar(alt_cal)
        dep_doc['storage_root'] = str(alt_storage)
        dep_doc['calendar_file'] = str(alt_cal)
    private.write_text(json.dumps(dep_doc))
    capture.unlink()

    _, second = start_direct(client, updated)
    assert second['run_id'] != started['run_id']
    seen = check_capture(value + 1, 'SSE.STK.600000')
    assert seen['config']['traders'][0]['writes_enabled']
    if engine == 'cta':
        executor, = seen['config']['executers']
        assert executor['trader'] == 'qmt' and executor['policy']['default']['lots'] == 100
        assert seen['loader']
        assert seen['config']['basefiles']['holiday'] == 'wt-range-holidays.json'
        assert not {'range_loader', 'calendar_first', 'calendar_last'}.intersection(seen['config']['data']['store'])
        assert Path(seen['config']['data']['store']['his_path']) == alt_storage / 'history/his'
    else:
        assert seen['attributes']['__stock_lot__'] == 100

    # 模拟 WatchDog 重启后丢失活跃 PID：先等 stop_ready 排空确认，进程自行退出且不向失联 WatchDog 误发第二次 stopgrp
    groups['mock-sim'].update(running=False, pid=0)
    child = children[-1]
    assert identity(child.pid) is not None
    assert client.get(CONTROL).json()['current_run']['state'] != 'stopped'
    orphan = dict(stop, run_id=second['run_id'], operation_id=uuid4().hex)
    assert client.post(CONTROL, json=orphan).status_code == 200
    eventually(client, CONTROL + '/operations/' + orphan['operation_id'], 'succeeded')
    stopped_report(orphan)
    assert mutations.count('stopgrp') == 1
    assert identity(child.pid) is None
    assert child.wait(timeout=2) == 0


@pytest.mark.parametrize('engine,key', [('cta', 'dual_thrust_etf')])
def test_cli_saved_group_launch_web_stop_and_wt_json_equivalence(deployment, tmp_path, monkeypatch):
    """验收：CLI 用 --group 启动观衡已配置策略组 -> 观衡识别运行态并排空停止 -> 观衡启动复用同一恢复目录且归一化 wt.json 完全一致。"""
    client, demos, children, _manager = deployment
    capture = tmp_path / 'capture.json'
    groups, watches, mutations = {}, {}, []

    def mock_post(self, route, body, deadline):
        if route == 'login':
            return {'userinfo': {'products': 'mock-sim'}}
        if route == 'qrygrp':
            return {'groups': list(groups.values())}
        if route == 'qrymons':
            return {'schedules': watches}
        gid = body.get('groupid', 'mock-sim')
        if route == 'qrymon':
            if gid not in groups:
                raise ValueError('组合不存在')
            return {'config': watches.get(gid)}
        mutations.append(route)
        if route == 'addgrp':
            groups[gid] = dict(body, id=gid, running=False)
        elif route == 'cfgmon':
            watches[gid] = body['config']
        elif route == 'startgrp':
            w = watches[gid]
            child = subprocess.Popen([w['path'], *w['param'].split(' ')], cwd=w['folder'])
            children.append(child)
            status = tmp_path / 'runs' / json.loads((Path(w['folder']) / w['param'].split()[-1]).read_bytes())['run_id'] / 'status.json'
            limit = monotonic() + 6
            while child.poll() is None and monotonic() < limit and not (status.is_file() and capture.exists()):
                sleep(0.02)
            assert child.poll() is None and status.is_file() and capture.exists()
            groups[gid]['running'] = True
        elif route == 'stopgrp':
            children[-1].terminate()
            children[-1].wait(timeout=4)
            groups[gid]['running'] = False
        return {}

    monkeypatch.setattr(NativeWtMonitor, '_post', mock_post)

    # 1) 在观衡页面创建多成员策略组 mock-sim
    client.get(CONTROL)
    grp_def = dict(
        name='ETF 组合 A',
        strategy='dual_thrust_etf',
        members=[dict(name='member_fast', instruments=['SSE.STK.600000'], parameters={'days': 12})],
    )
    res = client.put(CONTROL + '/groups/mock-sim', json=grp_def)
    assert res.status_code == 200, res.text

    # 2) 用 CLI `python -m strategies.host run --group mock-sim` 直接启动该策略组
    cli_child = subprocess.Popen(
        [sys.executable, '-B', '-m', 'strategies.host', 'run', '--group', 'mock-sim', '--state-root', str(tmp_path)],
        cwd=tmp_path,
    )
    children.append(cli_child)
    deadline_t = monotonic() + 6
    cur_state = None
    while cli_child.poll() is None and monotonic() < deadline_t:
        cur_state = client.get(CONTROL).json()['current_run']
        if cur_state.get('state') == 'running' and cur_state.get('launch_source') == 'cli' and capture.exists():
            break
        sleep(0.05)
    assert cur_state and cur_state['state'] == 'running' and cur_state['launch_source'] == 'cli'
    cli_run_id = cur_state['run_id']
    cli_run_doc = json.loads((tmp_path / 'runs' / cli_run_id / 'run.json').read_bytes())
    cli_wt_json = json.loads((Path(cli_run_doc['runtime_dir']) / 'wt.json').read_bytes())

    # 3) 从观衡页面发起排空停止（stop-request.json -> stop_ready -> CLI 进程自行退出，不调 stopgrp）
    stop_op = dict(group_id='mock-sim', action='stop', run_id=cli_run_id, operation_id=uuid4().hex)
    assert client.post(CONTROL, json=stop_op).status_code == 200
    eventually(client, CONTROL + '/operations/' + stop_op['operation_id'], 'succeeded')
    assert cli_child.wait(timeout=4) == 0
    assert 'stopgrp' not in mutations

    # 4) 随后从观衡页面启动同一策略组，核对复用同一 group_uid 恢复目录且归一化 wt.json 与生效参数完全一致
    capture.unlink(missing_ok=True)
    _, web_started = start_direct(client, dict(group_id='mock-sim', strategy='dual_thrust_etf'))
    web_run_id = web_started['run_id']
    web_run_doc = json.loads((tmp_path / 'runs' / web_run_id / 'run.json').read_bytes())
    web_wt_json = json.loads((Path(web_run_doc['runtime_dir']) / 'wt.json').read_bytes())

    assert cli_run_doc['portfolio_uid'] == web_run_doc['portfolio_uid']
    assert cli_run_doc['runtime_dir'] == web_run_doc['runtime_dir']
    assert cli_run_doc['settings'] == web_run_doc['settings']

    def normalize_wt(cfg):
        cloned = json.loads(json.dumps(cfg))
        for tr in cloned.get('traders', ()):
            tr.pop('run_id', None)
        return cloned

    assert normalize_wt(cli_wt_json) == normalize_wt(web_wt_json)


def test_eight_etf_settings_and_private_deployment(tmp_path, monkeypatch):
    from guanheng_app.strategy_manifest import RunOptions

    source = Path(ConsoleSettings().strategy_root) / 'strategy_v1_wtpy'
    target = tmp_path / 'strategy_v1_wtpy'
    target.mkdir()
    for filename in ('strategy.json', 'run.py', 'runBT.py', 'online.py', 'strategy.py'):
        shutil.copyfile(source / filename, target / filename)
    groups = []
    monkeypatch.setattr(
        NativeWtMonitor,
        'start_selected',
        lambda self, deadline, group, manifest, values, exe: groups.append(values) or {'group_id': group},
    )
    (tmp_path / 'monitor.json').write_text(json.dumps(dict(group_id='mock', allow_group_control=True)))
    monkeypatch.setattr(
        NativeWtMonitor,
        'registration',
        lambda self, deadline: dict(
            group_id='mock',
            registered=bool(groups),
            running=bool(groups),
            snapshot=dict(settings=groups[-1], run_id=groups[-1]['run_id']) if groups else None,
        ),
    )
    config = ConsoleSettings(
        strategy_root=str(tmp_path),
        runs_root=str(tmp_path / 'runs'),
        native_wt_monitor_config=str(tmp_path / 'monitor.json'),
    )
    with TestClient(
        create_app(config),
        base_url='http://localhost',
        client=('127.0.0.1', 3000),
        headers={'origin': 'http://localhost'},
    ) as client:
        client.get(CONTROL)
        for mode in ('online', 'backtest'):
            manifest = control.demo_manifest(tmp_path, 'resonance_v1', mode)
            assert len(manifest.describe()['instruments']) == 8 and manifest.describe()['fixed_instruments']
            with pytest.raises(ValueError):
                manifest.settings(RunOptions(instruments=['SSE.ETF.510300']))
            with pytest.raises(ValueError):
                manifest.settings(RunOptions(parameters={'capital': 5, 'fee_reserve': 5}))

        request_body = dict(group_id='mock', strategy='resonance_v1', parameters={'capital': 750000})
        # 未配置 online.local.json 时直接返回 409 阻断启动
        assert client.post(CONTROL, json=dict(request_body, action='start', operation_id=uuid4().hex)).status_code == 409
        assert not groups
        (target / 'online.local.json').write_text('{}')
        start_direct(client, request_body)
        assert groups[0]['entry'] == 'run.py' and groups[0]['parameters']['capital'] == 750000


def test_strategy_root_requires_an_absolute_path(tmp_path):
    config = tmp_path / 'guanheng.local.json'
    config.write_text('{"strategy_root":"strategies"}')
    with pytest.raises(SettingsFileError, match='strategy_root'):
        ConsoleSettings.load(config)


@pytest.mark.parametrize('rule', ['ma', 'breakout'])
def test_cta_signal_lab_pure_strategy_and_host_observe_only_gate(monkeypatch, rule):
    import importlib.util
    from types import SimpleNamespace
    from unittest.mock import Mock

    class StrategyBase:
        def __init__(self, name):
            self._name = name

        def name(self):
            return self._name

    monkeypatch.setitem(sys.modules, 'wtpy', SimpleNamespace(BaseCtaStrategy=StrategyBase, CtaContext=object))
    from strategies.host.adapters import build_managed_cta_adapter

    module_path = Path(ConsoleSettings().strategy_root) / 'wtpy_demos/cta_signal_lab/strategy.py'
    spec = importlib.util.spec_from_file_location('cta_signal_lab_for_test', module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    code = 'SSE.ETF.510300'
    settings = {
        'instance_name': rule,
        'instruments': [code],
        'parameters': {'rule': rule, 'days': 2, 'period': 'd1', 'barCnt': 3},
    }
    strategy = module.create_strategy(settings, lot=100)

    # 在线只读模式：ManagedCtaAdapter + GuardedCtaContext 透明拦截写请求，不触碰底层 raw_ctx.stra_set_position
    online_adapter = build_managed_cta_adapter(strategy, mode='online', observe_only=True, default_lot=100)
    ctx = Mock()
    ctx.stra_get_bars.return_value = SimpleNamespace(closes=[1, 2, 5], highs=[2, 3, 6], bartimes=[20261207, 20261208, 20261209])
    ctx.stra_get_comminfo.return_value = SimpleNamespace(minlots=100, isStk=lambda: True)
    ctx.stra_get_position.return_value = 0.0
    online_adapter.on_calculate(ctx)
    assert any(f'{rule} {rule}: close=5.0000, signal=1' in str(c) for c in ctx.stra_log_text.call_args_list)
    ctx.stra_set_position.assert_not_called()

    # 回测模式：同一纯净策略实例无需任何修改即可正常驱动模拟撮合持仓
    bt_adapter = build_managed_cta_adapter(strategy, mode='backtest', observe_only=False, default_lot=100)
    bt_ctx = Mock()
    bt_ctx.stra_get_bars.return_value = SimpleNamespace(
        opens=[1, 2, 4], highs=[2, 3, 6], lows=[1, 2, 4], closes=[1, 2, 5], bartimes=[20261207, 20261208, 20261209]
    )
    bt_ctx.stra_get_comminfo.return_value = SimpleNamespace(minlots=100, isStk=lambda: True)
    bt_ctx.stra_get_position.return_value = 0.0
    bt_adapter.on_calculate(bt_ctx)
    bt_ctx.stra_set_position.assert_called_once_with(code, 100, rule, 0.0, 0.0)


@pytest.mark.parametrize('code', ['SSE.STK.600000', 'SZSE.ETF.159915'])
def test_hft_cash_orders_use_sellable_position_and_own_orders(monkeypatch, code):
    import importlib.util
    from types import SimpleNamespace
    from unittest.mock import Mock

    module_path = Path(ConsoleSettings().strategy_root) / 'wtpy_demos/hft/HftStraDemo.py'
    spec = importlib.util.spec_from_file_location('hft_demo_for_test', module_path)
    module = importlib.util.module_from_spec(spec)

    class StrategyBase:
        def __init__(self, name):
            self.name = name

    monkeypatch.setitem(sys.modules, 'wtpy', SimpleNamespace(BaseHftStrategy=StrategyBase, HftContext=object))
    spec.loader.exec_module(module)
    ctx = Mock()
    ctx.stra_get_comminfo.return_value = SimpleNamespace(pricetick=0.01)
    ctx.stra_get_date.return_value = 20261208
    ctx.stra_get_time.return_value = 1000
    ctx.stra_get_secs.return_value = 0
    ctx.stra_buy.return_value = [1]
    ctx.stra_sell.return_value = [2]
    position = [0, 0]
    ctx.stra_get_position.side_effect = lambda _, valid=False: position[int(valid)]
    tick = dict(price=10, ask_qty_0=10, bid_qty_0=10, ask_price_0=10.02, bid_price_0=10)
    strategy = module.HftStraDemo('demo', code, 5, 0, freq=0, stock_lot=100)
    strategy.on_init(ctx)
    ctx.stra_get_undone.return_value = 100
    strategy.on_channel_ready(ctx)
    strategy.on_tick(ctx, code, tick)
    ctx.stra_cancel_all.assert_not_called()
    ctx.stra_buy.assert_not_called()
    ctx.stra_get_undone.return_value = 0
    down = dict(tick, ask_price_0=10, bid_price_0=9.98)
    strategy.on_tick(ctx, code, down)
    ctx.stra_sell.assert_not_called()
    strategy.on_tick(ctx, code, tick)
    ctx.stra_buy.assert_called_once_with(code, 10, 100, 'buy')
    strategy.on_order(ctx, 1, code, True, 100, 0, 10, False, 'buy')
    position[:] = [100, 0]
    ctx.stra_get_secs.return_value = 1000
    strategy.on_tick(ctx, code, down)
    ctx.stra_sell.assert_not_called()
    position[1] = 100
    strategy.on_tick(ctx, code, down)
    ctx.stra_sell.assert_called_once_with(code, 10, 100, 'sell')
