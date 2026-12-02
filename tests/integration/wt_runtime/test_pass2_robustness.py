"""Pass 2 鲁棒性与故障隔离回归：覆盖刷新隔离、关闭链、窗口换版、投影契约与金融边界。"""
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import Event, Thread
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest


def _deadline(seconds=10.0):
    return time.monotonic() + seconds


def test_refresh_accounts_isolates_per_strategy_failure_and_recovers(tmp_path):
    from guanheng_wt_runtime.execution_configured import (
        _ProjectionPublisher,
        _refresh_accounts_once,
    )

    control = tmp_path / 'control'
    control.mkdir()
    publisher = _ProjectionPublisher(control, 'ctrl-1', 'a' * 64, 1234, lambda: {'setters': 0})

    now = datetime.now(timezone.utc)
    report_a = {'sequence': 1, 'capital': {'observed_at': now.isoformat(), 'cash_anchor': 'x'}}
    report_b = {'sequence': 1, 'capital': {'observed_at': now.isoformat(), 'cash_anchor': 'y'}}
    publisher.publish('strat_a', report_a, deadline=_deadline())
    publisher.publish('strat_b', report_b, deadline=_deadline())

    fail_a = True
    refreshed_b = []

    class Reader:
        def __init__(self, sid):
            self.sid = sid

    def refresh_capital_report(report, reader, deadline, **_kw):
        if reader.sid == 'strat_a' and fail_a:
            raise RuntimeError('transient_reader_fault')
        refreshed_b.append(reader.sid)
        updated = dict(report)
        updated['capital'] = dict(report['capital'], refreshed=len(refreshed_b))
        return updated

    class Owner:
        def __init__(self):
            self.settled = True

        def observe(self, basis, *, deadline):
            return {'state': 'available', 'refreshed': basis.get('refreshed')}

    strat_a = SimpleNamespace(_initial_capital_basis=None, inputs=SimpleNamespace(capital_baseline={'b': 1}, cash_anchor={'c': 1}))
    strat_b = SimpleNamespace(_initial_capital_basis=None, inputs=SimpleNamespace(capital_baseline={'b': 2}, cash_anchor={'c': 2}))
    kwargs = dict(
        capital_strategies={'strat_a': strat_a, 'strat_b': strat_b},
        readers={'strat_a': Reader('strat_a'), 'strat_b': Reader('strat_b')},
        return_valuations={'strat_a': Owner(), 'strat_b': Owner()},
        allocation=None,
        refresh_capital_report=refresh_capital_report,
        owned_return_basis=lambda *a, **k: None,
        seed_shared_return=lambda *a, **k: None,
    )

    # First failure on strat_a must NOT stop strat_b, and must keep strat_a's original timestamp intact.
    _refresh_accounts_once(control, publisher, **kwargs)
    assert publisher.reports['strat_b']['capital']['refreshed'] == 1
    assert publisher.reports['strat_b']['capital_return']['state'] == 'available'
    assert publisher.reports['strat_a']['capital']['observed_at'] == now.isoformat()
    assert 'capital_return' not in publisher.reports['strat_a']
    assert (control / 'capital-refresh-failure.json').is_file()

    # Second consecutive failure must NOT raise FileExistsError or stop strat_b.
    _refresh_accounts_once(control, publisher, **kwargs)
    assert publisher.reports['strat_b']['capital']['refreshed'] == 2

    # Once strat_a recovers, it resumes refreshing normally.
    fail_a = False
    _refresh_accounts_once(control, publisher, **kwargs)
    assert publisher.reports['strat_a']['capital_return']['state'] == 'available'
    assert publisher.reports['strat_a']['capital']['refreshed'] == 3


