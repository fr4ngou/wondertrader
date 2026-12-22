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

from guanheng_app.qmt_account_observation import QmtAccount, QUERIES, RouteChanged
from guanheng_app.workspace_routes import attribution_files
from guanheng_app.manager_bridge import identity_digest


def test_account_equity_history_uses_observed_value_and_account_scope(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from guanheng_app import account_equity_history
    from guanheng_app.contracts.account import AccountOverviewV3

    now = 1797350400
    monkeypatch.setattr(account_equity_history, 'time', lambda: now)
    path = tmp_path / 'equity.sqlite3'

    def snapshot(scope, epoch, equity, freshness='fresh'):
        stamp = datetime.fromtimestamp(epoch, timezone.utc).isoformat()
        return AccountOverviewV3(runtime_state='ready', observed_at=stamp, status='complete', reason='test',
             trade_date={'availability': 'unknown'}, groups={'account': {
                 'datatype': 'account', 'status': 'complete', 'observed_at': stamp, 'freshness': freshness,
                 'source': {'kind': 'qmt_proxy_observation', 'environment': 'simulation', 'scope_id': scope},
                 'rows': [{'fields': {'total_asset': {'availability': 'present', 'value': equity}}}],
             }})

    history = account_equity_history.AccountEquityHistory(path)
    history.observe(snapshot('a' * 32, now - 3600, '100.25'), None)
    history.observe(snapshot('a' * 32, now - 3600, '100.25'), None)
    history.observe(snapshot('b' * 32, now - 1800, '5000'), None)
    history.observe(snapshot('a' * 32, now - 1800, '10000', 'stale'), None)
    reopened = account_equity_history.AccountEquityHistory(path)
    result = reopened.observe(snapshot('a' * 32, now, '102.50'), 7)
    assert [item['total_equity'] for item in result['points']] == ['100.25', '102.50']
    assert result['reason'] is None


def test_account_equity_history_separates_routes_within_one_publication(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from guanheng_app import account_equity_history
    from guanheng_app.contracts.account import AccountOverviewV4

    now = 1797350400
    monkeypatch.setattr(account_equity_history, 'time', lambda: now)
    history = account_equity_history.AccountEquityHistory(tmp_path / 'equity.sqlite3')

    def snapshot(route_epoch, epoch, equity):
        stamp = datetime.fromtimestamp(epoch, timezone.utc).isoformat()
        return AccountOverviewV4(status='complete', reason='test', trade_date={'availability': 'unknown'},
            publication={'scope_id': 'same-publication', 'state': 'ready', 'revision': 1,
                         'updated_at': stamp, 'last_success_at': stamp, 'runtime_state': 'ready'},
            groups={'account': {'datatype': 'account', 'status': 'complete', 'execution_finished_at': stamp,
                'source': {'kind': 'qmt_shm_bound', 'account_label': 'simulation', 'environment': 'simulation',
                    'transport': {'host_instance_id': 'a' * 32, 'transport_generation': 'b' * 32,
                                  'capability_sha256': 'c' * 64,
                                  'route': {'route_id': 'account', 'executor_id': 'host', 'route_epoch': route_epoch}},
                    'broker_session': {}},
                'rows': [{'fields': {'total_asset': {'availability': 'present', 'value': equity}}}]}})

    history.observe(snapshot(1, now - 3600, '100'), None)
    history.observe(snapshot(2, now - 1800, '500'), None)
    result = history.observe(snapshot(2, now, '502'), 7)
    assert [point['total_equity'] for point in result['points']] == ['500', '502']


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
    def batch(kind, method, field, expected_route, deadline):
        calls.append(kind)
        if kind in failures:
            raise TimeoutError
        identity = identity_digest(info.source_id, route.binding_id, route.active_trade_route,
                                   route.route_epoch, route.paper_ledger_generation)
        if expected_route[:3] != (identity, info.process_generation, route.account_environment):
            raise RouteChanged
        day = str(route.trading_day)
        return dict(received_ms=time_ns()//1000000, observed_ms=time_ns()//1000000, received=monotonic(),
                    trading_day=f'{day[:4]}-{day[4:6]}-{day[6:]}', rows=[])
    account._batch = batch
    yield account, route, calls, failures
    account.pool.shutdown()


def test_qmt_equity_survives_rollover_and_restart_but_isolates_accounts(source, tmp_path):
    from guanheng_app.account_equity_history import AccountEquityHistory

    account, route, _, _ = source
    info = account.market.runtime(0)
    history = AccountEquityHistory(tmp_path / 'equity.sqlite3')
    batch = account._batch
    def valued(kind, *args):
        result = batch(kind, *args)
        if kind == 'account':
            result['rows'] = [dict(identity={}, fields=dict(total_asset='100'))]
            result['observed_ms'] -= (8 - len(scopes)) * 86400000
        return result
    account._batch = valued
    scopes = set()
    def observe(expected):
        view = account.observe(monotonic() + 2)
        data = view.model_dump(mode='json')
        assert '_history_scope' not in data
        source = data['groups']['account']['source']
        assert set(source) == {'kind', 'environment', 'scope_id'}
        assert source['scope_id'] not in scopes
        scopes.add(source['scope_id'])
        assert len(history.observe(view, 30)['points']) == expected
    observe(1)
    route.trading_day = 20261214
    observe(2)
    info.process_generation = 'restarted'
    observe(3)
    route.route_epoch += 1
    observe(4)
    route.paper_ledger_generation = 'second'
    observe(1)
    route.binding_id = 'other'
    observe(1)
    route.account_environment = 'live'
    observe(1)
    route.active_trade_route, route.paper_ledger_generation = 'qmt_counter', ''
    observe(1)


def test_refresh_before_freshness_boundary_only_renews_due_groups(source):
    account, _, calls, _ = source
    account.observe(monotonic() + 2)
    account.batches['account']['received'] -= 2.7
    view = account.observe(monotonic() + 2)
    assert view.groups['account'].freshness == 'fresh'
    assert view.groups['account'].valid_for_ms > 9000
    assert calls[4:] == ['account']


def test_slow_early_refresh_keeps_old_deadline_and_rejects_new_ledger(source):
    account, route, calls, _ = source
    first = account.observe(monotonic() + 2)
    release = Event()
    original = account._batch

    def defer(*args):
        assert release.wait(3)
        return original(*args)

    account._batch = defer
    account.batches['deal']['received'] -= 2.7
    try:
        view = account.observe(monotonic() + 2)
        assert view.groups['deal'].received_at == first.groups['deal'].received_at
        assert 0 < view.groups['deal'].valid_for_ms <= 7300
        pending = account.pending['deal']
        account.observe(monotonic() + 2)
        assert account.pending['deal'] is pending
        route.paper_ledger_generation = 'new'
    finally:
        release.set()
    pending.result(2)
    assert not account.batches and calls.count('deal') == 2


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


def test_timeout_never_purges_other_batches_or_extends_their_lifetime(source):
    account, _, calls, failures = source
    first = account.observe(monotonic() + 1)
    scope = first.groups['account'].scope_id
    runtime = account.market.runtime

    class Expired(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.DEADLINE_EXCEEDED

    def timeout(deadline):
        raise Expired

    failures.add('deal')
    account._refresh(scope, account.route, QUERIES[3], monotonic() + 1)
    assert account.errors['deal'][0] == 'DEADLINE_EXCEEDED'
    account.market.runtime = timeout
    assert account.context()['status'] == 'unavailable'
    assert account.scope == scope and len(account.batches) == 4
    account.market.runtime = runtime
    account.batches['deal']['received'] -= 11
    account.batches['account']['received_ms'] += 1000  # 墙钟回拨
    value = account.observe(monotonic() + 1)
    assert value.status == 'partial' and value.groups['deal'].status == 'unavailable'
    assert value.groups['account'].received_at <= value.groups['account'].published_at
    assert calls.count('account') == 1


def test_split_settlement_retains_older_group_batches_without_moving_the_day_back(source):
    account, route, _, _ = source
    first = account.observe(monotonic() + 2)
    original = account._batch

    def split(kind, *args):
        batch = original(kind, *args)
        if kind != 'position':
            batch['trading_day'] = '2026-12-11'
        return batch

    account._batch = split
    route.trading_day = 20261214
    partial = account.observe(monotonic() + 2)
    position = partial.groups['position']
    assert partial.status == 'partial' and position.trading_day == '2026-12-14'
    assert all(partial.groups[kind].status == 'complete' and partial.groups[kind].trading_day == '2026-12-11'
               for kind in ('account', 'order', 'deal'))
    assert position.scope_id != first.groups['position'].scope_id
    route.trading_day = 20261211
    context = account.context()
    assert context['trading_day'] == '2026-12-14' and context['scope_id'] == position.scope_id


def test_late_recheck_cannot_clear_the_new_ledger(source):
    account, route, _, _ = source
    old = account._route(monotonic() + 1)
    route.paper_ledger_generation = 'replacement'
    new = account.observe(monotonic() + 1)
    assert new.status == 'complete' and account.scope != old[0]
    # 若旧刷新任务仍访问上游，此时的错误会误清新账本。
    route.route_committed = False
    account._refresh(old[0], old[1], QUERIES[0], monotonic() + 1)
    assert account.scope == new.groups['account'].scope_id and len(account.batches) == 4
    assert account.context()['status'] == 'unavailable' and not account.batches


def test_attribution_bootstraps_zero_day_from_account_only(source):
    account, route, calls, _ = source
    old = account.observe(monotonic() + 1)
    route.trading_day = 0
    original = account._batch

    def broker(kind, *args):
        route.trading_day = 20261214
        return original(kind, *args)

    account._batch = broker
    scope, _, day = account.attribution_route(monotonic() + 1)
    assert day == '2026-12-14' and scope != old.groups['account'].scope_id
    assert list(account.batches) == ['account'] and len(calls) == 5
    assert account.attribution_route(monotonic() + 1)[2] == day and len(calls) == 5


def test_remaining_quantity_and_beijing_exchange():
    from guanheng_app.qmt_account_observation import _row

    row = SimpleNamespace(instrument=SimpleNamespace(stock_code='920001.BJ'), broker_order_id='123',
                          side=1, ordered_quantity=1000, filled_quantity=300, status=6,
                          HasField=lambda _: False)
    order = _row('order', row)
    assert order['identity']['m_strExchangeID'] == 'BJ'
    assert order['fields']['remaining'] == 700 and order['fields']['working_quantity'] == 0
    row.status = 5
    assert _row('order', row)['fields']['working_quantity'] == 700


def test_bad_attribution_files_cannot_contribute_partial_evidence(tmp_path):
    day, digest = '20261211', 'd' * 64
    record = dict(symbol='920001.BJ', broker_order_id='123', execution_id=None, command_digest='e' * 64)
    for name, records in [('a', [record]), ('b', [record, {}]), ('c', None)]:
        run = name * 32
        folder = tmp_path / run / 'attribution'
        folder.mkdir(parents=True)
        payload = json.dumps(dict(version=1, identity_digest=digest, run_id=run, trading_day=day,
                                  sequence=len(records), records=records)) if records else '{'
        (folder / (day + '.json')).write_text(payload)
    rows = attribution_files(tmp_path, '2026-12-11', digest, None)
    assert len(rows) == 1 and rows[0]['run_id'] == 'a' * 32


def test_archive_checks_older_receipts_and_retry_progress(tmp_path, monkeypatch):
    from guanheng_app.workspace_routes import archive_summary
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / 'src/QmtAdapters'))
    from proxy.collection_archive import publication_lease

    def write(day, state, failures, retry=False, **extra):
        path = tmp_path / f'qmt-{"retry" if retry else "archive"}-{day}.json'
        path.write_text(json.dumps(dict(schema='qmt.collection-publication.v1', day=day,
                                        state=state, failures=failures, **extra)))

    write(20261211, 'published', {})
    write(20261214, 'published', {})
    assert archive_summary(tmp_path)['status'] == 'complete'
    with publication_lease(tmp_path) as run:
        write(20261211, 'pending', {'510300.SH/1m': 'source_incomplete'}, retry=True, in_progress=True, archive_run=run)
        active = archive_summary(tmp_path)
        assert active['status'] == 'unknown' and active['in_progress'] and active['missing_count'] is None
    interrupted = archive_summary(tmp_path)
    assert not interrupted['in_progress'] and interrupted['unverified']
    write(20261211, 'pending', {'510300.SH/1m': 'source_incomplete'}, retry=True, in_progress=False)
    partial = archive_summary(tmp_path)
    assert partial['status'] == 'partial' and partial['first_gap_day'] == '2026-12-11'
    assert partial['trading_day'] == '2026-12-14' and partial['missing_count'] == 1
    write(20261211, 'pending', {'510300.SH/1m': 'source_incomplete'}, retry=True)
    assert archive_summary(tmp_path)['status'] == 'unknown'


def test_archive_progress_follows_active_receipt_and_counts_tick_when_enabled(tmp_path, monkeypatch):
    from guanheng_app.workspace_routes import archive_summary
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / 'src/QmtAdapters'))
    from proxy.collection_archive import publication_lease

    day, symbol = 20261214, '510300.SH'
    path = tmp_path / f'qmt-archive-{day}.json'
    data = dict(schema='qmt.collection-publication.v1', day=day, state='published', symbols=[symbol],
                failures={}, finished=[f'{symbol}/{period}' for period in ('d1', 'm1', 'm5')])
    path.write_text(json.dumps(data))
    complete = archive_summary(tmp_path)['progress']
    assert complete['total_count'] == complete['completed_count'] == 3
    assert not complete['in_progress'] and not complete['retry']
    retry = tmp_path / 'qmt-retry-20261211.json'
    active = dict(data, day=20261211, state='pending', in_progress=True, history_only=True, archive_tick=True,
                  finished=[f'{symbol}/d1'], failures={f'{symbol}/m1': 'source_incomplete'})
    with publication_lease(tmp_path) as run:
        active['archive_run'] = run
        retry.write_text(json.dumps(active))
        summary = archive_summary(tmp_path)
        assert summary['trading_day'] == '2026-12-14' and summary['missing_count'] is None
        progress = summary['progress']
        assert progress['trading_day'] == '2026-12-11'
        assert progress['in_progress'] and progress['retry'] and progress['history_only']
        assert (progress['total_count'], progress['completed_count'], progress['pending_count']) == (4, 1, 1)
        retry.write_text(json.dumps(dict(active, finished=data['finished'])))
        assert archive_summary(tmp_path)['progress'] == complete
    assert archive_summary(tmp_path)['progress'] == complete
    retry = tmp_path / 'qmt-retry-20261215.json'
    retry.write_text(json.dumps(dict(active, day=20261215)))
    # 新任务持锁期间，旧回执仍应保持中断状态。
    with publication_lease(tmp_path):
        summary = archive_summary(tmp_path)
        assert not summary['in_progress'] and summary['progress']['interrupted']


