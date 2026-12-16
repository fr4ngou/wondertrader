"""页面请求到示例构造函数的离线联测；引擎与 WatchDog 均为测试替身。"""
from hashlib import sha256
import json
import os
from time import monotonic, sleep, time
from pathlib import Path
import shutil
import subprocess
import sys
from threading import Thread
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from guanheng_app import wt_run_control as control
from guanheng_app.app import create_app
from guanheng_app.native_wt_monitor import NativeWtMonitor
from guanheng_app.process_evidence import identity
from guanheng_app.job_publication import digest
from guanheng_app.settings import ConsoleSettings, SettingsFileError
from guanheng_app.strategy_control import StrategyControl


CONTROL = '/v1/ui/strategy-control'


def eventually(client, url, expected):
    deadline = monotonic()+10
    while monotonic() < deadline:
        record = client.get(url).json()
        if record.get('state') == expected:
            return record
        if record.get('state') == 'failed':
            break
        sleep(.05)
    raise AssertionError(record)


def confirm(client, body):
    response = client.post(CONTROL+'/preview', json=body)
    assert response.status_code == 200, response.text
    assert response.json()['blockers'] == []
    command = dict(group_id=body['group_id'], tab_id=body['tab_id'], action='start',
                   preview_id=response.json()['preview_id'], operation_id=uuid4().hex)
    response = client.post(CONTROL, json=command)
    assert response.status_code == 200, response.text
    return command, eventually(client, CONTROL+'/operations/'+command['operation_id'], 'succeeded')


def preflight(root, tmp_path):
    def check(payload, _deadline):
        if 'run_id' not in payload:
            return dict(preflight_id='test', expires_at=int(time())+40, target={'role': 'business'},
                        execution_mode='read_only', blocking_reasons=[])
        run = payload['run_id']
        manifest = control.demo_manifest(root, payload['strategy_id'], 'online')
        folder = manifest.folder
        deployment = (folder/'online.local.json').read_bytes()
        market = tmp_path/'market_data.json'
        market.write_text(json.dumps(dict(version=payload['config_version'])))
        identity = dict(source_id='fixture', binding_id='mock', active_trade_route='local_paper',
                        route_epoch=1, paper_ledger_generation='ledger')
        description = dict(payload, **identity, runtime_dir=str(tmp_path/'strategy-runtime'/payload['strategy_id']/('c'*64)),
                           client_config=str(tmp_path/'client.json'),
                           enable_execution=json.loads(deployment).get('enable_execution', False),
                           identity_digest=digest([1, *identity.values()]), market_data_config=str(market),
                           deployment_digest=sha256(deployment).hexdigest(),
                           manifest_digest=sha256((folder/'strategy.json').read_bytes()).hexdigest(),
                           entry_digest=sha256((folder/manifest.entry).read_bytes()).hexdigest())
        target = tmp_path/'runs'/run/'expected.json'
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(description))
        return dict(run_id=run, descriptor_ref=run+'/expected.json', recovery_id='c'*64,
                    descriptor_digest=sha256(target.read_bytes()).hexdigest())
    return check