@pytest.mark.parametrize('diagnostic_unavailable', [False, True])
def test_shutdown_cleanup_continues_past_worker_and_receipt_errors(tmp_path, monkeypatch, diagnostic_unavailable):
    from guanheng_wt_runtime import execution_configured as execution

    control = tmp_path / 'control'
    control.mkdir()
    refresh_stop = Event()
    calls = []

    class BadWorker:
        pending = True

        def request_close(self):
            calls.append('worker_request')

        def close(self, deadline):
            calls.append('worker_close')
            raise RuntimeError('worker_close_exploded')

    class Refresher:
        pending = False

        def join_until(self, deadline):
            calls.append('refresher_join')
            return True

    class Allocation:
        def close(self, deadline):
            calls.append('allocation_close')
            return True

    from guanheng_wt_runtime.execution_strategy import CtaBridgeError

    # Pre-create signal-workers-closed.json so open('x') raises FileExistsError (OSError).
    (control / 'signal-workers-closed.json').write_text('{}', encoding='ascii')
    if diagnostic_unavailable:
        # 诊断文件占用且备用 stderr 已关闭，继续核对原 worker 和分账回收。
        (control / 'callback-failure.json').write_text('{}', encoding='ascii')

        def broken_output(*args, **kwargs):
            raise BrokenPipeError('synthetic stderr closed')

        monkeypatch.setattr(execution, 'print', broken_output, raising=False)

    with pytest.raises(CtaBridgeError, match='signal_worker_close_unconfirmed'):
        execution._shutdown_runtime_resources(
            control,
            refresh_stop=refresh_stop,
            workers=(BadWorker(),),
            refresher=Refresher(),
            allocation=Allocation(),
            last_error=RuntimeError('original_business_fault'),
            attribution=None,
            close_timeout=0.5,
        )

    assert refresh_stop.is_set()
    assert calls == ['worker_request', 'worker_close', 'refresher_join', 'allocation_close']
    assert (control / 'callback-failure.json').is_file()
    assert (control / 'capital-refresh-closed.json').is_file()
    assert (control / 'allocation-checkpoint-closed.json').is_file()


def test_market_window_rollover_waits_without_crashing_and_rejects_lookahead(tmp_path):
    from guanheng_strategy_core.contracts import canonical_bytes
    from guanheng_strategy_v1 import SYMBOLS
    from guanheng_wt_runtime.execution_market_window import MarketWindowFile
    from guanheng_wt_runtime.execution_strategy import CtaBridgeError
    from guanheng_wt_runtime.profile_facts import quote_value
    from tests.integration.current_auxiliary.test_kernel import current_request

    req = current_request()
    roles = dict.fromkeys(SYMBOLS, {})
    fields = dict(
        schema='guanheng.qmt-native-analysis-window.v1',
        analysis_ready=True,
        units=dict(price='CNY', volume='lot', amount='unknown'),
        input_sha256='a' * 64,
        native_output_sha256='b' * 64,
        native_identity={},
        references=[],
        factor_events=roles,
        native_securities=roles,
        selection={},
        qualification={},
    )
    path = tmp_path / 'current-window.json'
    path.write_bytes(canonical_bytes(dict(fields, history=req.history, analysis=req.analysis, current_view=req.current_view)))
    window = MarketWindowFile(path, 600)

    # Normal publication rollover: received_at is 2s after decision_cutoff, known_at <= received_at.
    earlier_cutoff = replace(req, decision_cutoff=req.current_view.received_at - timedelta(seconds=2))
    rolled = window.read(earlier_cutoff, deadline=_deadline())
    assert rolled.request is None
    assert rolled.reason == 'market_window_future'

    # Next cycle with updated cutoff reads and succeeds normally; mutating publication must not pollute cache.
    fresh_req = replace(req, decision_cutoff=req.current_view.received_at + timedelta(seconds=1))
    valid = window.read(fresh_req, deadline=_deadline())
    assert valid.request is not None
    assert valid.reason is None
    valid.publication['units']['price'] = 'mutated'
    cached = window.read(fresh_req, deadline=_deadline())
    assert cached.publication['units']['price'] == 'CNY'

    # Corrupted lookahead (known_at > received_at) must still fail hard.
    corrupted_view = replace(req.current_view, received_at=req.analysis.known_at - timedelta(seconds=5))
    path.write_bytes(canonical_bytes(dict(fields, history=req.history, analysis=req.analysis, current_view=corrupted_view)))
    with pytest.raises(CtaBridgeError, match='market_window_future'):
        window.read(fresh_req, deadline=_deadline())

    # quote_value same-day applied tick allows minor source clock lead, rejects far-future/stale ticks.
    from guanheng_wt_runtime.execution_configured import RetainedStrategy

    now = datetime(2026, 12, 1, 2, 0, 0, tzinfo=timezone.utc)  # 10:00:00+08:00
    ahead_tick = SimpleNamespace(action_date=20261201, action_time=100003000, price_cny=1.234)
    ctx_same_day = SimpleNamespace(event=SimpleNamespace(tdate=20261201), quote=lambda _s: ahead_tick)
    price, _ = quote_value(ctx_same_day, 'SSE.ETF.510300', Fraction('0.001'), now=now, max_age=60)
    assert price == Fraction('1.234')
    # Expired after 60s even on same day.
    assert quote_value(ctx_same_day, 'SSE.ETF.510300', Fraction('0.001'),
                       now=now + timedelta(seconds=65), max_age=60) is None
    # Corrupted far-future timestamp (+4h) on same day must be rejected by both quote_value and _current_quotes.
    bad_future_tick = SimpleNamespace(action_date=20261201, action_time=140000000, price_cny=1.234)
    ctx_bad_future = SimpleNamespace(event=SimpleNamespace(tdate=20261201), quote=lambda _s: bad_future_tick)
    assert quote_value(ctx_bad_future, 'SSE.ETF.510300', Fraction('0.001'), now=now, max_age=60) is None
    strat = RetainedStrategy.__new__(RetainedStrategy)
    strat.execution = ('510300.SH',)
    strat.mapping = {'510300.SH': 'SSE.ETF.510300'}
    strat.capital_market = {'max_age_seconds': 60}
    assert strat._current_quotes(ctx_same_day, now)[0] == {'510300.SH': 1.234}
    assert strat._current_quotes(ctx_same_day, now + timedelta(seconds=65)) is None
    assert strat._current_quotes(ctx_bad_future, now) is None
    ctx_other_day = SimpleNamespace(event=SimpleNamespace(tdate=20261130), quote=lambda _s: ahead_tick)
    assert quote_value(ctx_other_day, 'SSE.ETF.510300', Fraction('0.001'), now=now, max_age=60) is None