def test_slow_account_queries_do_not_block_quotes_or_status(tmp_path):
    from threading import Barrier
    from fastapi.testclient import TestClient
    from guanheng_app.app import create_app
    from guanheng_app.settings import ConsoleSettings
    from guanheng_app.qmt_account_observation import project_account_view

    ready, release = Barrier(3), Event()

    def observe(deadline, *, started_at):
        ready.wait(3)
        release.wait(4)
        return project_account_view(reason='mock', runtime_state='starting')

    app = create_app(ConsoleSettings(qmt_market_pair_dir=str(tmp_path), account_source='qmt_proxy',
                                     backtest_archive_root='', wt_instance_catalog=''))
    with TestClient(app, base_url='http://localhost') as web, ThreadPoolExecutor(max_workers=2) as pool:
        app.state.qmt_account = SimpleNamespace(observe=observe, close=lambda: None)
        app.state.qmt_market = SimpleNamespace(quote=lambda *args: {'symbol': args[0]}, close=lambda: None,
                                               status=lambda _: {'state': 'responding'})
        futures = [pool.submit(web.get, '/v1/ui/account/overview') for _ in range(2)]
        try:
            ready.wait(3)
            assert web.get('/v1/ui/market/quote/510300.SH').json()['symbol'] == '510300.SH'
            assert web.get('/v1/ui/operations/status').json()['query']['state'] == 'responding'
            assert web.get('/v1/ui/capabilities').json()['permissions']['strategy']['managed'] is False
            bad = web.get('/v1/ui/securities/search')
            assert bad.status_code == 422 and '周期' not in bad.json()['detail']
            assert all(not item.done() for item in futures)
        finally:
            release.set()
        assert all(item.result().status_code == 200 for item in futures)
    assert app.state.shutdown_complete


