"""同一只读连接下的代际切换、分项过期和原委托归属。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock
from time import monotonic, time_ns
from types import SimpleNamespace
import json
import sqlite3
from uuid import uuid4

import grpc
import pytest

from guanheng_app.qmt_account_observation import QmtAccount, QUERIES
from guanheng_app.workspace_routes import attribution_files
from guanheng_app.manager_bridge import identity_digest


@pytest.fixture()
def source():
    account = QmtAccount.__new__(QmtAccount)
    route = SimpleNamespace(binding_id='mock', route_epoch=1, active_trade_route='local_paper',
                            paper_ledger_generation='first', route_committed=True, trading_day=20261211,
                            account_environment='simulation')
    info = SimpleNamespace(HasField=lambda _: True, account=route, source_id='test', process_generation='proc',
                           operations=[row[1] for row in QUERIES])
    account.market = SimpleNamespace(runtime=lambda deadline: info, grpc=grpc)
    account.pool = ThreadPoolExecutor(max_workers=4)
    account.lock, account.probe = Lock(), Lock()
    account.revision = 0
    account._clear()
    calls, failures = [], set()
    def batch(kind, *args):
        calls.append(kind)
        if kind in failures:
            raise TimeoutError
        day = str(route.trading_day)
        return dict(received_ms=time_ns()//1000000, observed_ms=time_ns()//1000000, received=monotonic(),
                    trading_day=f'{day[:4]}-{day[4:6]}-{day[6:]}', rows=[])
    account._batch = batch
    yield account, route, calls, failures
    account.pool.shutdown()


def test_refresh_flight_stale_deadline_and_identity_fence(source):
    account, route, calls, failures = source
    first = account.observe(monotonic()+2)
    assert first.status == 'complete' and len(calls) == 4
    slow, started = Event(), Event()
    original = account._batch
    def defer(kind, *args):
        if kind == 'deal':
            started.set()
            assert slow.wait(3)
        return original(kind, *args)
    account._batch = defer
    account.batches['deal']['received'] -= 4
    try:
        for _ in range(3):
            value = account.observe(monotonic()+2)
            assert value.groups['deal'].freshness == 'stale'
            assert value.groups['account'].freshness == 'fresh'
        assert started.wait(1)
        assert len(account.pending) == 1
        old = account.pending['deal']
        # 重置账本但保持同一路由和进程，迟到刷新也不得覆盖。
        route.paper_ledger_generation = 'second'
        assert account.context()['scope_id'] != first.groups['account'].scope_id
        assert not account.batches
    finally:
        slow.set()
    old.result(2)
    assert not account.batches and calls.count('deal') == 2
    failures.add('deal')
    value = account.observe(monotonic()+2)
    assert value.status == 'partial'
    assert not value.groups['deal'].rows and value.groups['deal'].status == 'unavailable'
    assert value.groups['position'].status == 'complete'
    route.trading_day = 20261214
    assert account.context()['trading_day'] == '2026-12-14' and not account.batches
    route.route_committed = False
    assert account.observe(monotonic()+2).status == 'unavailable'


def test_attribution_keeps_original_run_and_separates_ledger(tmp_path):
    from strategies.attribution import publish
    state, runs = tmp_path/'trader.db', tmp_path/'runs'
    day, run = '20261211', uuid4().hex
    identity = identity_digest('source', 'binding', 'local_paper', 1, 'ledger')
    (runs/run).mkdir(parents=True)
    (runs/run/'expected.json').write_text(json.dumps(dict(run_id=run, identity_digest=identity)))
    db = sqlite3.connect(state)
    try:
        db.executescript('CREATE TABLE broker_links(day,symbol,broker,command); CREATE TABLE command_runs(command,run);')
        db.execute('INSERT INTO command_runs VALUES(?,?)', (b'cmd', run.encode()))
        db.execute('INSERT INTO broker_links VALUES(?,?,?,?)', (day.encode(), b'510300.SH', b'123', b'cmd'))
        db.commit()
    finally:
        db.close()
    for _ in range(2):
        assert publish(state, runs, identity, day) == 1
    rows = attribution_files(runs, '2026-12-11', identity, None)
    assert rows == [dict(symbol='510300.SH', broker_order_id='123', execution_id=None, run_id=run)]
    assert not attribution_files(runs, '2026-12-11', identity, uuid4().hex)
    assert not attribution_files(runs, '2026-12-11', 'different', None)
    assert not attribution_files(runs, '2026-12-14', identity, None)
