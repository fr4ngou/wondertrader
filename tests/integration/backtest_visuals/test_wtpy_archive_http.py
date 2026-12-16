"""观衡 HTTP 从已完成 wtpy 原件提供精确资金净值和原顺序成交页。"""
from hashlib import sha256
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from guanheng_app.app import create_app
from guanheng_app.settings import ConsoleSettings


def example(root, trade_lines=None):
    run = root / ('a' * 32)
    run.mkdir()
    funds = ['date,closeprofit,positionprofit,dynbalance,fee',
             '20260105,3.000,-2.50,-0.50013,1.00013', '20260106,3,5.5,7.49987,1.00013']
    trades = ['code,time,direct,action,price,qty,tag,fee,barno'] + (
        ['SSE.510300,202601051000,LONG,OPEN,2.500,100,x,1.00013,2',
         'SSE.510300,202601051000,LONG,CLOSE,3.00,100,,0,2'] if trade_lines is None else trade_lines)
    evidence = {}
    for name, lines in [('funds.csv', funds), ('trades.csv', trades)]:
        raw = ('\r\n'.join(lines) + '\r\n').encode('utf-8-sig')
        (run / name).write_bytes(raw)
        evidence[name] = dict(rows=len(lines) - 1, sha256=sha256(raw).hexdigest())
    receipt = dict(schema='guanheng.wtpy-backtest-archive.v1', run_id=run.name,
                   strategy_id='resonance-regime-v1', strategy_name='resonance_v1', strategy_version='1.2.2',
                   source='qmt_proxy', start=202601050930, end=202601061500,
                   initial_capital_cny='1000.00', retained_sha256='d'*64, porter_sha256='f'*64, files=evidence)
    (run / 'wtpy-completed.json').write_text(json.dumps(receipt), encoding='utf-8')
    return run


def client(root):
    return TestClient(create_app(ConsoleSettings(backtest_archive_root=str(root))), base_url='http://localhost')


def test_wtpy_index_and_paged_native_outputs(tmp_path):
    run = example(tmp_path)
    with client(tmp_path) as app:
        index = app.get('/v1/ui/backtest/source').json()
        assert index['state'] == 'available'
        entry, = app.get('/v1/ui/backtest/archive-summaries').json()['runs']
        receipt = sha256((run / 'wtpy-completed.json').read_bytes()).hexdigest()
        assert entry['scope'] == 'wtpy-native-backtest-v1' and entry['record_count'] == 2
        assert entry['receipt_sha256'] == receipt == entry['report_sha256']
        assert entry['summary']['initial_capital_cny'] == '1000'
        assert entry['summary']['performance']['total_return_pct'] == pytest.approx(0.749987)
        url = f'/v1/ui/backtest/archive/{run.name}/wtpy'
        response = app.get(url, params=dict(receipt_sha256=receipt, limit=1))
        assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
        result = response.json()
        assert result['initial_capital_cny'] == '1000'
        assert result['points'] == [['20260105', '999.49987'], ['20260106', '1007.49987']]
        assert result['funds'][0] == dict(date='20260105', closeprofit='3.000', positionprofit='-2.50',
                                          dynbalance='-0.50013', fee='1.00013')
        assert result['trades'] == dict(total=2, offset=0, items=[dict(index=0, date='20260105',
            time='202601051000', symbol='SSE.510300', side='BUY', direction='LONG', action='OPEN',
            price='2.500', quantity='100', fee_cny='1.00013', tag='x', barno='2')])
        page = app.get(url, params=dict(receipt_sha256=receipt, offset=1, limit=1)).json()['trades']
        assert page['items'][0]['index'] == 1 and page['items'][0]['side'] == 'SELL'
        assert app.get(url, params=dict(receipt_sha256='f'*64)).status_code == 409
        assert app.get(url, params=dict(receipt_sha256=receipt, limit=0)).status_code == 422
        assert app.post(url).status_code == 405


def test_wtpy_zero_native_fills(tmp_path):
    run = example(tmp_path, [])
    with client(tmp_path) as app:
        entry, = app.get('/v1/ui/backtest/archive').json()['runs']
        url = f'/v1/ui/backtest/archive/{run.name}/wtpy'
        assert app.get(url, params=dict(receipt_sha256=entry['receipt_sha256'])).json()['trades'] == dict(
            total=0, offset=0, items=[])