def test_slow_query_reports_one_elapsed_interval_for_all_groups(source, monkeypatch):
    account, _, _, _ = source
    from guanheng_app import qmt_account_observation as observation

    # 模拟 HTTP 请求在 100s 到达，读池排队 1s，资金先到，成交又等了 7s。
    clock = [101.]
    monkeypatch.setattr(observation, 'monotonic', lambda: clock[0])
    original = account._batch

    def batch(kind, *args):
        result = original(kind, *args)
        if kind == 'deal':
            clock[0] = 108.
        return dict(result, received=108. if kind == 'deal' else 101.)

    account._batch = batch
    view = account.observe(110., started_at=100.)
    assert view.model_dump(mode='json')['server_elapsed_ms'] == 8000
    assert view.groups['account'].valid_for_ms == 3000 and view.groups['account'].freshness == 'stale'
    assert view.groups['deal'].valid_for_ms == 10000 and view.groups['deal'].freshness == 'fresh'


def test_group_expiring_while_another_refreshes_uses_remaining_budget(source, monkeypatch):
    account, route, calls, _ = source
    account.observe(monotonic() + 1)
    from guanheng_app import qmt_account_observation as observation

    clock = [101.]
    monkeypatch.setattr(observation, 'monotonic', lambda: clock[0])
    account.batches['account']['received'] = 92.
    account.batches['deal']['received'] = 88.
    for kind in ('position', 'order'):
        account.batches[kind]['received'] = 101.
    # 账户分项已经有在途刷新。成交先使时钟越过账户的旧有效期。
    from concurrent.futures import Future
    pending = Future()
    account.pending['account'] = pending
    original = account._batch
    def batch(kind, *args):
        result = original(kind, *args)
        if kind == 'deal':
            clock[0] = 105.
        return result

    account._batch = batch
    real_wait = observation.wait
    def wait_and_complete(futures, timeout):
        if pending in futures:
            account.batches['account']['received'] = clock[0]
            pending.set_result(None)
        return real_wait(futures, timeout=timeout)

    monkeypatch.setattr(observation, 'wait', wait_and_complete)
    view = account.observe(110.)
    assert pending.done() and view.groups['account'].status == 'complete'
    assert calls.count('deal') == 2