def test_prior_strategy_observations_reads_above_1mib_projection(tmp_path):
    from guanheng_wt_runtime.execution_recovery import (
        STRATEGIES_PROJECTION_MAX_BYTES,
        canonical,
        prior_strategy_observations,
    )

    assert STRATEGIES_PROJECTION_MAX_BYTES == 4 * 1024 * 1024
    prev_dir = tmp_path / 'prev-ctrl'
    prev_dir.mkdir()
    prev_exec = {'budget': {'run_ms': 0}, 'trader': {'account': 'SYNTHETIC'}}
    raw_exec = canonical(prev_exec)
    exec_sha = hashlib.sha256(raw_exec).hexdigest()
    (prev_dir / 'execution.json').write_bytes(raw_exec)
    (prev_dir / 'ready.json').write_bytes(canonical({
        'control_id': 'prev-ctrl',
        'pid': 4242,
        'config_sha256': exec_sha,
    }))
    large_payload = {'schema': 'guanheng.configured-cta-observation.v2', 'control_id': 'prev-ctrl',
                     'pid': 4242, 'config_sha256': exec_sha,
                     'strategies': {'s1': {'capital': {'nav_cny': '1000'}, 'padding': 'x' * (1500 * 1024)}}}
    (prev_dir / 'strategies.json').write_bytes(canonical(large_payload))

    current = {'budget': {'run_ms': 0}, 'trader': {'account': 'SYNTHETIC'},
               'recovery': {'mode': 'resume_reconciled'}}
    transition = {'predecessor_control_directory': str(prev_dir), 'predecessor_configuration_sha256': exec_sha}
    with patch('guanheng_wt_runtime.execution_recovery.load_transition', return_value=(transition, None)), \
            patch('guanheng_wt_runtime.execution_recovery.state_origin', return_value=None):
        items = list(prior_strategy_observations(current, 's1', deadline=_deadline()))
    assert len(items) == 1
    assert items[0][0]['capital']['nav_cny'] == '1000'


def test_projection_publisher_preview_does_not_block_on_slow_refresh_and_drops_stale_frame(tmp_path):
    from guanheng_wt_runtime import execution_configured as mod

    control = tmp_path / 'control'
    control.mkdir()
    pub = mod._ProjectionPublisher(control, 'ctrl', 'a' * 64, 1, lambda: {'setters': 0})
    old_report = {'sequence': 1}
    pub.publish('s1', old_report, deadline=_deadline())

    write_entered = Event()
    release_write = Event()
    real_write = mod._write_projection

    def slow_write(temp, target, raw, deadline):
        write_entered.set()
        assert release_write.wait(5)
        return real_write(temp, target, raw, deadline)

    with patch.object(mod, '_write_projection', slow_write):
        t = Thread(target=lambda: pub.publish('s2', {'sequence': 1}, deadline=_deadline()))
        t.start()
        assert write_entered.wait(3)
        # Foreground preview=True must complete quickly without blocking on io_lock.
        t0 = time.monotonic()
        pub.publish('s1', {'sequence': 2}, preview=True, deadline=t0 + 0.5)
        assert time.monotonic() - t0 < 0.4
        release_write.set()
        t.join(3)
        assert not t.is_alive()

    # Fetch the actual internal stored report via snapshot_report so stale refresh behavior is genuinely tested.
    real_old, acquired = pub.snapshot_report('s1', _deadline())
    assert acquired and real_old == {'sequence': 1, 'native_setter_count': 0}
    # Matching expected_report updates disk and advances sequence.
    pub.publish('s1', {'sequence': 1, 'refreshed': True}, refresh=True, expected_report=real_old, history_revision=5, deadline=_deadline())
    assert pub.reports['s1']['refreshed'] is True
    assert pub.history_revisions['s1'] == 5
    disk = json.loads((control / 'strategies.json').read_bytes())
    assert disk['strategies']['s1']['refreshed'] is True

    # Unchanged report refresh still updates history_revision without extra write failure.
    current_rep, _ = pub.snapshot_report('s1', _deadline())
    pub.publish('s1', dict(current_rep), refresh=True, expected_report=current_rep, history_revision=6, deadline=_deadline())
    assert pub.history_revisions['s1'] == 6

    # Stale refresh referencing superseded real_old must not overwrite newer report on disk.
    newer = {'sequence': 2, 'fresh': True}
    pub.publish('s1', newer, deadline=_deadline())
    pub.publish('s1', {'sequence': 1, 'stale': True}, refresh=True, expected_report=real_old, deadline=_deadline())
    assert pub.reports['s1']['sequence'] == 2
    disk = json.loads((control / 'strategies.json').read_bytes())
    assert disk['strategies']['s1']['sequence'] == 2