def test_cta_night_fill_keeps_calendar_time_and_next_trading_day(tmp_path, monkeypatch):
    """周五夜盘成交、周一结算，经公共发布器和 HTTP 后仍保持 WT 原始日期。"""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / 'strategies'))
    from wtpy_backtest_archive import publish_result

    native = tmp_path / 'native'
    native.mkdir()
    (native / 'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\n20240415,0,5,4,1\n')
    (native / 'trades.csv').write_text('code,time,direct,action,price,qty,tag,fee,barno\n'
                                      'SHFE.rb.2405,202404122105,LONG,OPEN,3500,1,night,1,1\n')
    archive = tmp_path / 'archive'
    run = publish_result(archive, native, strategy_id='night-cta', strategy_version='1',
                         strategy_name='night', display_name='夜盘样本', initial_capital_cny='10000',
                         start=202404122100, end=202404151500, porter_sha256='f'*64, source='wtpy_callback',
                         provenance=dict(kind='local_csv', snapshot_sha256=None, adjustment='none',
                                         history_start=20240412, history_end=20240415, fees_sha256=None,
                                         parameters={}), expected_days=[20240415])
    with client(archive) as app:
        entry, = app.get('/v1/ui/backtest/archive-summaries').json()['runs']
        response = app.get(f'/v1/ui/backtest/archive/{run.name}/wtpy',
                           params=dict(receipt_sha256=entry['receipt_sha256']))
        assert response.status_code == 200
        report = response.json()
        assert report['points'] == [['20240415', '10004']]
        assert report['trades']['items'][0]['time'] == '202404122105'


@pytest.mark.parametrize('change', ['file', 'count', 'identity', 'link', 'alias'])
def test_wtpy_rejects_unbound_outputs(tmp_path, change):
    run = example(tmp_path)
    proof = run / 'wtpy-completed.json'
    if change in ('count', 'identity'):
        receipt = json.loads(proof.read_bytes())
        if change == 'count':
            receipt['files']['funds.csv']['rows'] += 1
        else:
            receipt['run_id'] = 'e' * 32
        proof.write_text(json.dumps(receipt), encoding='utf-8')
    elif change == 'file':
        path = run / 'funds.csv'
        path.write_bytes(path.read_bytes().replace(b'7.49987', b'7.49986'))
    elif change == 'link':
        path = run / 'trades.csv'
        foreign = tmp_path / 'foreign.csv'
        path.rename(foreign)
        path.symlink_to(foreign)
    else:
        (tmp_path / ('f' * 32)).symlink_to(run, target_is_directory=True)
    with client(tmp_path) as app:
        entry = app.get('/v1/ui/backtest/archive-summaries').json()
        assert entry['invalid_receipts'] == 1
        expected_valid = 1 if change == 'alias' else 0
        assert len(entry['runs']) == expected_valid
        run_id = 'f' * 32 if change == 'alias' else run.name
        receipt = sha256(proof.read_bytes()).hexdigest()
        response = app.get(f'/v1/ui/backtest/archive/{run_id}/wtpy', params=dict(receipt_sha256=receipt))
        assert response.status_code == 503


def test_unpublished_files_do_not_make_a_run(tmp_path):
    run = example(tmp_path)
    (run / 'wtpy-completed.json').unlink()
    with client(tmp_path) as app:
        status = app.get('/v1/ui/backtest/source').json()
        assert status['state'] == 'empty' and status['index']['unarchived_runs'] == 1


def test_native_and_legacy_catalog_coexist_while_staging_is_invisible(tmp_path):
    run = example(tmp_path)
    (tmp_path / '.wtpy-incomplete').mkdir()
    old = tmp_path / ('b' * 32)
    old.mkdir()
    old_receipt = dict(schema='nbw-completed-archive-v1', run_id=old.name, owner_id='c'*32, request_id='d'*32,
                       record_count=2, report_sha256='1'*64, scope='legacy', exit_code=0, forced=False,
                       configuration=dict(label='旧报告', name='demo', start=202601050930, end=202601061500,
                                          session_sha256='e'*64, max_seconds=30))
    (old / 'completed-archive.json').write_text(json.dumps(old_receipt), encoding='utf-8')
    with client(tmp_path) as app:
        catalog = app.get('/v1/ui/backtest/archive-summaries').json()
        assert [item['run_id'] for item in catalog['runs']] == [run.name, old.name]
        assert catalog['unarchived_runs'] == catalog['invalid_receipts'] == 0
        assert catalog['runs'][1]['owner_id'] == old_receipt['owner_id']
        assert app.get(f'/v1/ui/backtest/archive/{old.name}/wtpy',
                       params=dict(receipt_sha256=old_receipt['report_sha256'])).status_code == 404