@pytest.mark.parametrize('host, expected', [
    ('localhost', 200), ('127.0.0.1:18120', 200), ('[::1]:18120', 200),
    ('example.invalid', 400), ('localhost:70000', 400),
])
def test_guanheng_http_accepts_only_loopback_hosts(host, expected):
    from fastapi.testclient import TestClient
    from guanheng_app.app import create_app
    from guanheng_app.settings import ConsoleSettings

    web = TestClient(create_app(ConsoleSettings()), base_url='http://localhost')
    assert web.get('/health', headers={'Host': host}).status_code == expected
    assert web.get('/health', headers=[('host', 'localhost'), ('host', '127.0.0.1')]).status_code == 400


def test_qmt_account_observation_projects_all_optional_position_and_account_fields():
    import sys
    stubs = str(Path(__file__).resolve().parents[3] / 'build/qmt-stubs')
    if stubs not in sys.path:
        sys.path.insert(0, stubs)
    from qmt.proxy.v1 import accounts_pb2 as acct
    from guanheng_app.qmt_account_observation import _row

    balance = acct.AccountBalance(
        total_assets='1000000.50',
        available_cash='250000.25',
        frozen_cash='1000.00',
        market_value='749000.25',
        previous_balance='995000.00',
        commission='12.34',
        frozen_margin='0',
        frozen_commission='0.50',
        position_profit='5000.50',
        float_profit='-123.45',
    )
    projected_acct = _row('account', balance)['fields']
    assert projected_acct == {
        'total_asset': '1000000.50',
        'available': '250000.25',
        'frozen_cash': '1000.00',
        'market_value': '749000.25',
        'previous_balance': '995000.00',
        'commission': '12.34',
        'frozen_margin': '0',
        'frozen_commission': '0.50',
        'position_profit': '5000.50',
        'float_profit': '-123.45',
    }

    pos = acct.Position(
        instrument={'stock_code': '510300.SH'},
        quantity=1000,
        sellable_quantity=800,
        yesterday_quantity=800,
        frozen_quantity=200,
        onroad_quantity=-100,
        average_price='4.0123',
        open_price='4.0000',
        market_value='4150.00',
        position_profit='137.70',
        float_profit='150.00',
    )
    projected_pos = _row('position', pos)['fields']
    assert projected_pos == {
        'quantity': 1000,
        'sellable': 800,
        'direction': '多头',
        'yesterday': 800,
        'frozen': 200,
        'onroad': -100,
        'average_price': '4.0123',
        'open_price': '4.0000',
        'market_value': '4150.00',
        'position_profit': '137.70',
        'float_profit': '150.00',
    }