@pytest.fixture
def deployment(tmp_path, monkeypatch, engine, key):
    original = Path(ConsoleSettings().strategy_root)
    monkeypatch.syspath_prepend(str(original.parent/'apps/guanheng_manager'))
    from guanheng_manager.http import ManagerServer
    from guanheng_manager.service import Manager
    from guanheng_manager.state import Store, private_root, read, write

    root = tmp_path/'strategies'
    demos = root/'wtpy_demos'
    shutil.copytree(original/'wtpy_demos'/engine, demos/engine)
    shutil.copytree(original/'wtpy_demos/common', demos/'common')
    shutil.copyfile(original/'wtpy_demos/qmt_online.py', demos/'qmt_online.py')
    (demos/'storage').mkdir()
    # 临时原生库仅用于加载/路径检查，交易连接和引擎都是替身。
    lib = tmp_path/"qmt-fixture.mock"
    lib.touch()
    pc = dict(endpoint='localhost:1', timeout_ms=100)
    store = Store(tmp_path)
    generation = uuid4().hex
    connection = tmp_path/'connections/strategy'/generation
    connection.mkdir(parents=True)
    for name in ('ca_file','cert_file','key_file','client_id_file'):
        pc[name] = name
        (connection/name).write_text(name)
    write(connection/'client.json', pc)
    write(demos/engine/'online.local.json', dict(
        client=str(connection/'client.json'), binding_id='mock', sdk_library=str(lib),
        parser_library=str(lib), trader_library=str(lib), stubs=str(tmp_path),
        holidays=str(demos/'common/holidays.json')))
    for filename in ('backtest_paths.py','market_data.py','online_runtime.py','attribution.py','runtime_paths.py'):
        shutil.copyfile(original/filename, root/filename)
    # 替身模块只放入本测试创建的子进程 Python 路径。
    fake = tmp_path/'fake'
    fake.mkdir()
    (fake/'sitecustomize.py').write_text(
        "import ctypes\nfrom types import SimpleNamespace\noriginal=ctypes.CDLL\n"
        "mock=SimpleNamespace(qmtChannelState=lambda run: 20260901, qmtStopTrader=lambda run: 1)\n"
        "ctypes.CDLL=lambda name,*a,**k: mock if str(name).endswith('.mock') else original(name,*a,**k)\n"
    )
    (fake/'numpy.py').touch()
    for pkg in ('sdk', 'history'):
        (fake/pkg).mkdir()
        (fake/pkg/'__init__.py').touch()
    proto = fake/'qmt/proxy/v1'
    proto.mkdir(parents=True)
    (proto/'reference_pb2.py').write_text('class RuntimeInfoRequest: pass')
    (fake/'sdk/python_client.py').write_text('''
from types import SimpleNamespace
class Client:
    def __init__(self,p):
        self.timeout, self.reference = 1, self
    def close(self): pass
    def GetRuntimeInfo(self, request, timeout):
        account = SimpleNamespace(binding_id='mock', active_trade_route='local_paper', route_epoch=1,
                                  paper_ledger_generation='ledger', route_committed=True, writes_enabled=True)
        return SimpleNamespace(account=account, role='business', api_version=2, capabilities=['bound_commands'], source_id='fixture',
                               agent_ready=True, process_generation='proc', HasField=lambda k: k=='account')
''')
    (fake/'history/bars.py').write_text('from datetime import timezone\nSHANGHAI=timezone.utc\nclass HistorySource:\n def __init__(self,c): pass\n')
    (fake/'history/wtpy_loader.py').write_text('class QmtHistoryLoader:\n def __init__(self,*a,**kw): pass\n')
    (fake/'wtpy.py').write_text("""
import json, os
from pathlib import Path

class BaseCtaStrategy:
    def __init__(self,name): self._name = name
    def name(self): return self._name
BaseHftStrategy = BaseCtaStrategy
CtaContext = HftContext = object
class EngineType:
    ET_CTA, ET_HFT = 'cta', 'hft'
class WtEngine:
    def __init__(self, engine, **kw): self.kw = kw
    def init(self,*args):
        if str(args[1]).endswith('wt.json'):
            assert Path(self.kw['logCfg']) == Path('logcfg.yaml')
            assert Path(self.kw['logCfg']).is_file()
            self.config = json.loads(Path(args[1]).read_bytes())
    def set_extended_data_loader(self,loader): self.loader = True
    def configBacktest(self, start, end): self.dates = [start, end]
    def commitConfig(self): self.committed = True
    def record(self, strategy, **options):
        self.strategy = strategy
        Path(os.environ['MOCK_CAPTURE']).write_text(json.dumps(dict(attributes={k:v for k,v in vars(strategy).items() if k not in ('heartbeat','history')},options=options,config=getattr(self,"config",None),loader=getattr(self,"loader",False))))
    set_hft_strategy = set_cta_strategy = add_cta_strategy = record
    def add_hft_strategy(self, strategy, **options):
        assert self.committed, 'WT can only bind the HFT Trader after commitConfig'
        self.record(strategy, **options)
    def run(self, *_): pass
    def run_backtest(self):
        result = Path(self.kw['outDir'])/self.strategy.name()
        result.mkdir()
        fields = 'tag,fee,barno' if self.strategy.name() == 'dual_thrust_etf' else 'fee,usertag'
        (result/'trades.csv').write_text('code,time,direct,action,price,qty,'+fields+'\\n')
        (result/'funds.csv').write_text(f'date,closeprofit,positionprofit,dynbalance,fee\\n{self.dates[0]//10000},0,0,0,0\\n')
    def release_backtest(self): pass
WtBtEngine = WtEngine
""")
    monkeypatch.setenv('PYTHONPATH', os.pathsep.join([str(fake), str(original.parent/'apps/guanheng'),
                                                      os.environ.get('PYTHONPATH', '')]))
    monkeypatch.setenv('MOCK_CAPTURE', str(tmp_path/'capture.json'))
    credentials = tmp_path/'monitor.json'
    write(credentials, dict(loginid='mock', password='mock', group_id='mock-sim', allow_group_control=True))
    previous, config = store.current()
    storage = tmp_path/'market-data'
    for path in ('history/his', 'work/market'):
        (storage/path).mkdir(parents=True)
    calendar = storage/'calendar.json'
    calendar.write_text('{}')
    registration = dict(strategy_id=key, strategy_version='v1', directory='wtpy_demos/'+engine)
    version = store.publish(config | dict(
        wt_credentials_file=str(credentials), strategy_root=str(root), wt_python=sys.executable,
        strategies={'mock-sim':registration}, connections={'strategy':generation},
        storage_root=str(storage), calendar_file=str(calendar)), previous)
    generated = read(store.config/str(version)/'guanheng.local.json')
    settings = ConsoleSettings(**dict(generated, backtest_archive_root=str(tmp_path/'archive')))

    def runtime_info(path, _stubs):
        assert path == connection/'client.json'
        return dict(role='business', api_version=2, capabilities=['bound_commands'], source_id='fixture',
                    agent_ready=True, process_generation='proc', account=dict(
                        binding_id='mock', active_trade_route='local_paper', route_epoch='1',
                        paper_ledger_generation='ledger', route_committed=True, writes_enabled=True))

    manager = Manager(store, private_root(tmp_path, mock=True), runtime_info=runtime_info)
    with ManagerServer(0, manager) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        children = []
        try:
            for name, value in manager.web_env(version).items():
                monkeypatch.setenv(name, value)
            with TestClient(create_app(settings), base_url='http://localhost', client=('127.0.0.1', 3000),
                            headers={'origin':'http://localhost'}) as client:
                yield client, demos, children, manager
        finally:
            server.shutdown()
            worker.join()
            for child in children:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=4)