def test_account_allocation_cached_schema_and_post_commit_idempotent_reread(tmp_path):
    from guanheng_wt_runtime.account_allocation import (
        AccountAllocation,
        AccountSnapshot,
        AllocationError,
        BookIdentity,
        CommonPrice,
        FillFact,
        GroupBinding,
        OwnedPosition,
        PreparedCommand,
        StrategySeed,
        Target,
        TargetIntent,
        WTChild,
    )

    sha = 'a' * 64
    now_iso = datetime.now(timezone.utc).isoformat()
    identity = BookIdentity(sha, str(uuid4()), 'b' * 64)
    book = AccountAllocation(tmp_path, identity, owner_check=lambda: None, wal=True)
    try:
        book.initialize(
            (StrategySeed('s1', '1.0', Decimal('100000'), (), 0, ('SSE.ETF.510300',)),),
            Decimal('0'),
            AccountSnapshot(1, '2026-12-01', Decimal('100000'), (), sha),
            deadline=_deadline(),
        )
        book.record_targets(
            TargetIntent(str(uuid4()), 's1', 1, (Target('SSE.ETF.510300', 1000, Decimal('2.00')),), sha, now_iso),
            deadline=_deadline(),
        )
        plan_id = str(uuid4())
        common = CommonPrice('SSE.ETF.510300', Decimal('2.00'), now_iso, sha, ('s1', 's2'), True)
        book.plan(plan_id, (common,), deadline=_deadline())
        assert book._verified_schema_version is not None
        gid = str(uuid4())
        cmd = PreparedCommand(gid, 'wt-1', str(uuid4()), sha, 1000, Decimal('2.00'))
        book.bind_group(plan_id, GroupBinding(gid, 'SSE.ETF.510300', 'buy', 1000, Decimal('2.00'), Decimal('5.00')), deadline=_deadline())
        book.record_wt_child(WTChild(group_id=gid, wt_order_id='wt-1', quantity=1000, limit_price_cny=Decimal('2.00'), source_sha256=sha), deadline=_deadline())
        book.bind_prepared(cmd, deadline=_deadline())

        # Simulate post-COMMIT deadline timeout on apply_fill: SQLite commits, caller gets TimeoutError('allocation_deadline'),
        # and subsequent re-read / replay with same fill_id is strictly idempotent (applied once).
        calls = [0]
        def post_commit_timeout_clock():
            calls[0] += 1
            # Trigger deadline right after COMMIT inside _transaction (the final self._check(deadline)).
            return 100.0 if calls[0] >= 7 else 0.0
        book.clock = post_commit_timeout_clock
        fill = FillFact('fill-1', cmd.command_id, 1000, Decimal('2.00'), Decimal('2000.00'), Decimal('1.00'),
                        '2026-12-01', '2026-12-02', sha, 'SSE.ETF.510300', 'buy')
        with pytest.raises(TimeoutError, match='allocation_deadline'):
            book.apply_fill(fill, deadline=50.0)
        book.clock = time.monotonic
        assert book.apply_fill(fill, deadline=_deadline()) is False
        assert book.view('s1', deadline=_deadline()).positions[0].quantity == 1000

        # Live schema tampering while connection stays open must be caught via PRAGMA schema_version change.
        with closing(sqlite3.connect(book.path)) as db2, db2:
            db2.execute('DROP TRIGGER asa_pending_fee_group_insert')
        with pytest.raises(AllocationError, match='storage_invalid'):
            book.view('s1', deadline=_deadline())
    finally:
        assert book.close(_deadline())

    # Tampered triggers remain rejected on reopen.
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None, require_existing=True)
    with pytest.raises(AllocationError, match='storage_invalid'):
        reopened.view('s1', deadline=_deadline())


