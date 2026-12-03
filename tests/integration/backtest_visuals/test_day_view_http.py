"""悬停摘要沿原只读worker/绝对截止和固定收据准入，不新增执行入口。"""
from contextlib import asynccontextmanager
import base64
import json
from threading import current_thread
from time import monotonic
import zlib

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from guanheng_app import backtest_readonly
from guanheng_app.app import create_app
from guanheng_app.reading import BoundedReader
from guanheng_app.settings import ConsoleSettings


def application(tmp_path,monkeypatch):
    calls=[]
    class Archive:
        def visual(self,run,receipt,deadline,**selection):
            calls.append((current_thread().name,deadline-monotonic(),run,receipt,selection))
            return dict(schema='nbw-day-summaries-v1',run_id=run,receipt_sha256=receipt,report_sha256='c'*64,points=[])
    monkeypatch.setattr(backtest_readonly,'BacktestArchive',lambda root:Archive())
    @asynccontextmanager
    async def lifespan(app):
        app.state.backtest_reader=BoundedReader(workers=1,capacity=4);app.state.backtest_reader.start()
        try:yield
        finally:assert app.state.backtest_reader.close(5)
    app=FastAPI(lifespan=lifespan);app.include_router(backtest_readonly.router(str(tmp_path)))
    return app,calls


def test_summary_runs_in_original_bounded_reader_and_no_store(tmp_path,monkeypatch):
    app,calls=application(tmp_path,monkeypatch)
    with TestClient(app) as client:
        response=client.get('/v1/ui/backtest/archive/'+'a'*32+'/day-summaries?receipt_sha256='+'b'*64)
        assert response.status_code==200 and response.headers['cache-control']=='no-store'
        assert calls[0][0].startswith('guanheng-read-') and 0<calls[0][1]<=backtest_readonly.REQUEST_SECONDS
        assert calls[0][2:]==('a'*32,'b'*64,{'summaries':True})
    assert app.state.backtest_reader.live_threads==0


@pytest.mark.parametrize('query,body',[( '&extra=x',None),('&receipt_sha256='+'b'*64,None),('',b'{}')])
def test_summary_rejects_hidden_or_repeated_input(tmp_path,monkeypatch,query,body):
    app,calls=application(tmp_path,monkeypatch)
    with TestClient(app) as client:
        response=client.request('GET','/v1/ui/backtest/archive/'+'a'*32+'/day-summaries?receipt_sha256='+'b'*64+query,content=body)
        assert response.status_code==422 and calls==[]


def test_summary_has_no_post_mutation(tmp_path,monkeypatch):
    app,calls=application(tmp_path,monkeypatch)
    with TestClient(app) as client:
        assert client.post('/v1/ui/backtest/archive/'+'a'*32+'/day-summaries').status_code==405
        assert calls==[]


def test_published_archive_keeps_nav_and_native_trades_without_digest_gate(tmp_path):
    """已发布回测可直读净值、回撤和原生成交，归档引用仍限制在运行根内。"""
    root = tmp_path / 'archive'
    run = root / ('a' * 32)
    output = run / 'outputs' / 'demo'
    output.mkdir(parents=True)
    receipt = dict(schema='nbw-completed-archive-v1', run_id=run.name, owner_id='b'*32,
                   request_id='c'*32, report_sha256='d'*64, request_sha256='e'*64,
                   installation_sha256='f'*64, result_sha256='9'*64, record_count=2, scope='fixture',
                   exit_code=0, forced=False, configuration=dict(label='样本', name='demo', start=202601050930,
                   end=202601061500, session_sha256='1'*64, max_seconds=5))
    session = dict(config=dict(strategy_id='example', strategy_version='1.0', algorithm_id=None),
                   history=[], policy=dict(initial_capital_cny='1000', capital_source='test'),
                   market_manifest_source='test', fee_reserve_cny='0', fee_source='test')
    records = []
    for day, nav in ((20260105, '900'), (20260106, '1050')):
        body = dict(header=None, capture=dict(basis=dict(nav_cny=nav, cash_cny='800'), funds=dict(fees='2')))
        payload = base64.b64encode(zlib.compress(json.dumps(body).encode())).decode()
        records.append(dict(trading_date=day, minute=1500, status='observing', reason='fixture',
                            payload_b64=payload, payload_sha256='0'*64))
    report = dict(schema='nsb-report-v2', session_id='2'*64, scope='fixture', records=records)
    result = dict(run_id=run.name, report=report, native_outputs={'outputs/demo/trades.csv': '3'*64})
    for name, body in (
        ('completed-archive.json', receipt), ('request.json', dict(run_id=run.name, session=session, session_sha256='1'*64)),
        ('result.json', result),
    ):
        (run / name).write_text(json.dumps(body), encoding='utf8')
    (output / 'trades.csv').write_text('code,time,direct,action,price,qty,tag,fee,barno\n'
                                       'SSE.ETF.510300,202601050930,LONG,OPEN,4.00,100,s,1,2\n', encoding='utf8')

    with TestClient(create_app(ConsoleSettings(backtest_archive_root=str(root)))) as client:
        prefix = f'/v1/ui/backtest/archive/{run.name}'
        query = {'receipt_sha256': '0'*64}
        summary = client.get('/v1/ui/backtest/archive-summaries').json()['runs'][0]['summary']
        assert summary['performance']['total_return_pct'] == 5
        performance = client.get(prefix + '/performance', params=query)
        assert performance.status_code == 200
        assert performance.json()['points'] == [[20260105, '900'], [20260106, '1050']]
        assert performance.json()['metrics']['observed_max_drawdown_pct'] == 10
        ledger = client.get(prefix + '/ledger', params=query)
        assert ledger.json()['trades'][0]['quantity'] == '100'
        assert client.post(prefix + '/ledger').status_code == 405

        receipt['configuration']['name'] = '../../..'
        result['native_outputs'] = {'outputs/../../../trades.csv': '3'*64}
        (tmp_path / 'trades.csv').write_text('private fixture', encoding='utf8')
        (run / 'completed-archive.json').write_text(json.dumps(receipt), encoding='utf8')
        (run / 'result.json').write_text(json.dumps(result), encoding='utf8')
        rejected = client.get(prefix + '/ledger', params=query)
        assert rejected.status_code == 503 and 'private fixture' not in rejected.text