@pytest.mark.parametrize('engine,key,param,value', [('cta','dual_thrust_etf','days',8),('hft','hft_if','freq',3)])
def test_defaults_custom_entry_and_effective_parameters(deployment, tmp_path, monkeypatch, engine,key,param,value):
    client, demos, children, manager = deployment
    folder = demos/engine
    file = folder/'strategy.json'
    spec = json.loads(file.read_bytes())
    # 覆盖入口 / 缺省入口均需经过同一真实入口逻辑。
    mode = 'backtest' if engine == 'cta' else 'online'
    other = 'online' if engine == 'cta' else 'backtest'
    custom = 'custom.py'
    (folder/spec[mode]['entry']).rename(folder/custom)
    spec[mode]['entry'] = custom
    default_entry = spec[other].pop('entry')
    spec['backtest']['market_data']['storage_root'] = 'private-directory'
    file.write_text(json.dumps(spec))
    choices = {c['id']:c for c in client.get('/v1/ui/backtest-jobs').json()}
    assert choices[key]['entry'] == (custom if mode == 'backtest' else default_entry)
    assert choices[key]['parameters'][param]['type'] == 'integer'
    assert choices[key]['market_data'] == {'mode': 'sample_csv'}
    options = dict(strategy=key, instruments=['TEST.CODE'], benchmarks=['REF1','REF2'], parameters={param:value})
    backtest = dict(options,start=spec['backtest']['start'],end=spec['backtest']['end'])
    if engine == 'cta':
        backtest['slippage'] = {'value':3,'unit':'bps'}
    url = '/v1/ui/backtest-jobs/' + str(uuid4())
    assert client.put(url,json=backtest).status_code == 200
    job = eventually(client, url, 'completed')
    archive, = (tmp_path/'archive'/key).glob('*/run-settings.json')
    saved = json.loads(archive.read_bytes())
    assert saved['parameters'][param] == value
    entry, = client.get('/v1/ui/backtest/archive-summaries').json()['runs']
    assert entry['run_id'] == job['run_id']
    report_url = '/v1/ui/backtest/archive/'+job['run_id']+'/wtpy'
    query = dict(receipt_sha256=entry['receipt_sha256'])
    report = client.get(report_url, params=query).json()
    assert report['strategy'] == entry['summary']['strategy'] == dict(id=key, version='v1')
    assert report['native_engine'] == engine.upper()
    assert report['provenance']['parameters'] == saved['parameters']
    assert report['provenance']['kind'] == ('local_csv' if engine == 'cta' else 'local_archive')
    assert report['source'] == ('WT 示例 CSV' if engine == 'cta' else 'WT 示例逐笔 DSB')
    assert 'private-directory' not in json.dumps(report)
    # 旧设置可恢复版本与参数，未发布的来源保持未知。设置原件变化须令旧分页摘要失效。
    del saved['replay']
    saved['strategy_version'] = 'v0'
    archive.write_text(json.dumps(saved))
    assert client.get(report_url, params=query).status_code == 409
    legacy, = client.get('/v1/ui/backtest/archive-summaries').json()['runs']
    old = client.get(report_url, params=dict(receipt_sha256=legacy['receipt_sha256'])).json()
    assert old['strategy']['version'] == 'v0' and old['provenance']['parameters'][param] == value
    assert old['source'] == '未记录' and old['provenance']['kind'] == 'unspecified'
    capture = tmp_path/'capture.json'
    def check_capture(edited, code="TEST.CODE"):
        seen = json.loads(capture.read_bytes())
        assert any(k == '__'+param+'__' and v == edited for k,v in seen['attributes'].items())
        assert any(k.endswith('__code__') and v == code for k,v in seen['attributes'].items())
        return seen
    if engine == 'cta':
        assert check_capture(value)['options'] == dict(slippage=3,isRatioSlp=True)
    else:
        check_capture(value)
    groups, watches, mutations = {}, {}, []
    def mock_post(self, route, body, deadline):
        if route == 'login': return {}
        if route == 'qrygrp': return {'groups': list(groups.values())}
        if route == 'qrymons': return {'schedules': watches}
        gid = body.get('groupid','mock-sim')
        if route == 'qrymon':
            if gid not in groups:
                raise ValueError('组合不存在')
            return {'config':watches.get(gid)}
        mutations.append(route)
        if route == 'addgrp':
            groups[gid] = dict(body, id=gid,running=False)
        elif route == 'cfgmon':
            watches[gid] = body['config']
        elif route == 'startgrp':
            w = watches[gid]
            # 跟随原版 WatchDog 的 argv 拆分方式，只执行临时目录中的替身引擎。
            child = subprocess.Popen([w['path'], *w['param'].split(' ')], cwd=w['folder'])
            children.append(child)
            status = tmp_path/'runs'/json.loads((Path(w['folder'])/w['param'].split()[-1]).read_bytes())['run_id']/'status.json'
            deadline = monotonic()+4
            while child.poll() is None and monotonic() < deadline and not (status.is_file() and capture.exists()):
                sleep(.02)
            assert child.poll() is None and status.is_file() and capture.exists()
            # 原生 qrygrp 只补 running。Windows venv 返回的是启动器 PID，
            # 策略进程的身份由 process.json 和心跳共同提供。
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
    route = CONTROL+'/preview'
    online = dict(options,group_id='mock-sim',tab_id=uuid4().hex, instruments=['SSE.STK.600000'])
    assert control.demo_manifest(demos.parent, key, 'online').describe()['instruments'] == ['SSE.ETF.510300']
    assert client.post(route,json=dict(online,group_id='unknown')).status_code == 403
    assert client.post(route,json=dict(online,parameters={'unknown':1})).status_code == 422
    assert client.post(route,json=dict(online,parameters={param:True})).status_code == 422
    if engine == 'cta':
        assert client.post(route,json=dict(online,parameters={'isForStk':False})).status_code == 422
    assert not mutations
    file.write_text(json.dumps(dict(spec, online={'entry':'../unsafe.py'})))
    assert client.post(route,json=online).status_code == 409
    assert not mutations
    file.write_text(json.dumps(spec))
    groups['mock-sim'] = dict(id='mock-sim',info='manual',running=False)
    assert client.post(route,json=online).json()['blockers']
    groups.clear()
    capture.unlink()
    command, started = confirm(client, online)
    assert mutations == ['addgrp','cfgmon','startgrp']
    seen = check_capture(value, 'SSE.STK.600000')
    assert seen['config']['parsers'][0]['module'] == 'ParserQmtProxy'
    trader, = seen['config']['traders']
    assert trader['run_id'] == started['run_id']
    assert trader['expected'] == dict(source_id='fixture',binding_id='mock',active_trade_route='local_paper',
                                      route_epoch=1,paper_ledger_generation='ledger')
    assert client.get(CONTROL).json()['current_run']['state'] == 'running'
    groups['mock-sim']['pid'] = os.getpid()
    assert client.get(CONTROL).json()['current_run']['target_conflict']
    del groups['mock-sim']['pid']
    assert trader['module'] == 'TraderQmtProxy' and trader['writes_enabled'] is False
    assert trader['binding_id'] == 'mock' and not seen['loader']
    if engine == 'hft':
        assert seen['options']['trader'] == trader['id']
        assert seen['attributes']['__observe_only__'] and seen['attributes']['__stock_lot__'] == 100
    else:
        assert seen['config']['executers'] == []
        assert Path(seen['config']['data']['store']['his_path']) == tmp_path/'market-data/history/his'
    watch = watches['mock-sim']
    assert Path(groups['mock-sim']['path']) == Path(trader['state_db']).parent
    assert groups['mock-sim']['path'] != watch['folder']
    assert NativeWtMonitor._registered_settings(groups['mock-sim'], watch)['parameters'][param] == value
    # Web 重启后，只有与持久化启动操作完全匹配的登记才可接回。
    original = client.app.state.strategy_control
    reopened = StrategyControl(original.settings, NativeWtMonitor(original.monitor.config_path),
                               original.admission, None, runs_root=original.runs_root)
    assert reopened.current_run(monotonic()+2)['state'] == 'running'
    argument = watch['param']
    previous = folder/argument.split()[-1]
    changed = json.loads(previous.read_bytes()) | {'descriptor_digest': 'f'*64}
    raw = json.dumps(changed, sort_keys=True).encode()
    replacement = previous.with_name(sha256(b'mock-sim/'+raw).hexdigest()+'.json')
    replacement.write_bytes(raw)
    watch['param'] = argument.replace(previous.name, replacement.name)
    conflict = reopened.current_run(monotonic()+2)
    assert conflict['state'] == 'unknown' and conflict['target_conflict']
    watch['param'] = argument
    assert watch['path'] == sys.executable
    assert watch['param'].split()[0] == (custom if mode=='online' else default_entry)
    assert client.post(CONTROL,json=command).json() == started
    assert mutations.count('startgrp') == 1
    updated = dict(online,parameters={param:value+1})
    assert client.post(route,json=updated).json()['blockers']
    stop = dict(group_id='mock-sim', action='stop', run_id=started['run_id'], operation_id=uuid4().hex)
    assert client.post(CONTROL, json=stop).status_code == 200
    eventually(client, CONTROL+'/operations/'+stop['operation_id'], 'succeeded')
    def stopped_report(request):
        report = json.loads((tmp_path/'runs'/request['run_id']/'status.json').read_bytes())
        assert report['runtime_state'] == 'stopping' and report['stop_ready']
        assert report['stop_operation_id'] == request['operation_id']

    stopped_report(stop)
    private = folder/'online.local.json'
    deployment = dict(json.loads(private.read_bytes()), enable_execution=True)
    if engine == 'cta':
        storage = tmp_path/'storage'
        for path in ('history/his', 'work/market'):
            (storage/path).mkdir(parents=True)
        calendar = storage/'calendar.json'
        calendar.write_text('{}')
        deployment['market_data'] = dict(mode='wt_local', adjustment='none',
            storage_root=str(storage), calendar_file=str(calendar))
    private.write_text(json.dumps(deployment))
    capture.unlink()
    _, second = confirm(client, updated)
    assert second['run_id'] != started['run_id']
    seen = check_capture(value+1, 'SSE.STK.600000')
    assert seen['config']['traders'][0]['writes_enabled']
    if engine == 'cta':
        executor, = seen['config']['executers']
        assert executor['trader'] == 'qmt' and executor['policy']['default']['lots'] == 100
        assert not seen['loader']
        assert Path(seen['config']['data']['store']['his_path']) == storage/'history/his'
    else:
        assert not seen['attributes']['__observe_only__']

    # 模拟 WatchDog 重启后丢失活跃 PID。先让 Web 独立核验退出证据，
    # 在它确认已停止之前不调用 poll/wait 回收测试子进程。
    groups['mock-sim'].update(running=False, pid=0)
    child = children[-1]
    assert identity(child.pid) is not None
    assert client.get(CONTROL).json()['current_run']['state'] != 'stopped'
    orphan = dict(stop, run_id=second['run_id'], operation_id=uuid4().hex)
    assert client.post(CONTROL, json=orphan).status_code == 200
    eventually(client, CONTROL+'/operations/'+orphan['operation_id'], 'succeeded')
    stopped_report(orphan)
    assert mutations.count('stopgrp') == 1
    assert identity(child.pid) is None
    assert child.wait(timeout=2) == 0