def test_account_allocation_external_ddl_revalidates_fee_groups_and_trigger_sql(tmp_path):
    from guanheng_wt_runtime.account_allocation import (
        AccountAllocation,
        AccountSnapshot,
        AllocationError,
        BookIdentity,
        CommonPrice,
        FillFact,
        GroupBinding,
        PreparedCommand,
        StrategySeed,
        Target,
        TargetIntent,
        WTChild,
    )

    sha = 'a' * 64
    now_iso = datetime.now(timezone.utc).isoformat()

    def _seed_pending_fee_book(directory):
        identity = BookIdentity(sha, str(uuid4()), 'b' * 64)
        book = AccountAllocation(directory, identity, owner_check=lambda: None, wal=True)
        book.initialize(
            (StrategySeed('s1', '1.0', Decimal('100000'), (), 0, ('SSE.ETF.510300',)),),
            Decimal('0'),
            AccountSnapshot(1, '2026-12-01', Decimal('100000'), (), sha),
            deadline=_deadline(),
        )
        book.record_targets(
            TargetIntent(str(uuid4()), 's1', 1, (Target('SSE.ETF.510300', 1000, Decimal('2.00')),), sha, now_iso),
            deadline=_deadline(),
        )
        plan_id = str(uuid4())
        book.plan(plan_id, (CommonPrice('SSE.ETF.510300', Decimal('2.00'), now_iso, sha, ('s1', 's2'), True),), deadline=_deadline())
        gid = str(uuid4())
        cmd = PreparedCommand(gid, 'wt-1', str(uuid4()), sha, 1000, Decimal('2.00'))
        book.bind_group(plan_id, GroupBinding(gid, 'SSE.ETF.510300', 'buy', 1000, Decimal('2.00'), Decimal('5.00')), deadline=_deadline())
        book.record_wt_child(WTChild(group_id=gid, wt_order_id='wt-1', quantity=1000, limit_price_cny=Decimal('2.00'), source_sha256=sha), deadline=_deadline())
        book.bind_prepared(cmd, deadline=_deadline())
        book.apply_fill(
            FillFact('fill-ddl-1', cmd.command_id, 1000, Decimal('2.00'), Decimal('2000.00'), None,
                     '2026-12-01', '2026-12-02', sha, 'SSE.ETF.510300', 'buy'),
            deadline=_deadline(),
        )
        return book

    # 1. Valid harmless DDL on a 2nd connection bumps schema_version; next tx re-verifies cleanly and updates cached schema_version.
    d1 = tmp_path / 'valid_ddl'
    d1.mkdir()
    b1 = _seed_pending_fee_book(d1)
    try:
        v_before = b1._verified_schema_version
        with closing(sqlite3.connect(b1.path)) as db2, db2:
            db2.execute('CREATE INDEX IF NOT EXISTS test_external_idx ON asa_events(identity)')
        assert b1.view('s1', deadline=_deadline()).positions[0].quantity == 1000
        # Read-only view rolls back without committing, then next write commits and caches new schema_version.
        assert b1.record_targets(
            TargetIntent(str(uuid4()), 's1', 2, (Target('SSE.ETF.510300', 1000, Decimal('2.00')),), sha, now_iso),
            deadline=_deadline(),
        ) is None
        assert b1._verified_schema_version is not None and b1._verified_schema_version > v_before
    finally:
        assert b1.close(_deadline())

    # 2. Same-name & same-table trigger tampered with a no-op SQL body must fail even though name+tbl_name match.
    d2 = tmp_path / 'tampered_trigger_sql'
    d2.mkdir()
    b2 = _seed_pending_fee_book(d2)
    try:
        with closing(sqlite3.connect(b2.path)) as db2, db2:
            db2.execute('DROP TRIGGER asa_pending_fee_group_insert')
            db2.execute('CREATE TRIGGER asa_pending_fee_group_insert AFTER INSERT ON asa_record BEGIN SELECT 1; END')
        with pytest.raises(AllocationError, match='storage_invalid'):
            b2.view('s1', deadline=_deadline())
    finally:
        assert b2.close(_deadline())

    # 3. Derived asa_pending_fee_group count tampering combined with schema_version bump must fail on slow-path recheck.
    d3 = tmp_path / 'tampered_fee_counts'
    d3.mkdir()
    b3 = _seed_pending_fee_book(d3)
    try:
        with closing(sqlite3.connect(b3.path)) as db2, db2:
            db2.execute('UPDATE asa_pending_fee_group SET pending_count = pending_count + 5')
            db2.execute('CREATE INDEX IF NOT EXISTS test_bump_schema_idx ON asa_events(identity)')
        with pytest.raises(AllocationError, match='storage_invalid'):
            b3.view('s1', deadline=_deadline())
    finally:
        assert b3.close(_deadline())