def v2_example(root):
    run = example(root)
    proof = run / 'wtpy-completed.json'
    receipt = json.loads(proof.read_bytes())
    receipt.pop('retained_sha256')
    receipt.update(schema='guanheng.wtpy-backtest-archive.v2', strategy_id='ordinary-ma', strategy_version='2',
                   strategy_name='cross-ma', display_name='均线策略', source='wtpy_callback',
                   provenance=dict(kind='local_csv', snapshot_sha256='1'*64, adjustment='raw',
                                   history_start=20250103, history_end=20260106, fees_sha256='2'*64,
                                   parameters={'period':20}))
    datasets = {
        'positions.csv': ('date,code,volume,closeprofit,dynprofit\n20260105,SSE.510300,100,0,-0.01\n'
                          '20260106,SSE.510300,100,0,0.02\n', 2),
        'signals.csv': ('code,target,sigprice,gentime,usertag\nSSE.510300,-100,3.0,20260105143010345,exit\n', 1),
        'closes.csv': ('code,direct,opentime,openprice,closetime,closeprice,qty,profit,maxprofit,maxloss,'
                       'totalprofit,entertag,exittag,openbarno,closebarno\n', 0),
        'decisions.json': (json.dumps([dict(trading_date=20260105, targets={'SSE.510300':100}),
                                       dict(trading_date=20260106, status='warmup')]), 2)
    }
    for name, (text, rows) in datasets.items():
        raw = text.encode()
        (run / name).write_bytes(raw)
        receipt['files'][name] = dict(rows=rows, sha256=sha256(raw).hexdigest())
    proof.write_text(json.dumps(receipt), encoding='utf-8')
    return run


def test_generic_report_provenance_datasets_and_pagination(tmp_path):
    run = v2_example(tmp_path)
    with client(tmp_path) as app:
        entry, = app.get('/v1/ui/backtest/archive-summaries').json()['runs']
        assert entry['summary']['strategy'] == {'id':'ordinary-ma', 'version':'2'}
        assert entry['configuration']['label'] == '均线策略'
        url = f'/v1/ui/backtest/archive/{run.name}/wtpy'
        query = dict(receipt_sha256=entry['receipt_sha256'])
        report = app.get(url, params=query).json()
        assert report['schema'] == 'guanheng.wtpy-backtest-view.v2' and report['display_name'] == '均线策略'
        assert report['provenance']['kind'] == 'local_csv' and report['provenance']['parameters'] == {'period':20}
        assert report['datasets'] == dict(positions=2, signals=1, closes=0, decisions=2)
        for dataset in ('positions', 'decisions'):
            page = app.get(url+'/'+dataset, params=dict(**query, offset=1, limit=1)).json()
            assert page['dataset'] == dataset and page['total'] == 2 and page['offset'] == 1
            assert page['receipt_sha256'] == entry['receipt_sha256'] and page['run_id'] == run.name
            row, = page['items']
            assert row == (dict(date='20260106', code='SSE.510300', volume='100', closeprofit='0', dynprofit='0.02')
                           if dataset == 'positions' else dict(trading_date=20260106, status='warmup'))
        assert app.get(url+'/signals', params=query).json()['items'][0]['gentime'] == '20260105143010345'
        assert app.get(url+'/closes', params=query).json()['items'] == []
        assert app.get(url+'/unknown', params=query).status_code == 404
        assert app.get(url+'/positions', params=dict(receipt_sha256='f'*64)).status_code == 409


def test_missing_optional_dataset_and_snapshot(tmp_path):
    run = v2_example(tmp_path)
    proof = run / 'wtpy-completed.json'
    receipt = json.loads(proof.read_bytes())
    del receipt['files']['closes.csv']
    receipt['provenance']['snapshot_sha256'] = None
    proof.write_text(json.dumps(receipt))
    with client(tmp_path) as app:
        entry, = app.get('/v1/ui/backtest/archive-summaries').json()['runs']
        query = dict(receipt_sha256=entry['receipt_sha256'])
        assert entry['configuration']['session_sha256'] == query['receipt_sha256']
        url = f'/v1/ui/backtest/archive/{run.name}/wtpy'
        assert app.get(url, params=query).json()['datasets']['closes'] is None
        assert app.get(url+'/closes', params=query).status_code == 404