def test_eight_etf_settings_and_private_deployment(tmp_path, monkeypatch):
    from guanheng_app.strategy_manifest import RunOptions
    source = Path(ConsoleSettings().strategy_root)/'strategy_v1_wtpy'
    target = tmp_path/'strategy_v1_wtpy'
    target.mkdir()
    for filename in ('strategy.json','run.py','runBT.py'):
        shutil.copyfile(source/filename, target/filename)
    groups = []
    monkeypatch.setattr(NativeWtMonitor,'start_selected',
        lambda self, deadline, group, manifest, values, exe: groups.append(values) or {'group_id':group})
    (tmp_path/'monitor.json').write_text(json.dumps(dict(group_id='mock',allow_group_control=True)))
    monkeypatch.setattr(NativeWtMonitor, 'registration', lambda self, deadline: dict(
        group_id='mock', registered=bool(groups), running=bool(groups),
        snapshot=dict(settings=groups[-1], run_id=groups[-1]['run_id']) if groups else None))
    config = ConsoleSettings(strategy_root=str(tmp_path), runs_root=str(tmp_path/'runs'),
                             native_wt_monitor_config=str(tmp_path/'monitor.json'))
    with TestClient(create_app(config), base_url='http://localhost',client=('127.0.0.1',3000),
                    headers={'origin':'http://localhost'}) as client:
        for mode in ('online','backtest'):
            manifest = control.demo_manifest(tmp_path, 'resonance_v1', mode)
            assert len(manifest.describe()['instruments']) == 8 and manifest.describe()['fixed_instruments']
            with pytest.raises(ValueError):
                manifest.settings(RunOptions(instruments=['SSE.ETF.510300']))
            with pytest.raises(ValueError):
                manifest.settings(RunOptions(parameters={'capital':5, 'fee_reserve':5}))
        client.app.state.strategy_control.preflight = preflight(tmp_path, tmp_path)
        client.app.state.strategy_control.config_version = 1
        request = dict(group_id='mock', tab_id=uuid4().hex, strategy='resonance_v1', parameters={'capital':750000})
        assert client.post(CONTROL+'/preview',json=request).json()['blockers'] and not groups
        (target/'online.local.json').write_text('{}')
        confirm(client, request)
        assert groups[0]['entry']=='run.py' and groups[0]['parameters']['capital']==750000


