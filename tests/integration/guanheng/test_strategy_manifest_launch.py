"""页面请求到示例构造函数的离线联测；引擎与 WatchDog 均为测试替身。"""
import json
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from guanheng_app import wt_run_control as control
from guanheng_app.app import create_app
from guanheng_app.native_wt_monitor import NativeWtMonitor
from guanheng_app.settings import ConsoleSettings, SettingsFileError


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    original = Path(ConsoleSettings().strategy_root)
    root = tmp_path/'strategies'
    demos = root/'wtpy_demos'
    for engine in ('cta', 'hft'):
        shutil.copytree(original/'wtpy_demos'/engine, demos/engine)
    shutil.copytree(original/'wtpy_demos/common', demos/'common')
    shutil.copyfile(original/'wtpy_demos/qmt_online.py', demos/'qmt_online.py')
    (demos/'storage').mkdir()
    # 临时原生库仅用于加载/路径检查，交易连接和引擎都是替身。
    lib = tmp_path/"qmt-fixture.mock"
    lib.touch()
    pc = dict(endpoint='localhost:1', timeout_ms=100)
    for key in ('ca_file','cert_file','key_file','client_id_file'):
        pc[key] = key
        (tmp_path/key).write_text(key)
    (tmp_path/'client.json').write_text(json.dumps(pc))
    for engine in ('cta','hft'):
        (demos/engine/'online.local.json').write_text(json.dumps(dict(
            client=str(tmp_path/'client.json'), binding_id='mock', sdk_library=str(lib),
            parser_library=str(lib), trader_library=str(lib), stubs=str(tmp_path),
            holidays=str(demos/'common/holidays.json'))))
    shutil.copyfile(original/'backtest_paths.py', root/'backtest_paths.py')
    # 替身模块只放入本测试创建的子进程 Python 路径。
    fake = tmp_path/'fake'
    fake.mkdir()
    (fake/'sitecustomize.py').write_text(
        "import ctypes\noriginal=ctypes.CDLL\nctypes.CDLL=lambda name,*a,**k: object() if str(name).endswith('.mock') else original(name,*a,**k)\n"
    )
    (fake/'numpy.py').touch()
    for pkg in ('sdk', 'history'):
        (fake/pkg).mkdir()
        (fake/pkg/'__init__.py').touch()
    (fake/'sdk/python_client.py').write_text('class Client:\n def __init__(self,p): pass\n def close(self): pass\n')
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
    def commitConfig(self): pass
    def record(self, strategy, **options):
        self.strategy = strategy
        Path(os.environ['MOCK_CAPTURE']).write_text(json.dumps(dict(attributes=vars(strategy),options=options,config=getattr(self,"config",None),loader=getattr(self,"loader",False))))
    set_hft_strategy = set_cta_strategy = add_cta_strategy = add_hft_strategy = record
    def run(self, *_): raise SystemExit(0)
    def run_backtest(self):
        result = Path(self.kw['outDir'])/self.strategy.name()
        result.mkdir()
        (result/'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\\n20210104,0,0,0,0\\n')
    def release_backtest(self): pass