@pytest.mark.parametrize('dataset', ['positions', 'signals', 'closes', 'decisions'])
def test_changed_optional_dataset_rejected(tmp_path, dataset):
    run = v2_example(tmp_path)
    file = run / (dataset + ('.json' if dataset == 'decisions' else '.csv'))
    file.write_bytes(file.read_bytes() + b'\n')
    url = f'/v1/ui/backtest/archive/{run.name}/wtpy/{dataset}'
    receipt = sha256((run/'wtpy-completed.json').read_bytes()).hexdigest()
    with client(tmp_path) as app:
        assert app.get(url, params=dict(receipt_sha256=receipt)).status_code == 503


def test_native_results_mixed_engines_and_unfinished_run(tmp_path):
    """原生报告不需要收据，两个同名运行独立；未完成目录对列表与详情均不可见。"""
    def write(run, strategy, header, line, *, flat=False):
        directory = (run if flat else run/'outputs_bt')/strategy
        directory.mkdir(parents=True)
        (directory/'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\n20240103,0,0,-2,2\n')
        (directory/'trades.csv').write_text(header+'\n'+line+'\n')
        return directory

    for label in ('first','second','failed'):
        run = tmp_path/'dual'/label
        write(run,'dual','code,time,direct,action,price,qty,tag,fee,barno','SSE.ETF.1,202401031115,LONG,OPEN,3,100,x,2,1')
        if label == 'failed':
            (run/'.wtpy-running').touch()
    native = write(tmp_path/'hft'/'first','hft','code,time,direct,action,price,qty,fee,usertag',
                   'IF.HOT,20240103101500802,LONG,OPEN,3000,1,2,entry')
    # 新布局与旧布局可以共存。一次未完成的运行即使已经写出了 CSV 也不可见。
    for suffix in ('0', '1'):
        run = tmp_path/('20240103-120000-' + suffix*12)
        write(run, 'dual', 'code,time,direct,action,price,qty,tag,fee,barno',
              'SSE.ETF.1,202401031115,LONG,OPEN,3,100,x,2,1', flat=True)
        if suffix == '1':
            (run/'.wtpy-running').touch()
    (native/'signals.csv').write_text('time, action, position, price\n20240103.1015.802,+1,1,3000\n')
    with client(tmp_path) as app:
        entries = app.get('/v1/ui/backtest/archive-summaries').json()['runs']
        assert len(entries) == len({x['run_id'] for x in entries}) == 4
        entry, = [x for x in entries if x['configuration']['name'] == 'hft']
        assert entry['summary']['initial_capital_cny'] is None
        url = '/v1/ui/backtest/archive/'+entry['run_id']+'/wtpy'
        query = dict(receipt_sha256=entry['receipt_sha256'])
        report = app.get(url, params=query).json()
        assert report['native_engine'] == 'HFT' and report['points'] == [['20240103','-2']]
        row, = report['trades']['items']
        assert (row['time'],row['barno'],row['tag']) == ('20240103101500802',None,'entry')
        assert app.get(url+'/signals', params=query).json()['items'] == [
            {'time':'20240103.1015.802','action':'+1','position':'1','price':'3000'}]
        (native/'signals.csv').write_text('time, action, position, price\n')
        assert app.get(url, params=query).status_code == 409


def test_strategy_first_native_run_and_local_start_time(tmp_path):
    def write(stamp):
        path = tmp_path/'resonance_v1'/stamp
        path.mkdir(parents=True)
        (path/'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\n20240103,10,0,10,0\n')
        (path/'trades.csv').write_text('code,time,direct,action,price,qty,tag,fee,barno\n')
        (path/'result.json').write_text(json.dumps(dict(strategy_id='resonance-regime-v1',
            strategy_version='1.2.2', initial_capital_cny='1000')))
        (path/'decisions.json').write_text('[]')
        return path

    write('20261208-093000-123456-aaaaaaaaaaaa')
    pending = write('20261208-093000-654321-bbbbbbbbbbbb')
    (pending/'.wtpy-running').touch()
    with client(tmp_path) as app:
        entry, = app.get('/v1/ui/backtest/archive-summaries').json()['runs']
        assert entry['started_at_local'] == '2026-12-08T09:30:00.123456'
        assert entry['configuration']['name'] == 'resonance_v1'
        assert entry['summary']['strategy'] == dict(id='resonance-regime-v1', version='1.2.2')
        url = '/v1/ui/backtest/archive/'+entry['run_id']+'/wtpy'
        result = app.get(url,params=dict(receipt_sha256=entry['receipt_sha256'])).json()
        assert result['points'] == [['20240103','1010']] and result['datasets']['decisions'] == 0
