"""通过页面的 HTTP 入口只运行测试策略与本机假柜台。"""
import json
import os
from pathlib import Path
import sys
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from guanheng_app.app import create_app
from guanheng_app.settings import ConsoleSettings
from guanheng_app import backtest_jobs


def browser(settings):
    return TestClient(create_app(settings), base_url='http://localhost', client=('127.0.0.1', 50123),
                      headers={'origin':'http://localhost'})


def wait_report(client, url):
    deadline = monotonic()+60
    while monotonic() < deadline:
        job = client.get(url).json()
        if job['state'] in ('completed', 'failed'):
            return job
        sleep(.1)
    pytest.fail(f'任务未结束 {job}')


def test_interpreter_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('GUANHENG_WTPY_PYTHON', '/old/env/python')
    assert ConsoleSettings.load().backtest_python == '/old/env/python'
    path = tmp_path/'guanheng.local.json'
    path.write_text(json.dumps({'backtest_python': sys.executable}), encoding='utf-8-sig')
    assert backtest_jobs.BacktestJobs(ConsoleSettings.load()).python == sys.executable

    alternate = tmp_path/'other.json'
    alternate.write_text('{"backtest_python":""}')
    monkeypatch.setattr(backtest_jobs, 'find_spec', lambda name: None)
    jobs = backtest_jobs.BacktestJobs(ConsoleSettings.load(alternate))
    assert jobs.python == sys.executable
    assert '未安装 wtpy' in jobs.availability('dual_thrust_etf')

    alternate.write_text('{"backtest_python":"missing/python"}')
    assert '路径无效' in backtest_jobs.BacktestJobs(ConsoleSettings.load(alternate)).availability('hft_if')
    for invalid in ('', '[]', '{"wrong_key":"private_value"}'):
        alternate.write_text(invalid)
        with pytest.raises(ValueError, match='other.json') as error:
            ConsoleSettings.load(alternate)
        assert 'private_value' not in str(error.value)
    alternate.unlink()
    with pytest.raises(ValueError, match='找不到'):
        ConsoleSettings.load(alternate)


def test_page_runs_registered_script_and_opens_its_exact_report(tmp_path, monkeypatch):
    source = Path(ConsoleSettings().strategy_root)
    tree = tmp_path/'strategies'
    demo = tree/'wtpy_demos/cta'
    demo.mkdir(parents=True)
    (tree/'wtpy_demos/common').mkdir()
    (tree/'wtpy_demos/storage').mkdir()
    (tree/'backtest_paths.py').write_bytes((source/'backtest_paths.py').read_bytes())
    for filename in ('DualThrust.py','strategy.py','configbt.yaml'):
        (demo/filename).touch()
    (demo/'strategy.json').write_bytes((source/'wtpy_demos/cta/strategy.json').read_bytes())
    (demo/'runBT.py').write_text("""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backtest_paths import backtest_run
assert sys.argv[1:5] == ['--start','2019-01-02','--end','2019-01-08']
assert sys.argv[5] == '--settings'
import json
assert json.loads(Path(sys.argv[6]).read_bytes())['parameters']['days'] == 30
with backtest_run('dual_thrust_etf') as run:
    out = run/'dual_thrust_etf'
    out.mkdir()
    (out/'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\\n20190108,100,0,100,0\\n')
    (out/'trades.csv').write_text('code,time,direct,action,price,qty,tag,fee,barno\\n')
""")
    root = tmp_path/'results'
    (tmp_path/'wtpy.py').touch()
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('GUANHENG_WTPY_PYTHON', raising=False)
    (tmp_path/'guanheng.local.json').write_text(json.dumps({'backtest_archive_root': str(root), 'strategy_root': str(tree)}))
    settings = ConsoleSettings.load()
    assert settings.backtest_python == ''
    url = '/v1/ui/backtest-jobs/'+str(uuid4())
    body = dict(strategy='dual_thrust_etf',start='2019-01-02',end='2019-01-08')
    with browser(settings) as client:
        assert client.put(url,json=body,headers={'origin':'http://other.test'}).status_code == 403
        assert client.put(url,json={**body,'strategy':'../run.py'}).status_code == 422
        assert client.put(url,json={**body,'end':'2018-12-01'}).status_code == 422
        assert client.put(url,json=body).status_code == 200
        assert client.put(url,json=body).status_code == 200
        assert client.put(url,json={**body,'end':'2019-02-01'}).status_code == 409
        job = wait_report(client,url)
        assert job['state'] == 'completed'
        entry, = client.get('/v1/ui/backtest/archive-summaries').json()['runs']
        assert entry['run_id'] == job['run_id']
        report = client.get('/v1/ui/backtest/archive/'+job['run_id']+'/wtpy',
                            params={'receipt_sha256':entry['receipt_sha256']})
        assert report.json()['points'] == [['20190108','100']]
        bad = '/v1/ui/backtest-jobs/'+str(uuid4())
        assert client.put(bad,json={**body,'end':'2019-01-07'}).status_code == 200
        assert wait_report(client,bad)['state']=='failed'
    with browser(settings) as reopened:
        assert reopened.get(url).json()==job


@pytest.mark.parametrize('strategy,start,end',[('dual_thrust_etf','2019-01-02','2019-01-08'),
                                             ('hft_if','2021-01-04','2021-01-04')])
def test_installed_native_engine_through_web(tmp_path, strategy, start, end):
    interpreter=os.environ.get('WTPY_TEST_PYTHON')
    if not interpreter:
        pytest.skip('设置 WTPY_TEST_PYTHON 可用本机 wtpy 执行离线回放')
    settings = ConsoleSettings(backtest_archive_root=str(tmp_path),backtest_python=interpreter)
    with browser(settings) as client:
        url='/v1/ui/backtest-jobs/'+str(uuid4())
        choice, = [item for item in client.get('/v1/ui/backtest-jobs').json() if item['id'] == strategy]
        assert choice['market_data'] == {'mode': 'sample_csv'}
        assert choice['strategy_version'] == 'v1'
        assert client.put(url,json=dict(strategy=strategy, strategy_version='v1', start=start,end=end)).status_code==200
        job=wait_report(client,url)
        assert job['state']=='completed'
        entry,=client.get('/v1/ui/backtest/archive-summaries').json()['runs']
        assert entry['run_id']==job['run_id']
        report=client.get('/v1/ui/backtest/archive/'+job['run_id']+'/wtpy',
                          params={'receipt_sha256':entry['receipt_sha256']}).json()
        days=[r['date'] for r in report['funds']]
        assert days[0]==start.replace('-','') and days[-1]==end.replace('-','')
        assert report['strategy'] == entry['summary']['strategy'] == dict(id=strategy, version='v1')
        assert report['initial_capital_cny'] is None
        assert report['configuration']['start'] == int(days[0]+'0930')
        assert report['configuration']['end'] == int(days[-1]+'1500')
        assert report['provenance']['parameters'] == {k: f['default'] for k, f in choice['parameters'].items()}
        if strategy == 'dual_thrust_etf':
            assert report['native_engine'] == 'CTA' and len(days) == 5 and report['trades']['total'] == 80
            assert (report['provenance']['kind'], report['source']) == ('local_csv', 'WT 示例 CSV')
        else:
            assert report['native_engine'] == 'HFT'
            assert (report['provenance']['kind'], report['source']) == ('local_archive', 'WT 示例逐笔 DSB')