def test_partial_set_targets_readback_failure_is_not_silently_skipped():
    from guanheng_wt_runtime.execution_configured import RetainedStrategy
    from guanheng_wt_runtime.execution_strategy import BrokerObservationValue, CtaBridgeError

    @dataclass(frozen=True)
    class DummyRequest:
        cycles: tuple
        cycles_captured_at: datetime
        cycles_valid_until: datetime
        decision_cutoff: datetime
        previous_exits: tuple
        history: object

    strategy = RetainedStrategy.__new__(RetainedStrategy)
    now = datetime.now(timezone.utc)
    request = DummyRequest(
        cycles=(), cycles_captured_at=now, cycles_valid_until=now + timedelta(seconds=60),
        decision_cutoff=now, previous_exits=(), history=SimpleNamespace(observations=()),
    )
    strategy.inputs = SimpleNamespace(capital_baseline=None, request=request, policy=object())
    strategy.execution = ('510300.SH', '510050.SH')
    strategy.mapping = {'510300.SH': 'SSE.ETF.510300', '510050.SH': 'SSE.ETF.510050'}
    strategy.targets = tuple(strategy.mapping.values())
    strategy.id = 's1'
    strategy.execution_enabled = True
    strategy.seconds = 2
    strategy.max_age = 300
    strategy.sequence = 0
    strategy.initialized = True
    old_state = SimpleNamespace(target='old', targets=())
    strategy.state = old_state
    strategy.exits = ()
    strategy.cycles = {}
    strategy.flat_sources = {}
    strategy.allocation = None
    strategy.allocation_observation = None
    strategy.deal_history = None
    strategy.recovery_state = None
    strategy.recovery = 'record_clean'
    strategy.restored_state_id = None
    strategy.restored_sequence = None
    strategy.capital_reader = None
    strategy.capital_observation = None
    strategy.market_window = None
    strategy.input_digest = None
    strategy.capital_market = None
    strategy.publish = lambda *a, **kw: None
    @dataclass(frozen=True)
    class DummyBasis:
        native_nav_verified: bool = True

    @dataclass(frozen=True)
    class DummyObj:
        pass

    strategy._state_payload = lambda *_: '{}'
    strategy._store_state = lambda *_: pytest.fail('must not commit state after partial set_targets failure')
    strategy._capture = lambda *a, **kw: (DummyBasis(), {'510300.SH': 2.0, '510050.SH': 3.0}, DummyObj(), DummyObj())
    strategy._execution_capture = lambda *a: (DummyBasis(), DummyObj(), DummyObj())
    strategy._exit_values = lambda *_: ()
    strategy._buy_fee_basis = lambda *a: DummyBasis()

    ms = int(now.timestamp() * 1000)
    context = SimpleNamespace(
        event=SimpleNamespace(kind=4, epoch=1),
        broker_observation=lambda: BrokerObservationValue(True, True, 1, ms, 1, ms, ms, 100000.0, 100000.0, ()),
        broker_trades=lambda: None,
        bars=lambda *a: (),
        price=lambda _s: 2.0,
        pending_orders=lambda: (),
        set_targets=lambda _vec: (('SSE.ETF.510300', 100), ('SSE.ETF.510050', 0)),  # partial mismatch
    )
    decision = SimpleNamespace(
        target='new',
        result=SimpleNamespace(to_dict=lambda: {'input_sha256': 'a' * 64, 'next_exits': ()}),
    )
    @dataclass(frozen=True)
    class DummyState:
        target: str
        targets: tuple = ()

    @dataclass(frozen=True)
    class DummySubmitTarget:
        symbol: str
        shares: int

    @dataclass(frozen=True)
    class DummyOutcome:
        state: DummyState
        submit_targets: tuple
        status: str
        reason: str

    outcome = DummyOutcome(
        state=DummyState(target='new'),
        submit_targets=(DummySubmitTarget(symbol='510300.SH', shares=100), DummySubmitTarget(symbol='510050.SH', shares=200)),
        status='rebalancing',
        reason='target',
    )
    with patch('guanheng_wt_runtime.retained_evaluation.evaluate_retained', return_value=decision), \
            patch('guanheng_wt_runtime.retained_evaluation.advance_retained', return_value=(outcome, None)):
        with pytest.raises(CtaBridgeError, match='target_readback'):
            strategy.callback(context)
    assert strategy.state is old_state