WtBtEngine = WtEngine
""")
    monkeypatch.setenv('PYTHONPATH', str(fake))
    monkeypatch.setenv('MOCK_CAPTURE', str(tmp_path/'capture.json'))
    config = tmp_path/'monitor.json'
    config.write_text(json.dumps(dict(endpoint='http://localhost:1', loginid='mock', password='mock',
                                      group_id='mock-sim', allow_group_control=True)))
    deployment_config = tmp_path/'guanheng.local.json'
    deployment_config.write_text(json.dumps(dict(
        strategy_root=str(root), native_wt_monitor_config=str(config),
        backtest_python=sys.executable, backtest_archive_root=str(tmp_path/'archive'))))
    settings = ConsoleSettings.load(deployment_config)
    with TestClient(create_app(settings), base_url='http://localhost', client=('127.0.0.1', 3000),
                    headers={'origin':'http://localhost'}) as client:
        yield client, demos


@pytest.mark.parametrize('engine,key,param,value', [('cta','dual_thrust_etf','days',8),('hft','hft_if','freq',3)])
def test_defaults_custom_entry_and_effective_parameters(deployment, tmp_path, monkeypatch, engine,key,param,value):
    client, demos = deployment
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
    file.write_text(json.dumps(spec))
    choices = {c['id']:c for c in client.get('/v1/ui/backtest-jobs').json()}
    assert choices[key]['entry'] == (custom if mode == 'backtest' else default_entry)
    assert choices[key]['parameters'][param]['type'] == 'integer'
    options = dict(strategy=key, instruments=['TEST.CODE'], benchmarks=['REF1','REF2'], parameters={param:value})
    backtest = dict(options,start=spec['backtest']['start'],end=spec['backtest']['end'])
    if engine == 'cta':
        backtest['slippage'] = {'value':3,'unit':'bps'}
    url = '/v1/ui/backtest-jobs/' + str(uuid4())
    assert client.put(url,json=backtest).status_code == 200
    from time import monotonic, sleep
    deadline = monotonic()+10
    while client.get(url).json()['state'] == 'running' and monotonic() < deadline:
        sleep(.05)
    assert client.get(url).json()['state'] == 'completed'
    archive, = (tmp_path/'archive'/key).glob('*/run-settings.json')
    assert json.loads(archive.read_bytes())['parameters'][param] == value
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
        if route == 'qrymon': return {'config':watches.get(gid)}
        mutations.append(route)
        if route == 'addgrp':
            groups[gid] = dict(body, id=gid,running=False)
        elif route == 'cfgmon':
            watches[gid] = body['config']
        elif route == 'startgrp':
            w = watches[gid]
            # 跟随原版 WatchDog 的 argv 拆分方式，只执行临时目录中的替身引擎。
            subprocess.run([w['path'], *w['param'].split(' ')], cwd=w['folder'], check=True, timeout=5)
            groups[gid]['running'] = True
        elif route == 'stopgrp':
            groups[gid]['running'] = False
        else:
            pytest.fail(route)
        return {}
    monkeypatch.setattr(NativeWtMonitor, '_post', mock_post)
    route = '/v1/ui/strategy-control'
    online = dict(options,group_id='mock-sim',action='start', instruments=['SSE.STK.600000'])
    assert control.demo_manifest(demos.parent, key, 'online').describe()['instruments'] == ['SSE.ETF.510300']
    assert client.post(route,json=dict(online,group_id='unknown')).status_code == 403
    assert client.post(route,json=dict(online,parameters={'unknown':1})).status_code == 422
    assert client.post(route,json=dict(online,parameters={param:True})).status_code == 422
    if engine == 'cta':
        assert client.post(route,json=dict(online,parameters={'isForStk':False})).status_code == 422
    assert not mutations
    file.write_text(json.dumps(dict(spec, online={'entry':'../unsafe.py'})))
    assert client.post(route,json=online).status_code == 503
    assert not mutations
    file.write_text(json.dumps(spec))
    groups['mock-sim'] = dict(id='mock-sim',info='manual',running=False)
    assert client.post(route,json=online).status_code == 409
    groups.clear()
    capture.unlink()
    response = client.post(route,json=online)
    assert response.status_code == 200, response.text
    assert mutations == ['addgrp','cfgmon','startgrp']
    seen = check_capture(value, 'SSE.STK.600000')
    assert seen['config']['parsers'][0]['module'] == 'ParserQmtProxy'
    trader, = seen['config']['traders']
    assert trader['module'] == 'TraderQmtProxy' and trader['writes_enabled'] is False
    assert trader['binding_id'] == 'mock' and seen['loader'] == (engine == 'cta')
    if engine == 'hft':
        assert seen['options']['trader'] == trader['id']
        assert seen['attributes']['__observe_only__'] and seen['attributes']['__stock_lot__'] == 100
    else:
        assert seen['config']['executers'] == []
    watch = watches['mock-sim']
    assert NativeWtMonitor._registered_settings(groups['mock-sim'], watch)['parameters'][param] == value
    assert watch['path'] == sys.executable
    assert watch['param'].split()[0] == (custom if mode=='online' else default_entry)
    assert client.post(route,json=online).status_code == 200
    assert mutations.count('startgrp') == 1
    updated = dict(online,parameters={param:value+1})
    assert client.post(route,json=updated).status_code == 409
    assert client.post(route,json=dict(group_id='mock-sim',action='stop')).status_code == 200
    private = folder/'online.local.json'
    private.write_text(json.dumps(dict(json.loads(private.read_bytes()), enable_execution=True)))
    assert client.post(route,json=updated).status_code == 200
    seen = check_capture(value+1, 'SSE.STK.600000')
    assert seen['config']['traders'][0]['writes_enabled']
    if engine == 'cta':
        executor, = seen['config']['executers']
        assert executor['trader'] == 'qmt' and executor['policy']['default']['lots'] == 100
    else:
        assert not seen['attributes']['__observe_only__']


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
    config = ConsoleSettings(strategy_root=str(tmp_path), native_wt_monitor_config=str(tmp_path/'monitor.json'))
    with TestClient(create_app(config), base_url='http://localhost',client=('127.0.0.1',3000),
                    headers={'origin':'http://localhost'}) as client:
        for mode in ('online','backtest'):
            manifest = control.demo_manifest(tmp_path, 'resonance_v1', mode)
            assert len(manifest.describe()['instruments']) == 8 and manifest.describe()['fixed_instruments']
            with pytest.raises(ValueError):
                manifest.settings(RunOptions(instruments=['SSE.ETF.510300']))
            with pytest.raises(ValueError):
                manifest.settings(RunOptions(parameters={'capital':5, 'fee_reserve':5}))
        request = dict(group_id='mock', action='start',strategy='resonance_v1', parameters={'capital':750000})
        route = '/v1/ui/strategy-control'
        assert client.post(route,json=request).status_code == 503 and not groups
        (target/'online.local.json').write_text('{}')
        assert client.post(route,json=request).status_code == 200
        assert groups[0]['entry']=='run.py' and groups[0]['parameters']['capital']==750000


def test_strategy_root_requires_an_absolute_path(tmp_path):
    config = tmp_path/'guanheng.local.json'
    config.write_text('{"strategy_root":"strategies"}')
    with pytest.raises(SettingsFileError, match='strategy_root'):
        ConsoleSettings.load(config)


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