def test_strategy_root_requires_an_absolute_path(tmp_path):
    config = tmp_path/'guanheng.local.json'
    config.write_text('{"strategy_root":"strategies"}')
    with pytest.raises(SettingsFileError, match='strategy_root'):
        ConsoleSettings.load(config)


@pytest.mark.parametrize('rule', ['ma', 'breakout'])
def test_cta_signal_lab_accepts_online_lot_without_setting_positions(monkeypatch, rule):
    import importlib.util
    from types import SimpleNamespace
    from unittest.mock import Mock

    module_path = Path(ConsoleSettings().strategy_root)/'wtpy_demos/cta_signal_lab/strategy.py'
    spec = importlib.util.spec_from_file_location('cta_signal_lab_for_test', module_path)
    module = importlib.util.module_from_spec(spec)
    class StrategyBase:
        def __init__(self, name):
            self._name = name

        def name(self):
            return self._name

    monkeypatch.setitem(sys.modules, 'wtpy', SimpleNamespace(BaseCtaStrategy=StrategyBase))
    spec.loader.exec_module(module)
    code = 'SSE.ETF.510300'
    settings = {'instance_name': rule, 'instruments': [code],
                'parameters': {'rule': rule, 'days': 2, 'period': 'd1', 'barCnt': 3}}
    strategy = module.create_strategy(settings, lot=100)
    ctx = Mock()
    ctx.stra_get_bars.return_value = SimpleNamespace(closes=[1, 2, 5], highs=[2, 3, 6])
    strategy.on_calculate(ctx)
    ctx.stra_log_text.assert_called_once_with(f'{rule} {rule}: close=5.0000, signal=1')
    ctx.stra_set_position.assert_not_called()


@pytest.mark.parametrize('code', ['SSE.STK.600000', 'SZSE.ETF.159915'])
def test_hft_cash_orders_use_sellable_position_and_own_orders(monkeypatch, code):
    import importlib.util
    from types import SimpleNamespace
    from unittest.mock import Mock

    module_path = Path(ConsoleSettings().strategy_root)/'wtpy_demos/hft/HftStraDemo.py'
    spec = importlib.util.spec_from_file_location('hft_demo_for_test', module_path)
    module = importlib.util.module_from_spec(spec)
    class StrategyBase:
        def __init__(self, name):
            self.name = name
    monkeypatch.setitem(sys.modules, 'wtpy', SimpleNamespace(BaseHftStrategy=StrategyBase, HftContext=object))
    spec.loader.exec_module(module)
    ctx = Mock()
    ctx.stra_get_comminfo.return_value = SimpleNamespace(pricetick=.01)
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
