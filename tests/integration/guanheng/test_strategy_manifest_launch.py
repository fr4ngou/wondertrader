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
from guanheng_app.settings import ConsoleSettings


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    original = control.STRATEGIES
    root = tmp_path/'strategies'
    demos = root/'wtpy_demos'
    for engine in ('cta', 'hft'):
        shutil.copytree(original/'wtpy_demos'/engine, demos/engine)
    for folder in ('common','storage'):
        (demos/folder).mkdir()
    shutil.copyfile(original/'backtest_paths.py', root/'backtest_paths.py')
    monkeypatch.setattr(control, 'STRATEGIES', root)
    # 替身模块只放入本测试创建的子进程 Python 路径。
    fake = tmp_path/'fake'
    fake.mkdir()
    (fake/'numpy.py').touch()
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
    def init(self,*args): pass
    def configBacktest(self, start, end): self.dates = [start, end]
    def commitConfig(self): pass
    def record(self, strategy, **options):
        self.strategy = strategy
        Path(os.environ['MOCK_CAPTURE']).write_text(json.dumps(dict(attributes=vars(strategy),options=options)))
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
    settings = ConsoleSettings(native_wt_monitor_config=str(config), backtest_python=sys.executable,
                               backtest_archive_root=str(tmp_path/'archive'))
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
    def check_capture(edited):
        seen = json.loads(capture.read_bytes())
        assert any(k == '__'+param+'__' and v == edited for k,v in seen['attributes'].items())
        assert any(k.endswith('__code__') and v == 'TEST.CODE' for k,v in seen['attributes'].items())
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
    online = dict(options,group_id='mock-sim',action='start')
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
    check_capture(value)
    watch = watches['mock-sim']
    assert NativeWtMonitor._registered_settings(groups['mock-sim'], watch)['parameters'][param] == value
    assert watch['path'] == sys.executable
    assert watch['param'].split()[0] == (custom if mode=='online' else default_entry)
    assert client.post(route,json=online).status_code == 200
    assert mutations.count('startgrp') == 1
    updated = dict(online,parameters={param:value+1})
    assert client.post(route,json=updated).status_code == 409
    assert client.post(route,json=dict(group_id='mock-sim',action='stop')).status_code == 200
    assert client.post(route,json=updated).status_code == 200
    check_capture(value+1)


def test_eight_etf_settings_and_private_deployment(tmp_path, monkeypatch):
    from guanheng_app.strategy_manifest import RunOptions
    source = control.STRATEGIES/'strategy_v1_wtpy'
    target = tmp_path/'strategy_v1_wtpy'
    target.mkdir()
    for filename in ('strategy.json','run.py','runBT.py'):
        shutil.copyfile(source/filename, target/filename)
    monkeypatch.setattr(control, 'STRATEGIES', tmp_path)
    groups = []
    monkeypatch.setattr(NativeWtMonitor,'start_selected',
        lambda self, deadline, group, manifest, values, exe: groups.append(values) or {'group_id':group})
    config = ConsoleSettings(native_wt_monitor_config=str(tmp_path/'monitor.json'))
    with TestClient(create_app(config), base_url='http://localhost',client=('127.0.0.1',3000),
                    headers={'origin':'http://localhost'}) as client:
        for mode in ('online','backtest'):
            manifest = control.demo_manifest('resonance_v1',mode)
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