def test_post_commit_projection_capacity_isolated_and_shutdown_guards_allocation(tmp_path):
    from guanheng_wt_runtime.execution_configured import (
        _ProjectionPublisher,
        _refresh_accounts_once,
        _shutdown_runtime_resources,
        RetainedStrategy,
    )
    from guanheng_wt_runtime.execution_recovery import STRATEGIES_PROJECTION_MAX_BYTES
    from guanheng_wt_runtime.execution_strategy import BrokerObservationValue, CtaBridgeError

    control = tmp_path / 'control'
    control.mkdir()
    pub = _ProjectionPublisher(control, 'ctrl', 'a' * 64, 1, lambda: {'setters': 0})
    half = 'y' * (STRATEGIES_PROJECTION_MAX_BYTES // 2 + 1024)
    # Seed B smaller first, then enlarge B after A's preview passes.
    pub.publish('strat_b', {'sequence': 1}, deadline=_deadline())

    # 1. Shutdown must check stop_event between strategies and avoid closing allocation while refresher is live.
    stop_evt = Event()
    stop_evt.set()
    alloc_calls = []

    @dataclass(frozen=True)
    class StubHistStrategy:
        revision: int = 1

    @dataclass(frozen=True)
    class StubHistObs:
        strategy: StubHistStrategy
        account_revision: int = 1
        account_source_sha256: str = 'a' * 64
        trading_day: str = '2026-12-01'
        opening_cycles: dict = None
        book_scope_sha256: str = 'b' * 64
        observed_at: str = '2026-12-01T00:00:00+00:00'
        targets: dict = None
        fills: tuple = ()
        fills_truncated: bool = False
        position_costs: dict = None

    class StubAllocation:
        strategy_ids = ('strat_a', 'strat_b')

        def strategy_history(self, sid, *, deadline):
            alloc_calls.append(sid)
            return StubHistObs(strategy=StubHistStrategy(1), opening_cycles={}, targets={})

        def close(self, deadline):
            alloc_calls.append('close')
            return True

    pub.publish('strat_a', {'sequence': 1, 'allocation_observation': {'strategy': {'revision': 1}, 'fills': (), 'fills_truncated': False}}, deadline=_deadline())
    _refresh_accounts_once(
        control, pub, capital_strategies={}, readers={}, return_valuations={},
        allocation=StubAllocation(), refresh_capital_report=lambda *a, **k: {},
        owned_return_basis=lambda *a, **k: None, seed_shared_return=lambda *a, **k: None,
        stop_event=stop_evt,
    )
    assert alloc_calls == []

    # Without stop_event, two consecutive empty-change refreshes must query strategy_history only once.
    alloc_hist = StubAllocation()
    _refresh_accounts_once(
        control, pub, capital_strategies={}, readers={}, return_valuations={},
        allocation=alloc_hist, refresh_capital_report=lambda *a, **k: {},
        owned_return_basis=lambda *a, **k: None, seed_shared_return=lambda *a, **k: None,
    )
    _refresh_accounts_once(
        control, pub, capital_strategies={}, readers={}, return_valuations={},
        allocation=alloc_hist, refresh_capital_report=lambda *a, **k: {},
        owned_return_basis=lambda *a, **k: None, seed_shared_return=lambda *a, **k: None,
    )
    assert alloc_calls == ['strat_a']

    class HungRefresher:
        pending = True

        def join_until(self, deadline):
            return False

    alloc = StubAllocation()
    with pytest.raises(CtaBridgeError, match='capital_refresh_close_unconfirmed'):
        _shutdown_runtime_resources(
            control, refresh_stop=Event(), workers=(), refresher=HungRefresher(),
            allocation=alloc, close_timeout=0.05,
        )
    assert 'close' not in alloc_calls

    # 2. Two-strategy post-commit capacity breach must NOT crash RetainedStrategy.callback or repeat set_targets.
    @dataclass(frozen=True)
    class DummyRequest:
        cycles: tuple
        cycles_captured_at: datetime
        cycles_valid_until: datetime
        decision_cutoff: datetime
        previous_exits: tuple
        history: object

    @dataclass(frozen=True)
    class DummyBasis:
        native_nav_verified: bool = True

    @dataclass(frozen=True)
    class DummyObj:
        pass

    @dataclass(frozen=True)
    class DummyState:
        target: str
        targets: tuple = ()

    @dataclass(frozen=True)
    class DummySubmitTarget:
        symbol: str
        shares: int

    @dataclass(frozen=True)
    class DummyOutcome:
        state: DummyState
        submit_targets: tuple
        status: str
        reason: str

    now = datetime.now(timezone.utc)
    req = DummyRequest((), now, now + timedelta(seconds=60), now, (), SimpleNamespace(observations=()))
    strategy = RetainedStrategy.__new__(RetainedStrategy)
    strategy.inputs = SimpleNamespace(capital_baseline=None, request=req, policy=object())
    strategy.execution = ('510300.SH',)
    strategy.mapping = {'510300.SH': 'SSE.ETF.510300'}
    strategy.targets = ('SSE.ETF.510300',)
    strategy.id = 'strat_a'
    strategy.execution_enabled = True
    strategy.seconds = 5
    strategy.max_age = 300
    strategy.sequence = 1
    strategy.initialized = True
    strategy.state = DummyState(target='old')
    strategy.exits = ()
    strategy.cycles = {}
    strategy.flat_sources = {}
    strategy.allocation = None
    strategy.allocation_observation = None
    strategy.deal_history = None
    strategy.recovery_state = None
    strategy.recovery = 'record_clean'
    strategy.restored_state_id = None
    strategy.restored_sequence = None
    strategy.capital_reader = None
    strategy.capital_observation = None
    strategy.market_window = None
    strategy.input_digest = None
    strategy.capital_market = None
    strategy._state_payload = lambda *_: '{}'
    strategy._store_state = lambda *_: None
    strategy._capture = lambda *a, **kw: (DummyBasis(), {'510300.SH': 2.0}, DummyObj(), DummyObj())
    strategy._execution_capture = lambda *a: (DummyBasis(), DummyObj(), DummyObj())
    strategy._exit_values = lambda *_: ()
    strategy._buy_fee_basis = lambda *a: DummyBasis()
    diagnostics = []
    strategy.round_diagnostic = lambda *a, **kw: diagnostics.append(kw)
    set_target_calls = []

    def publish_with_concurrent_growth(sid, value, *, preview=False, deadline):
        # Round 1: preview sees small strat_b and passes; concurrent refresh enlarges strat_b before post-commit publish.
        value = dict(value, big=half)
        if not preview and 'strat_b' not in pub.reports or pub.reports.get('strat_b', {}).get('sequence') == 1:
            if not preview:
                pub.publish('strat_b', {'sequence': 2, 'big': half}, deadline=deadline)
        return pub.publish(sid, value, preview=preview, deadline=deadline)

    strategy.publish = publish_with_concurrent_growth
    ms = int(now.timestamp() * 1000)
    context = SimpleNamespace(
        event=SimpleNamespace(kind=4, epoch=1),
        broker_observation=lambda: BrokerObservationValue(True, True, 1, ms, 1, ms, ms, 100000.0, 100000.0, ()),
        broker_trades=lambda: None,
        bars=lambda *a: (),
        price=lambda _s: 2.0,
        pending_orders=lambda: (),
        set_targets=lambda vec: set_target_calls.append(vec) or vec,
    )
    decision = SimpleNamespace(target='new', result=SimpleNamespace(to_dict=lambda: {'input_sha256': 'a' * 64, 'next_exits': ()}))
    outcome = DummyOutcome(DummyState('new'), (DummySubmitTarget('510300.SH', 100),), 'rebalancing', 'target')
    before_bytes = (control / 'strategies.json').read_bytes()
    with patch('guanheng_wt_runtime.retained_evaluation.evaluate_retained', return_value=decision), \
            patch('guanheng_wt_runtime.retained_evaluation.advance_retained', return_value=(outcome, None)):
        # Round 1: post-commit capacity overflow degrades gracefully with diagnostic and keeps prior report.
        strategy.callback(context)
        assert len(set_target_calls) == 1
        assert strategy.state.target == 'new'
        assert len(diagnostics) == 1 and diagnostics[0]['reason'] == 'committed_projection_capacity'
        assert json.loads((control / 'strategies.json').read_bytes())['strategies']['strat_a']['sequence'] == 1

        # Round 2: strat_b remains oversized -> preview fails cleanly with projection_capacity, no duplicate set_targets!
        strategy.callback(context)
        assert len(set_target_calls) == 1
        assert len(diagnostics) == 2 and diagnostics[1]['reason'] == 'projection_capacity'
        assert json.loads((control / 'strategies.json').read_bytes())['strategies']['strat_a']['sequence'] == 1

        # Round 3: strat_b shrinks back within budget -> next callback publishes updated strat_a cleanly.
        pub.publish('strat_b', {'sequence': 3}, deadline=_deadline())
        strategy.publish = lambda sid, value, *, preview=False, deadline: pub.publish(sid, value, preview=preview, deadline=deadline)
        strategy.callback(context)
        assert len(set_target_calls) == 2
        disk = json.loads((control / 'strategies.json').read_bytes())
        assert disk['strategies']['strat_a']['sequence'] == 4
        assert disk['strategies']['strat_b']['sequence'] == 3
    assert len(before_bytes) > 0
