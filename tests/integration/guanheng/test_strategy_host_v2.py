"""V2 原生 wtpy 策略通用宿主（阶段 1）全链路验收测试。"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from threading import Thread
from time import sleep, time
from types import SimpleNamespace
from uuid import uuid4

import grpc
import pytest

ROOT = Path(__file__).resolve().parents[3]
for rel in ('strategies', 'src/QmtAdapters'):
    p = str(ROOT / rel)
    if p not in sys.path:
        sys.path.insert(0, p)

from attribution import publish as publish_attribution
from host.account_locks import AccountBusyError, AccountWriteLock
from host.adapters import AllocationBatchCoordinator, build_managed_cta_adapter, build_managed_hft_adapter
from host.drivers import QmtProxyDriver
from host.manifest import StrategyManifest
from host.process_identity import atomic_write_json, read_json
from host.runner import BacktestRunner, OnlineRunner


class _FakeRpcError(grpc.RpcError):
    def __init__(self, code):
        super().__init__()
        self._code = code

    def code(self):
        return self._code


def _install_mock_wtpy(monkeypatch):
    class BaseCtaStrategy:
        def __init__(self, name: str):
            self._name = name

        def name(self) -> str:
            return self._name

    class BaseHftStrategy(BaseCtaStrategy):
        pass

    class EngineType:
        ET_CTA = 'cta'
        ET_HFT = 'hft'

    fake_wtpy = SimpleNamespace(
        BaseCtaStrategy=BaseCtaStrategy,
        BaseHftStrategy=BaseHftStrategy,
        CtaContext=object,
        HftContext=object,
        EngineType=EngineType,
    )
    monkeypatch.setitem(sys.modules, 'wtpy', fake_wtpy)
    return fake_wtpy


def _write_pure_v2_strategy(root: Path, strategy_id: str = 'pure_v2_cta') -> Path:
    folder = root / strategy_id
    folder.mkdir(parents=True, exist_ok=True)
    manifest = {
        'schema_version': 2,
        'id': strategy_id,
        'name': '纯净 V2 CTA 测试策略',
        'engine': 'cta',
        'entrypoint': 'strategy:PureCta',
        'instruments': ['SSE.ETF.510300'],
        'fixed_instruments': False,
        'benchmarks': ['SSE.ETF.510300'],
        'execution': {
            'multi_instance': True,
            'position_policy': 'strict',
            'required_capabilities': ['quote_tick', 'history_kline'],
        },
        'market_data': {
            'online': {'mode': 'wt_local', 'adjustment': 'none'},
            'backtest': {'mode': 'sample_csv', 'adjustment': 'none', 'start': '2019-01-02', 'end': '2019-01-08'},
        },
        'parameters': {
            'period': {'label': '周期', 'type': 'string', 'default': 'm5', 'options': ['m1', 'm5', 'd1']},
            'barCnt': {'label': '读取根数', 'type': 'integer', 'default': 10, 'min': 2},
            'days': {'label': '窗口', 'type': 'integer', 'default': 5, 'min': 2},
            'allocation_cash': {'label': '分账本金', 'type': 'number', 'default': 0, 'min': 0, 'modes': ['online']},
        },
        'constraints': [
            {'rule': 'gte', 'left': 'barCnt', 'right': 'days', 'message': '读取根数须不小于窗口'}
        ],
    }
    (folder / 'strategy.json').write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
    (folder / 'strategy.py').write_text(
        """from wtpy import BaseCtaStrategy


class PureCta(BaseCtaStrategy):
    def __init__(self, name: str, code: str, period: str = 'm5', barCnt: int = 10, days: int = 5):
        super().__init__(name)
        self.code = code
        self.period = period
        self.bar_cnt = barCnt
        self.days = days
        self.ticks_seen = []
        self.calc_seen = []

    def on_init(self, context):
        context.stra_prepare_bars(self.code, self.period, self.bar_cnt, isMain=True)

    def on_tick(self, context, stdCode, newTick):
        self.ticks_seen.append((stdCode, newTick['price']))

    def on_calculate(self, context):
        bars = context.stra_get_bars(self.code, self.period, self.bar_cnt, isMain=True)
        if bars is None or len(bars.closes) < self.days:
            return
        self.calc_seen.append(float(bars.closes[-1]))
        context.stra_set_position(self.code, 100, 'signal')
""",
        encoding='utf-8',
    )
    return folder


def test_v2_manifest_parsing_constraints_and_options(tmp_path):
    folder = _write_pure_v2_strategy(tmp_path)
    m_online = StrategyManifest(folder, 'pure_v2_cta', 'online')
    m_bt = StrategyManifest(folder, 'pure_v2_cta', 'backtest')

    assert 'allocation_cash' in m_online.fields
    assert 'allocation_cash' not in m_bt.fields

    # 扁平简写覆盖
    resolved = m_online.resolve_settings({'days': 8, 'barCnt': 12, 'period': 'm1'})
    assert resolved['parameters']['days'] == 8
    assert resolved['parameters']['period'] == 'm1'

    # 枚举校验与跨字段约束校验
    with pytest.raises(ValueError, match='允许选项'):
        m_online.resolve_settings({'period': 'm15'})
    with pytest.raises(ValueError, match='读取根数须不小于窗口'):
        m_online.resolve_settings({'barCnt': 4, 'days': 6})


def test_main_bars_self_healing_does_not_leak_internal_ticks(monkeypatch):
    _install_mock_wtpy(monkeypatch)

    class NoTickSubStrategy:
        def __init__(self):
            self.ticks = []
            self.calcs = []

        def name(self):
            return 'no_tick_sub'

        def on_init(self, ctx):
            ctx.stra_prepare_bars('SSE.ETF.510300', 'm5', 3, isMain=True)

        def on_tick(self, ctx, code, tick):
            self.ticks.append((code, tick))

        def on_calculate(self, ctx):
            bars = ctx.stra_get_bars('SSE.ETF.510300', 'm5', 3, isMain=True)
            if bars is not None:
                self.calcs.append(list(bars.closes))

    warmup_available = [False]
    sub_calls = []
    hb_states = []

    class FakeHb:
        stop = SimpleNamespace(is_set=lambda: False)

        def update(self, **kw):
            hb_states.append(kw)

        def market(self):
            pass

        def decision(self, state='evaluated'):
            hb_states.append({'decision': state})

        def enter_callback(self):
            return True

        def leave_callback(self):
            pass

    def fake_online_bars(_ctx, _code, _period, count):
        if not warmup_available[0]:
            raise ValueError('窗口不足')
        return SimpleNamespace(closes=[1.0, 2.0, 3.0][:count], bartimes=[202612180935, 202612180940, 202612180945])

    user = NoTickSubStrategy()
    adapter = build_managed_cta_adapter(
        user,
        mode='online',
        observe_only=True,
        heartbeat=FakeHb(),
        online_bars_fn=fake_online_bars,
    )

    cur_time = [935]
    raw_ctx = SimpleNamespace(
        stra_get_date=lambda: 20261218,
        stra_get_time=lambda: cur_time[0],
        stra_sub_ticks=lambda c: sub_calls.append(c),
        stra_log_text=lambda _m: None,
    )

    # 启动首次取线为空：内部自动补订 Tick，但 initialization 仍未 ready
    adapter.on_init(raw_ctx)
    assert adapter.main_bars_ready is False
    assert sub_calls == ['SSE.ETF.510300']
    assert {'initialization': 'ready'} not in hb_states

    # 同一分钟收到内部重试 Tick：策略未订阅 Tick，不得泄漏到 user.on_tick
    adapter.on_tick(raw_ctx, 'SSE.ETF.510300', {'price': 3.5})
    assert user.ticks == []
    assert adapter.main_bars_ready is False

    # 下一分钟数据恢复：自动完成预热并标记 ready，且依然不向用户策略泄漏 on_tick
    warmup_available[0] = True
    cur_time[0] = 940
    adapter.on_tick(raw_ctx, 'SSE.ETF.510300', {'price': 3.6})
    assert adapter.main_bars_ready is True
    assert {'initialization': 'ready'} in hb_states
    assert user.ticks == []

    # 随后主周期闭合触发 on_calculate 正常执行
    adapter.on_calculate(raw_ctx)
    assert user.calcs == [[1.0, 2.0, 3.0]]


def test_replay_trace_zero_side_effect_and_exception_propagation(tmp_path, monkeypatch):
    _install_mock_wtpy(monkeypatch)
    from backtest_paths import ReplayTrace

    class AdjustedOnlyStrategy:
        def __init__(self, fail: bool = False):
            self.fail = fail
            self.events = []

        def name(self):
            return 'adj_only'

        def on_init(self, ctx):
            self.init_context = ctx
            ctx.stra_prepare_bars('SSE.ETF.510300-', 'd1', 2, isMain=True)

        def on_calculate(self, ctx):
            if self.fail:
                raise RuntimeError('回测策略内部异常')
            assert ctx is self.init_context
            bars = ctx.stra_get_bars('SSE.ETF.510300-', 'd1', 2, isMain=True)
            self.events.append(float(bars.closes[-1]))
            ctx.stra_set_position('SSE.ETF.510300', 100, 'buy')

    def run_once(with_trace: bool):
        mocker_calls = []
        bars_obj = SimpleNamespace(
            opens=[1.0, 1.1],
            highs=[1.2, 1.3],
            lows=[0.9, 1.0],
            closes=[1.05, 1.25],
            bartimes=[20240909, 20240910],
        )
        raw_ctx = SimpleNamespace(
            stra_prepare_bars=lambda c, p, n, isMain=False: mocker_calls.append(('prepare', c, p, n, isMain)),
            stra_get_bars=lambda c, p, n, isMain=False: (mocker_calls.append(('get_bars', c, p, n, isMain)), bars_obj)[1],
            stra_sub_ticks=lambda c: mocker_calls.append(('sub_ticks', c)),
            stra_set_position=lambda c, q, t, lp, sp: mocker_calls.append(('set_pos', c, q, t, lp, sp)),
            stra_get_position=lambda c, *_a: 0.0,
            stra_get_comminfo=lambda _c: SimpleNamespace(minlots=100, isStk=lambda: True),
            stra_get_date=lambda: 20240910,
            stra_get_time=lambda: 1500,
            stra_get_fund_data=lambda _f: 120.0,
        )
        out = tmp_path / ('trace_on' if with_trace else 'trace_off')
        out.mkdir()
        (out / '.guanheng-job.json').write_text(json.dumps({'key': 'job1', 'relative': 'r'}), encoding='utf-8')
        trace = ReplayTrace(out, 'd1', capital=100000) if with_trace else None
        stra = AdjustedOnlyStrategy()
        adapter = build_managed_cta_adapter(stra, mode='backtest', replay_trace=trace)
        adapter.on_init(raw_ctx)
        adapter.on_calculate(raw_ctx)
        adapter.raise_if_failed()
        return mocker_calls, stra.events

    calls_on, ev_on = run_once(True)
    calls_off, ev_off = run_once(False)
    # 开关 ReplayTrace 时，底层 CtaMocker 收到的取线、订阅和下单调用必须 100% 一致
    assert calls_on == calls_off
    assert ev_on == ev_off
    assert not any(c[0] == 'get_bars' and c[1] == 'SSE.ETF.510300' for c in calls_on)

    # 回调异常必须被捕获并在 raise_if_failed 时显式抛出
    bad_adapter = build_managed_cta_adapter(AdjustedOnlyStrategy(fail=True), mode='backtest')
    bad_adapter.on_calculate(SimpleNamespace())
    with pytest.raises(RuntimeError, match='回测策略内部异常'):
        bad_adapter.raise_if_failed()


def test_hft_mailbox_preserves_order_registration_before_trade_callbacks(monkeypatch):
    _install_mock_wtpy(monkeypatch)
    events = []

    class PureHft:
        def __init__(self):
            self.orders = {}

        def name(self):
            return 'pure_hft'

        def on_tick(self, ctx, stdCode, newTick):
            events.append('tick_enter')
            ids = ctx.stra_buy(stdCode, newTick['price'], 100, 'buy')
            for lid in ids:
                self.orders[lid] = 'active'
            events.append(('registered', dict(self.orders)))

        def on_order(self, ctx, localid, stdCode, isBuy, totalQty, leftQty, price, isCanceled, userTag):
            # 若回报抢在 stra_buy 返回登记之前执行，此处 self.orders 将找不到 localid！
            events.append(('on_order_saw', localid in self.orders, leftQty))
            if leftQty == 0 and localid in self.orders:
                self.orders.pop(localid)

        def on_trade(self, ctx, localid, stdCode, isBuy, qty, price, userTag):
            events.append(('on_trade_saw', localid in self.orders, qty, userTag))

    user = PureHft()
    adapter = build_managed_hft_adapter(user, mode='online', observe_only=False)

    def simulate_sync_stra_buy(stdCode, price, qty, userTag, flag):
        # 模拟 C++ TradeOwner 线程在 stra_buy 返回之前就异步推回成交与终态委托回报！
        done = []

        def trade_owner_push():
            adapter.on_trade(raw_ctx, 42, stdCode, True, qty, price, '')
            adapter.on_order(raw_ctx, 42, stdCode, True, qty, 0.0, price, False, userTag)
            done.append(True)

        t = Thread(target=trade_owner_push)
        t.start()
        t.join(timeout=2.0)
        assert done == [True]  # 证明 TradeOwner 线程完全未被阻塞（无死锁）！
        return [42]

    raw_ctx = SimpleNamespace(stra_buy=simulate_sync_stra_buy)
    adapter.on_tick(raw_ctx, 'SSE.ETF.510300', {'price': 3.5})

    assert events == [
        'tick_enter',
        ('registered', {42: 'active'}),
        ('on_trade_saw', True, 100, 'buy'),
        ('on_order_saw', True, 0.0),
    ]
    assert user.orders == {}


def test_allocation_subset_and_full_cohort_barrier(monkeypatch):
    _install_mock_wtpy(monkeypatch)
    submitted = []

    class FakeBook:
        def __init__(self, cash: int, qty: int = 0):
            self.cash = cash
            self.positions = {'510300.SH': [SimpleNamespace(quantity=qty)] if qty else []}

        def position(self, _sym, _day, _t0):
            q = sum(x.quantity for x in self.positions.get('510300.SH', []))
            return {'quantity': q, 'sellable_quantity': q}

    books = {'g/m1': FakeBook(500_000_000), 'g/m2': FakeBook(500_000_000)}
    fake_channel = SimpleNamespace(
        lock= build_managed_cta_adapter(SimpleNamespace(name=lambda: 'x'), mode='backtest')._turn_lock,
        group=SimpleNamespace(
            t0=frozenset(),
            has_pending=lambda **filters: False,
            books=lambda: books,
            cash_reserve=lambda side, px, qty, sym: px * qty,
        ),
        flush_pending=lambda: 20261218,
        submit=lambda decision, sym, day, px, targets, **kw: submitted.append((sym, day, px, dict(targets))),
    )

    coord = AllocationBatchCoordinator(
        channel=fake_channel,
        member_ids=['g/m1', 'g/m2'],
        std_code='SSE.ETF.510300',
        lot=100,
        allow_write_fn=lambda: True,
    )

    m1_ready = [True]
    m2_ready = [False]

    class MemberStra:
        def __init__(self, mid: str, target: int):
            self._mid = mid
            self.target = target

        def name(self):
            return self._mid

        def on_init(self, ctx):
            ctx.stra_prepare_bars('SSE.ETF.510300', 'm5', 2, isMain=True)

        def on_calculate(self, ctx):
            bars = ctx.stra_get_bars('SSE.ETF.510300', 'm5', 2, isMain=True)
            if bars is None:
                return
            pos = ctx.stra_get_position('SSE.ETF.510300')
            if pos == 0 and self.target > 0:
                ctx.stra_set_position('SSE.ETF.510300', self.target, 'buy')

    bars_ok = SimpleNamespace(closes=[3.0, 3.1], bartimes=[202612180935, 202612180940])
    a1 = build_managed_cta_adapter(
        MemberStra('m1', 100),
        mode='online',
        online_bars_fn=lambda *_a: bars_ok if m1_ready[0] else (_ for _ in ()).throw(ValueError('空')),
        allocation=coord,
        member_id='g/m1',
    )
    a2 = build_managed_cta_adapter(
        MemberStra('m2', 200),
        mode='online',
        online_bars_fn=lambda *_a: bars_ok if m2_ready[0] else (_ for _ in ()).throw(ValueError('空')),
        allocation=coord,
        member_id='g/m2',
    )

    cur_min = [935]
    ctx = SimpleNamespace(
        stra_get_date=lambda: 20261218,
        stra_get_time=lambda: cur_min[0],
        stra_get_price=lambda _c: 3.1,
        stra_sub_ticks=lambda _c: None,
        stra_log_text=lambda _m: None,
        stra_get_comminfo=lambda _c: SimpleNamespace(minlots=100, isStk=lambda: True),
    )

    a1.on_init(ctx)
    a2.on_init(ctx)
    # m2 首次取线为空：m1 单独进入 on_calculate 时整组不得发单
    a1.on_calculate(ctx)
    assert submitted == []

    # 校验分账严格读写子集拒绝不支持的参数与非 on_calculate 写入
    gctx = a1._wrap_ctx(ctx)
    with pytest.raises(ValueError, match='bonlyvalid'):
        gctx.stra_get_position('SSE.ETF.510300', bonlyvalid=True)
    with pytest.raises(ValueError, match='usertag'):
        gctx.stra_get_position('SSE.ETF.510300', usertag='tag1')
    with pytest.raises(ValueError, match='on_calculate'):
        gctx.stra_set_position('SSE.ETF.510300', 100, 'buy')
    a1._in_calculate = True
    try:
        with pytest.raises(ValueError, match='limitprice'):
            gctx.stra_set_position('SSE.ETF.510300', 100, 'buy', limitprice=3.0)
        with pytest.raises(ValueError, match='做空'):
            gctx.stra_enter_short('SSE.ETF.510300', 100, 'short')
    finally:
        a1._in_calculate = False

    # m2 在下一分钟预热恢复后，同一根闭合 K 线上两成员均返回后只合单提交一次
    m2_ready[0] = True
    cur_min[0] = 940
    a2.on_tick(ctx, 'SSE.ETF.510300', {'price': 3.1})
    assert coord.all_members_ready() is True

    a1.on_calculate(ctx)
    assert submitted == []  # m2 尚未返回本轮
    a2.on_calculate(ctx)
    assert len(submitted) == 1
    assert submitted[0][3] == {'g/m1': 100, 'g/m2': 200}
    # 同一根 K 线重复回调不会二次发单
    a1.on_calculate(ctx)
    a2.on_calculate(ctx)
    assert len(submitted) == 1


def test_allocation_writer_handover_accepts_old_mode(tmp_path):
    expected = dict(source_id='test', binding_id='test', active_trade_route='local_paper',
                    route_epoch=1, paper_ledger_generation='first')
    with AccountWriteLock(expected, run_id='a' * 32, strategy_id='manual', root=tmp_path) as lock:
        record = lock.commit_last_writer(writer_mode='allocation', db_path=tmp_path / 'db', client_id='test')
        assert lock.read_last_writer() == record
        legacy = dict(record, writer_mode='paper_allocation')
        lock.last_writer_path.write_text(json.dumps(legacy), encoding='utf8')
        assert lock.read_last_writer() == record
        assert json.loads(lock.last_writer_path.read_bytes()) == legacy


def test_account_lock_holder_and_last_writer_six_step_handover(tmp_path, monkeypatch):
    lock_root = tmp_path / 'user-locks'
    monkeypatch.setenv('GUANHENG_ACCOUNT_LOCK_ROOT', str(lock_root))

    expected = {
        'source_id': 'gjzq',
        'binding_id': 'gjzq-live',
        'active_trade_route': 'qmt_counter',
        'route_epoch': 2,
        'paper_ledger_generation': '',
    }

    with AccountWriteLock(expected, run_id='a' * 32, strategy_id='dual_thrust_etf', group_id='grp_alpha') as lock1:
        # 另一可写组（即便来自不同 state_root 或不同策略）争用同一账户时立即失败并准确报告 grp_alpha
        with pytest.raises(AccountBusyError, match='grp_alpha'):
            AccountWriteLock(expected, run_id='b' * 32, strategy_id='resonance_v1', group_id='grp_beta').acquire()

        old_db = tmp_path / 'old_commands.sqlite'
        old_db.touch()
        lock1.commit_last_writer(
            writer_mode='strict',
            db_path=old_db,
            client_id='client-alpha',
            expected=expected,
        )

    # 锁释放后，接任者读取旧 last-writer.json；若核销失败，原 last-writer.json 必须保持不变
    driver = QmtProxyDriver(ROOT)
    driver._ensure_qmt_protos()
    from qmt.proxy.v1 import orders_pb2 as orders

    with sqlite3.connect(old_db, isolation_level=None) as db:
        db.execute('CREATE TABLE owner (singleton INTEGER PRIMARY KEY CHECK(singleton=1), client BLOB, endpoint BLOB, binding BLOB)')
        db.execute('INSERT INTO owner VALUES (1, ?, ?, ?)', (b'client-alpha', b'127.0.0.1:18443', b'gjzq-live'))
        db.execute('CREATE TABLE commands (id BLOB PRIMARY KEY, kind BLOB, business_id BLOB, body BLOB, pending INTEGER NOT NULL)')
        req = orders.PlaceLimitOrderRequest()
        req.key.binding_id = 'gjzq-live'
        req.key.command_id = str(uuid4())
        for k, v in expected.items():
            setattr(req.key.expected, k, v)
        now_ms = int(time() * 1000)
        req.expires_at_ms = now_ms + 30_000
        db.execute(
            'INSERT INTO commands VALUES (?, ?, ?, ?, 1)',
            (req.key.command_id.encode(), b'place', b'biz-1', req.SerializeToString()),
        )

    driver = QmtProxyDriver(ROOT)

    class FakeSdk:
        timeout = 2.0
        reference = SimpleNamespace(
            GetRuntimeInfo=lambda *_a, **_kw: SimpleNamespace(
                role='business', process_generation='gen-1', server_time_ms=now_ms + 1000
            )
        )
        orders = SimpleNamespace(
            GetCommand=lambda *_a, **_kw: (_ for _ in ()).throw(_FakeRpcError(grpc.StatusCode.NOT_FOUND))
        )
        accounts = SimpleNamespace()

    with AccountWriteLock(expected, run_id='c' * 32, strategy_id='resonance_v1', group_id='grp_gamma') as lock2:
        # 1) 更换了不同 client_id 时，严禁把 NOT_FOUND 当未派发放行
        with pytest.raises(ValueError, match='原客户端 client-alpha'):
            driver._reconcile_previous_and_current_writers(
                sdk=FakeSdk(),
                client_id='client-other',
                expected=expected,
                process_generation='gen-1',
                proxy_server_ms=now_ms + 100_000,
                account_lock=lock2,
                current_commands_db=tmp_path / 'new_commands.sqlite',
                allocation_enabled=False,
                state_root=tmp_path / 'state1',
            )
        # 失败后旧 last-writer.json 仍指向 old_db
        assert read_json(lock2.last_writer_path)['db_path'] == str(old_db.resolve())

        # 2) 同一 client_id，但尚未超过 expires_at_ms + 2000ms 时继续阻断
        with pytest.raises(ValueError, match='安全截止窗口'):
            driver._reconcile_previous_and_current_writers(
                sdk=FakeSdk(),
                client_id='client-alpha',
                expected=expected,
                process_generation='gen-1',
                proxy_server_ms=now_ms + 1000,
                account_lock=lock2,
                current_commands_db=tmp_path / 'new_commands.sqlite',
                allocation_enabled=False,
                state_root=tmp_path / 'state1',
            )

        # 3) 同一 client_id 且 Proxy 时间已过 expires_at_ms + 2000ms 时安全核销为 pending=0
        FakeSdk.reference = SimpleNamespace(
            GetRuntimeInfo=lambda *_a, **_kw: SimpleNamespace(
                role='business', process_generation='gen-1', server_time_ms=req.expires_at_ms + 2500
            )
        )
        driver._reconcile_previous_and_current_writers(
            sdk=FakeSdk(),
            client_id='client-alpha',
            expected=expected,
            process_generation='gen-1',
            proxy_server_ms=req.expires_at_ms + 2500,
            account_lock=lock2,
            current_commands_db=tmp_path / 'new_commands.sqlite',
            allocation_enabled=False,
            state_root=tmp_path / 'state1',
        )
        with sqlite3.connect(old_db) as db:
            assert db.execute('SELECT COUNT(*) FROM commands WHERE pending=1').fetchone()[0] == 0


def test_online_runner_mock_e2e_stop_ready_and_attribution_from_run_json(tmp_path, monkeypatch):
    _install_mock_wtpy(monkeypatch)
    monkeypatch.setenv('GUANHENG_ACCOUNT_LOCK_ROOT', str(tmp_path / 'locks'))

    strat_root = tmp_path / 'strategies'
    shutil.copytree(ROOT / 'strategies/wtpy_demos/common', strat_root / 'wtpy_demos/common')
    shutil.copytree(ROOT / 'strategies/wtpy_demos/cta', strat_root / 'wtpy_demos/cta')
    _write_pure_v2_strategy(strat_root, 'pure_v2_cta')

    # 准备行情目录、日历与客户端证书包
    storage = tmp_path / 'market-data'
    (storage / 'history/rt').mkdir(parents=True)
    (storage / 'history/his').mkdir(parents=True)
    cal_file = storage / 'calendar/calendar.json'
    cal_file.parent.mkdir(parents=True)
    cal_file.write_text(json.dumps({'calendar_weekday_closures': {'SH': [], 'SZ': []}}), encoding='utf-8')

    conn_dir = tmp_path / 'conn'
    conn_dir.mkdir()
    for fname, content in (('ca.pem', 'CA'), ('client.pem', 'CERT'), ('client.key', 'KEY'), ('client.id', 'cli-01')):
        (conn_dir / fname).write_text(content, encoding='utf-8')
    (conn_dir / 'client.json').write_text(
        json.dumps({'ca_file': 'ca.pem', 'cert_file': 'client.pem', 'key_file': 'client.key', 'client_id_file': 'client.id'}),
        encoding='utf-8',
    )

    state_root = tmp_path / 'state'
    # 在工作区公共 strategies/online.local.json 放置部署配置（测试 3 级配置自动发现）
    (strat_root / 'online.local.json').write_text(
        json.dumps({
            'driver': 'qmt_proxy',
            'enable_execution': True,
            'trade_route': 'qmt_counter',
            'source_id': 'gjzq',
            'binding_id': 'gjzq-live',
            'storage_root': str(storage),
            'state_root': str(state_root),
            'client': str(conn_dir / 'client.json'),
        }),
        encoding='utf-8',
    )

    working_orders = []
    held_positions = []

    def make_obs():
        return SimpleNamespace(
            trading_day=20261218,
            process_generation='proc-gen-1',
            active_trade_route='qmt_counter',
            source_id='gjzq',
            binding_id='gjzq-live',
            route_epoch=1,
            paper_ledger_generation='',
            observed_at_ms=int(time() * 1000),
        )

    class FakeClient:
        timeout = 2.0

        def close(self):
            pass

        reference = SimpleNamespace(
            GetRuntimeInfo=lambda *_a, **_kw: SimpleNamespace(
                role='business',
                api_version=2,
                capabilities=['bound_commands'],
                process_generation='proc-gen-1',
                server_time_ms=int(time() * 1000),
                agent_ready=True,
                source_id='gjzq',
                HasField=lambda f: f == 'account',
                account=SimpleNamespace(
                    binding_id='gjzq-live',
                    active_trade_route='qmt_counter',
                    route_committed=True,
                    writes_enabled=True,
                    route_epoch=1,
                    paper_ledger_generation='',
                ),
            )
        )
        accounts = SimpleNamespace(
            GetAccount=lambda *_a, **_kw: SimpleNamespace(
                observation=make_obs(),
                HasField=lambda f: f in ('available_cash', 'frozen_cash'),
                available_cash='100000',
                frozen_cash='0',
            ),
            ListPositions=lambda *_a, **_kw: SimpleNamespace(
                info=SimpleNamespace(observation=make_obs(), next_page_token=b''),
                positions=held_positions,
            ),
            ListOrders=lambda *_a, **_kw: SimpleNamespace(
                info=SimpleNamespace(observation=make_obs(), next_page_token=b''),
                orders=working_orders,
            ),
            ListFills=lambda *_a, **_kw: SimpleNamespace(
                info=SimpleNamespace(observation=make_obs(), next_page_token=b''),
                fills=[],
            ),
        )
        orders = SimpleNamespace()

    class FakeEngine:
        def __init__(self):
            self.adapters = []

        def init(self, *_a):
            pass

        def add_cta_strategy(self, adapter):
            self.adapters.append(adapter)

        def commitConfig(self):
            pass

        def run(self, _flag):
            pass

    driver = QmtProxyDriver(ROOT, check_native_fn=lambda *_a: None, client_factory=lambda _cfg: FakeClient())
    runner = OnlineRunner(
        ROOT,
        strategy_root=strat_root,
        driver=driver,
        engine_factory=lambda *_a: FakeEngine(),
        trader_channel_factory=lambda *_a: SimpleNamespace(state=lambda: 20261218, drain=lambda: True),
        exit_process=False,
    )

    # 使用真实部署探测和宿主，只有 QMT 回应、WT 引擎为测试替身。
    from fastapi import HTTPException
    from guanheng_app.strategy_control import StrategyControl

    ctl = StrategyControl(SimpleNamespace(strategy_root=strat_root), None, None, runs_root=state_root / 'runs')
    ctl._driver = driver
    manifest = StrategyManifest(strat_root / 'pure_v2_cta', 'pure_v2_cta', 'online')
    target = ctl.probe_deployment_target(manifest, manifest.resolve_settings({}), None, strict=True)
    assert target['automation_pin'] and target['execution_mode'] == 'qmt_counter'
    deployment = strat_root / 'online.local.json'
    original = deployment.read_bytes()
    deployment.write_text(json.dumps(dict(json.loads(original), trade_route='local_paper')))
    with pytest.raises(HTTPException) as mismatch:
        ctl.probe_deployment_target(manifest, manifest.resolve_settings({}), None, strict=True)
    assert mismatch.value.detail['code'] == 'execution_target_changed'
    deployment.write_bytes(original)
    resume = dict(deployment_digest=target['deployment_digest'], execution_mode='qmt_counter',
                  automation_only=True, recovery_id=target['recovery_id'], expected=target['expected_identity'])

    def auto_run(**kwargs):
        return runner.run(strategy_id='pure_v2_cta', launch_source='scheduler', launch_target=resume,
                          max_run_seconds=2, **kwargs)

    with pytest.raises(ValueError, match='账户或路由代次'):
        runner.run(strategy_id='pure_v2_cta', launch_source='scheduler', max_run_seconds=1,
                   launch_target=dict(resume, expected=dict(resume['expected'], route_epoch=2)))
    with pytest.raises(ValueError, match='恢复目录身份'):
        runner.run(strategy_id='pure_v2_cta', launch_source='scheduler', max_run_seconds=1,
                   launch_target=dict(resume, recovery_id='0' * 64))
    held_positions.append(SimpleNamespace(instrument=SimpleNamespace(stock_code='510300.SH'),
                         quantity=100, sellable_quantity=100, frozen_quantity=0, HasField=lambda _: True))
    with pytest.raises(ValueError, match='账户实际持仓'):
        auto_run()
    held_positions.clear()

    # 1) 账户存在未结在挂委托时阻断启动并回显结构化错误到 status.json
    working_orders.append(
        SimpleNamespace(
            instrument=SimpleNamespace(stock_code='510300.SH'),
            broker_order_id='ORD-99',
            side=1,
            quantity=100,
            filled_quantity=0,
            status=2,
        )
    )
    bad_run = uuid4().hex
    with pytest.raises(ValueError, match='零未结在挂委托'):
        runner.run(strategy_id='pure_v2_cta', run_id=bad_run)
    with pytest.raises(ValueError, match='零未结在挂委托'):
        auto_run()
    bad_status = read_json(state_root / 'runs' / bad_run / 'status.json')
    assert bad_status['runtime_state'] == 'failed'
    assert 'ORD-99' in bad_status['message']

    # 2) 清空挂单后正常启动，发送 stop-request.json 验证两阶段排空写出 stop_ready，并验证 run.json 成交归属发布
    working_orders.clear()
    good_run = uuid4().hex
    op_id = uuid4().hex

    def trigger_stop():
        status_file = state_root / 'runs' / good_run / 'status.json'
        deadline = time() + 5.0
        while time() < deadline:
            st = read_json(status_file)
            if st and st.get('runtime_state') == 'running':
                atomic_write_json(
                    state_root / 'runs' / good_run / 'stop-request.json',
                    {'run_id': good_run, 'operation_id': op_id},
                )
                return
            sleep(0.05)

    stopper = Thread(target=trigger_stop, daemon=True)
    stopper.start()
    result = auto_run(params={'days': 6}, run_id=good_run)
    stopper.join(timeout=2.0)

    final_status = read_json(state_root / 'runs' / good_run / 'status.json')
    assert final_status['stop_ready'] is True
    assert final_status['stop_operation_id'] == op_id
    assert result['run_descriptor']['settings']['parameters']['days'] == 6

    # 验证 attribution.publish 可直接读取宿主生成的 run.json（无需 expected.json）
    cmd_db = Path(result['runtime_dir']) / 'commands.sqlite'
    with sqlite3.connect(cmd_db, isolation_level=None) as db:
        db.execute('CREATE TABLE IF NOT EXISTS command_runs (command BLOB PRIMARY KEY, run BLOB NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS broker_links (day BLOB, symbol BLOB, broker BLOB, command BLOB)')
        db.execute('INSERT INTO command_runs VALUES (?, ?)', (b'cmd-1', good_run.encode()))
        db.execute('INSERT INTO broker_links VALUES (?, ?, ?, ?)', (b'20261218', b'510300.SH', b'BRK-1', b'cmd-1'))
    count = publish_attribution(cmd_db, state_root / 'runs', result['run_descriptor']['identity_digest'], '20261218')
    assert count == 1
    attr_doc = read_json(state_root / 'runs' / good_run / 'attribution/20261218.json')
    assert attr_doc['run_id'] == good_run
    assert attr_doc['records'][0]['broker_order_id'] == 'BRK-1'


def test_hft_mailbox_handoff_no_concurrent_callback_or_dropped_events(monkeypatch):
    """复现并回归：旧回调释放 _in_turn 后，finally 绝不清理新回调持有的 _in_turn 与 _pending_events。"""
    from threading import Event

    _install_mock_wtpy(monkeypatch)
    entered_t2 = Event()
    release_t2 = Event()
    active_count = [0]
    max_concurrent = [0]
    seen = []

    class ProbeHft:
        def name(self):
            return 'handoff_hft'

        def on_tick(self, ctx, stdCode, newTick):
            active_count[0] += 1
            max_concurrent[0] = max(max_concurrent[0], active_count[0])
            tag = newTick['tag']
            seen.append(('enter', tag))
            if tag == 't2':
                entered_t2.set()
                release_t2.wait(timeout=3.0)
            seen.append(('exit', tag))
            active_count[0] -= 1

    adapter = build_managed_hft_adapter(ProbeHft(), mode='online', observe_only=True)
    raw_ctx = SimpleNamespace()

    # 正常完成 t1，确保 t2 接手后即使在并发压力下也不会与 t3 重叠或丢事件
    adapter.on_tick(raw_ctx, 'SSE.ETF.510300', {'tag': 't1'})

    t2 = Thread(target=adapter.on_tick, args=(raw_ctx, 'SSE.ETF.510300', {'tag': 't2'}))
    t2.start()
    assert entered_t2.wait(timeout=2.0)

    # t2 持有回合期间并发到达 t3：必须入队由 t2 串行排空，绝不并发进入策略
    t3 = Thread(target=adapter.on_tick, args=(raw_ctx, 'SSE.ETF.510300', {'tag': 't3'}))
    t3.start()
    t3.join(timeout=2.0)
    assert max_concurrent[0] == 1
    assert ('enter', 't3') not in seen

    release_t2.set()
    t2.join(timeout=2.0)
    assert max_concurrent[0] == 1
    assert seen == [('enter', 't1'), ('exit', 't1'), ('enter', 't2'), ('exit', 't2'), ('enter', 't3'), ('exit', 't3')]


def test_duplicate_run_id_failure_does_not_overwrite_owner_status(tmp_path):
    """复现并回归：重复使用已被其他进程占用的 run_id 失败时，不得覆写原运行 status.json 与 process.json。"""
    from strategies.host.runner import write_startup_failure_status

    run_id = uuid4().hex
    run_dir = tmp_path / 'runs' / run_id
    run_dir.mkdir(parents=True)
    owner_proc = {'run_id': run_id, 'pid': 999999, 'process_created': 'other-proc-001'}
    owner_status = dict(owner_proc, sequence=5, runtime_state='running', heartbeat_at='2026-12-19T00:00:00+00:00')
    atomic_write_json(run_dir / 'process.json', owner_proc)
    atomic_write_json(run_dir / 'status.json', owner_status)

    write_startup_failure_status(
        state_root=tmp_path,
        run_id=run_id,
        launch_source='cli',
        error_code='startup_failed',
        message='duplicate collision',
    )

    assert read_json(run_dir / 'process.json') == owner_proc
    assert read_json(run_dir / 'status.json') == owner_status


def test_two_file_v2_strategy_web_backtest_and_watchdog_commands(tmp_path):
    """复现并回归：仅含 strategy.json + strategy.py（无 run.py / runBT.py）的 V2 策略可从 Web 回测与 WatchDog 调用公共宿主。"""
    from guanheng_app.backtest_jobs import BacktestJobs, BacktestRequest
    from guanheng_app.settings import ConsoleSettings
    from guanheng_app.native_wt_monitor import NativeWtMonitor, registration_snapshot
    from guanheng_app.run_admission import Admission
    from strategies.host.manifest import StrategyManifest

    strat_dir = tmp_path / 'strategies' / 'two_file_demo'
    strat_dir.mkdir(parents=True)
    (strat_dir / 'strategy.py').write_text('class S:\n pass\n', encoding='utf-8')
    (strat_dir / 'strategy.json').write_text(
        json.dumps({
            'schema_version': 2,
            'id': 'two_file_demo',
            'name': '两文件 V2 策略',
            'version': 'v1',
            'engine': 'cta',
            'entrypoint': 'strategy:S',
            'instruments': ['SSE.ETF.510300'],
            'parameters': {'days': {'type': 'integer', 'label': '天数', 'default': 5, 'min': 1, 'max': 30}},
            'market_data': {
                'online': {'mode': 'wt_local', 'adjustment': 'none', 'allow_sample_data': False, 'require_complete': True},
                'backtest': {'mode': 'sample_csv', 'allow_sample_data': True, 'start': '2019-01-02', 'end': '2019-01-08'},
            },
        }),
        encoding='utf-8',
    )

    bt_manifest = StrategyManifest(strat_dir, 'two_file_demo', 'backtest')
    assert bt_manifest.uses_host_module is True
    settings = ConsoleSettings(
        strategy_root=str(tmp_path / 'strategies'),
        backtest_archive_root=str(tmp_path / 'archive'),
        backtest_python=sys.executable,
    )
    jobs = BacktestJobs(settings, Admission(tmp_path / 'ctrl'))
    req = BacktestRequest(strategy='two_file_demo', start='2019-01-02', end='2019-01-08')
    cmd = jobs._command(tmp_path / 'job1', bt_manifest, req)
    host_script = (ROOT / 'strategies/host/launch.py').resolve()
    assert str(host_script) in cmd and 'backtest' in cmd and 'two_file_demo' in cmd
    assert not any(str(arg).endswith('runBT.py') for arg in cmd)

    # 在干净环境（空 PYTHONPATH + cwd 位于独立策略目录）下真实执行 launch.py 子进程，确认不会报 No module named 'strategies'
    import subprocess as _sp

    clean_env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
    proc = _sp.run([sys.executable, '-B', str(host_script), '--help'], cwd=strat_dir, env=clean_env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert 'strategies.host' in proc.stdout

    # WatchDog _registered_snapshot 也识别 `<repo>/strategies/host/launch.py run <strategy_id>`
    online_manifest = StrategyManifest(strat_dir, 'two_file_demo', 'online')
    assert online_manifest.uses_host_module is True
    vals = dict(
        online_manifest.resolve_settings(None),
        run_id=uuid4().hex,
        runtime_dir=str(tmp_path / 'rt'),
        strategy_root=str(tmp_path / 'strategies'),
    )
    payload, digest_hex = registration_snapshot('g1', vals)
    rel = f'.guanheng-runs/{digest_hex}.json'
    (strat_dir / '.guanheng-runs').mkdir()
    (strat_dir / rel).write_bytes(payload)
    snap = NativeWtMonitor._registered_snapshot(
        {'id': 'g1', 'path': str(tmp_path / 'rt')},
        {'folder': str(strat_dir), 'param': f'{host_script.as_posix()} run two_file_demo --settings {rel}'},
    )
    assert snap is not None and snap['run_id'] == vals['run_id']


@pytest.mark.parametrize('overrides', [True, False])
def test_generic_v2_cta_custom_parameters_wt_local_backtest(tmp_path, monkeypatch, overrides):
    """复现并回归：仅声明自定义参数（如 window，无 period/barCnt/days）的 V2 CTA 策略在 wt_local 回测装配下不报 KeyError。"""
    from datetime import date
    from strategies import market_data as md

    storage = tmp_path / 'market-data'
    (storage / 'history/his').mkdir(parents=True)
    cal = storage / 'calendar.json'
    cal.write_text(
        json.dumps({
            'version': '2026-test',
            'calendar_coverage': {'SH': [20240101, 20241231], 'SZ': [20240101, 20241231]},
            'calendar_weekday_closures': {'SH': [], 'SZ': []},
        }),
        encoding='utf-8',
    )
    md_cfg = tmp_path / 'market_data.json'
    md_cfg.write_text(json.dumps({'storage_root': str(storage), 'calendar_file': str(cal)}), encoding='utf-8')

    # 旧部署遗留环境变量不应再让回测尝试注册外部 Loader 或连接业务 Proxy。
    monkeypatch.setenv('GUANHENG_BACKTEST_QMT_CONFIG', str(tmp_path/'absent-config.json'))
    monkeypatch.setenv('GUANHENG_BACKTEST_QMT_STUBS', str(tmp_path/'absent-stubs'))

    class FakeBtEngine:
        def __init__(self):
            self.inited = None

        def init_with_config(self, common, data):
            self.inited = (common, data)

        def configBacktest(self, *_a):
            pass

    manifest = {
        'schema_version': 2,
        'id': 'custom_window_cta',
        'engine': 'cta',
        'parameters': {'window': {'type': 'integer', 'default': 20}},
        'backtest': {
            'instruments': ['SSE.ETF.510300'],
            'start': '2024-09-02',
            'end': '2024-09-06',
            'market_data': {'mode': 'wt_local', 'adjustment': 'none', 'allow_sample_data': False, 'require_complete': True},
        },
    }
    engine = FakeBtEngine()
    out_dir = tmp_path / 'out'
    out_dir.mkdir()
    md.configure_backtest(
        engine,
        manifest,
        {'instruments': ['SSE.ETF.510300'], 'parameters': {'window': 15}} if overrides else None,
        SimpleNamespace(start=date(2024, 9, 2), end=date(2024, 9, 6), market_data_config=md_cfg),
        out_dir,
        assets=ROOT / 'strategies/wtpy_demos/cta',
    )
    assert engine.inited[1]['replayer']['store']['path'] == str(storage/'history')


def test_launch_target_blocks_deployment_tampering_and_unpinned_live(tmp_path, monkeypatch):
    """复现并回归：快照固化 launch_target 后，online.local.json 篡改或未核验身份的自动任务切入 qmt_counter 均被宿主阻断。"""
    monkeypatch.setenv('GUANHENG_ACCOUNT_LOCK_ROOT', str(tmp_path / 'locks'))
    strat_root = tmp_path / 'strategies'
    strat_dir = strat_root / 'pinned_cta'
    strat_dir.mkdir(parents=True)
    (strat_dir / 'strategy.py').write_text('class S:\n def __init__(self, n):\n  self._n=n\n def name(self):\n  return self._n\n', encoding='utf-8')
    (strat_dir / 'strategy.json').write_text(
        json.dumps({
            'schema_version': 2,
            'id': 'pinned_cta',
            'name': '目标绑定校验策略',
            'version': 'v1',
            'engine': 'cta',
            'entrypoint': 'strategy:S',
            'instruments': ['SSE.ETF.510300'],
            'parameters': {},
            'market_data': {
                'online': {'mode': 'wt_local', 'adjustment': 'none', 'allow_sample_data': False, 'require_complete': True},
            },
        }),
        encoding='utf-8',
    )
    dep = strat_dir / 'online.local.json'
    dep.write_text(json.dumps({
        'driver': 'qmt_proxy',
        'enable_execution': True,
        'trade_route': 'qmt_counter',
        'source_id': 'gjzq',
        'binding_id': 'live',
        'state_root': str(tmp_path / 'state'),
    }), encoding='utf-8')

    runner = OnlineRunner(ROOT, strategy_root=strat_root, exit_process=False)

    # 1) 部署文件摘要不匹配 -> 直接阻断
    with pytest.raises(ValueError, match='online.local.json 已在启动确认后发生变化'):
        runner.run(
            strategy_id='pinned_cta',
            params={'launch_target': {'deployment_digest': '0' * 64, 'execution_mode': 'local_paper', 'automation_only': False}},
            run_id=uuid4().hex,
        )

    # 2) 自动恢复只有配置摘要，未绑定账户或恢复目录时仍须拒绝
    from hashlib import sha256 as _sha256

    real_digest = _sha256(dep.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match='实盘自动恢复缺少完整'):
        runner.run(
            strategy_id='pinned_cta',
            params={'launch_target': {'deployment_digest': real_digest, 'execution_mode': 'qmt_counter', 'automation_only': True}},
            run_id=uuid4().hex,
        )


def test_guarded_cta_aliases_and_hft_odd_lot_sell_rules(monkeypatch):
    """回归 P0 短名别名拦截、上游关键字参数对齐及 P1-5 HFT 买入整手 / 卖出零股规则。"""
    _install_mock_wtpy(monkeypatch)

    raw_calls = []

    class FakeRawCta:
        def stra_set_position(self, stdCode, qty, usertag='', limitprice=0.0, stopprice=0.0):
            raw_calls.append(('set_position', stdCode, qty, usertag))

        def stra_enter_long(self, stdCode, qty, usertag='', limitprice=0.0, stopprice=0.0):
            raw_calls.append(('enter_long', stdCode, qty, usertag))

        def stra_sub_ticks(self, stdCode):
            raw_calls.append(('sub_ticks', stdCode))

        def stra_get_position(self, stdCode='', bonlyvalid=False, usertag=''):
            return 0.0

        def stra_get_bars(self, stdCode, period, count, isMain=False):
            raw_calls.append(('get_bars', stdCode, period, count, isMain))
            return SimpleNamespace(closes=[1.0], opens=[1.0], highs=[1.0], lows=[1.0], bartimes=[202409021000])

        def stra_log_text(self, msg):
            pass

    class ShortAliasStrategy:
        def name(self):
            return 'short_alias'

        def on_init(self, ctx):
            ctx.sub_ticks('SSE.ETF.510300')
            ctx.get_bars('SSE.ETF.510300', 'm5', count=10, isMain=True)

        def on_calculate(self, ctx):
            ctx.set_position('SSE.ETF.510300', 100, usertag='t1')
            ctx.enter_long('SSE.ETF.510300', 100, usertag='t2')

    adapter = build_managed_cta_adapter(
        ShortAliasStrategy(),
        mode='online',
        observe_only=True,
        commodity_rules={'SSE.ETF': {'long_only': True, 'minlots': 100}},
    )
    raw = FakeRawCta()
    adapter.on_init(raw)
    assert adapter.main_bars_ready is True
    assert adapter._is_user_tick_subscribed('SSE.ETF.510300') is True
    adapter.on_calculate(raw)
    # observe_only 下通过短名 set_position / enter_long 均被拦截，绝不透传到 raw
    assert [c[0] for c in raw_calls] == ['sub_ticks', 'get_bars']

    # HFT 规则：买入严卡 minlots 整手、NaN 拦截、trademode=9 拦截、卖出允许 A 股零股清仓（有限正整数）
    hft_calls = []

    class FakeRawHft:
        def stra_buy(self, code, px, qty, tag='', flag=0):
            hft_calls.append(('buy', code, qty))
            return [1]

        def stra_sell(self, code, px, qty, tag='', flag=0):
            hft_calls.append(('sell', code, qty))
            return [2]

    class DummyHft:
        def name(self):
            return 'hft_rules'

    hft_adapter = build_managed_hft_adapter(
        DummyHft(),
        mode='backtest',
        comm_rules={
            'SSE.ETF': {'long_only': True, 'minlots': 100, 'trade_disabled': False},
            'SSE.DIS': {'long_only': True, 'minlots': 100, 'trade_disabled': True},
            'CFFEX.IF': {'long_only': False, 'minlots': 1, 'trade_disabled': False},
        },
    )
    hctx = hft_adapter._wrap_ctx(FakeRawHft())
    with pytest.raises(ValueError, match='有限正数'):
        hctx.stra_buy('SSE.ETF.510300', 4.0, float('nan'))
    with pytest.raises(ValueError, match='最小交易单位'):
        hctx.stra_buy('SSE.ETF.510300', 4.0, 50)
    with pytest.raises(ValueError, match='禁止交易'):
        hctx.stra_buy('SSE.DIS.510300', 4.0, 100)
    with pytest.raises(ValueError, match='须为整数'):
        hctx.stra_buy('CFFEX.IF.HOT', 3500.0, 0.5)
    assert hctx.stra_buy('CFFEX.IF.HOT', 3500.0, 1) == [1]
    assert hctx.stra_buy('SSE.ETF.510300', 4.0, 100) == [1]
    # A 股零股清仓卖出允许非 100 整数倍的有限正整数
    assert hctx.stra_sell('SSE.ETF.510300', 4.0, 50) == [2]
    with pytest.raises(ValueError, match='须为整数'):
        hctx.stra_sell('SSE.ETF.510300', 4.0, 50.5)


def test_strict_baseline_hft_overnight_and_empty_stradata(tmp_path):
    """回归 P1-10：HFT 空仓过夜专属提示、portfolio signals 拦截与空 stradata 拦截。"""
    from strategies.host.drivers import AccountBaseline

    gen = tmp_path / 'generated'
    (gen / 'portfolio').mkdir(parents=True)
    baseline_with_pos = AccountBaseline(
        trading_day=20250102,
        available_cash_mills=100_000_000,
        frozen_cash_mills=0,
        positions={'510300.SH': 200},
        sellable={'510300.SH': 200},
        working_orders=[],
        frozen_positions={},
    )
    with pytest.raises(ValueError, match='首版可写 HFT 策略须日内平仓、空仓过夜'):
        QmtProxyDriver.verify_strict_baseline(
            baseline=baseline_with_pos, generated_dir=gen, member_names=['hft_demo'], engine='hft'
        )

    # portfolio/datas.json 有持仓但 stradata/ 为空时必须阻断
    (gen / 'portfolio/datas.json').write_text(
        json.dumps({'positions': [{'code': 'SSE.ETF.510300', 'volume': 200}]}), encoding='utf-8'
    )
    with pytest.raises(ValueError, match='组合恢复文件持仓.*成员恢复文件汇总.*不一致'):
        QmtProxyDriver.verify_strict_baseline(
            baseline=baseline_with_pos, generated_dir=gen, member_names=['m1'], engine='cta'
        )

    # portfolio/datas.json 含未执行 signals 必须阻断
    (gen / 'portfolio/datas.json').write_text(
        json.dumps({'positions': [], 'signals': {'SSE.ETF.510300': {'volume': 100}}}), encoding='utf-8'
    )
    empty_baseline = AccountBaseline(
        trading_day=20250102,
        available_cash_mills=100_000_000,
        frozen_cash_mills=0,
        positions={},
        sellable={},
        working_orders=[],
        frozen_positions={},
    )
    with pytest.raises(ValueError, match='尚未执行的待触发信号'):
        QmtProxyDriver.verify_strict_baseline(
            baseline=empty_baseline, generated_dir=gen, member_names=['m1'], engine='cta'
        )


def test_truncated_allocation_ledger_rejected(tmp_path, monkeypatch):
    """回归 P1-11：已绑定分账库被截断为空文件时禁止静默重新建账。"""
    monkeypatch.setenv('GUANHENG_ACCOUNT_LOCK_ROOT', str(tmp_path / 'locks'))
    expected = {
        'source_id': 'gjzq',
        'binding_id': 'paper',
        'active_trade_route': 'local_paper',
        'route_epoch': 1,
        'paper_ledger_generation': 'gen-trunc',
    }
    state_root = tmp_path / 'state'
    from runtime_paths import allocation_file

    ledger_path = allocation_file(state_root, expected)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_bytes(b'')  # 0 字节损坏空库
    with AccountWriteLock(expected, run_id='a' * 32, strategy_id='dual_thrust_etf') as lock:
        lock.bind_allocation_ledger(ledger_path)
        with pytest.raises(ValueError, match='账本已损坏|禁止在空目录重新建账'):
            lock.verify_allocation_mode(allocation_enabled=True, state_root=state_root)


def test_control_probe_fail_closed_and_wtmonsvr_outage_unknown(tmp_path):
    """回归 P1-12：启动探测失败 fail-closed；WtMonSvr 失联不被已退出的旧 CLI stopped 记录伪装。"""
    from guanheng_app.run_admission import Admission
    from guanheng_app.strategy_control import StrategyControl

    strat_root = tmp_path / 'strategies'
    strat_dir = strat_root / 'demo_s'
    strat_dir.mkdir(parents=True)
    (strat_dir / 'strategy.py').write_text('class S:\n def __init__(self, n):\n  self._n=n\n def name(self):\n  return self._n\n', encoding='utf-8')
    (strat_dir / 'strategy.json').write_text(
        json.dumps({
            'schema_version': 2,
            'id': 'demo_s',
            'name': '探测失败测试',
            'version': 'v1',
            'engine': 'cta',
            'entrypoint': 'strategy:S',
            'instruments': ['SSE.ETF.510300'],
            'parameters': {},
            'market_data': {'online': {'mode': 'wt_local', 'adjustment': 'none'}},
        }),
        encoding='utf-8',
    )
    (strat_dir / 'online.local.json').write_text(
        json.dumps({
            'driver': 'qmt_proxy',
            'enable_execution': True,
            'trade_route': 'local_paper',
            'source_id': 'gjzq',
            'binding_id': 'paper',
        }),
        encoding='utf-8',
    )

    class BrokenMonitor:
        def bound_group(self):
            return 'demo_s'

        def registration(self, _deadline):
            raise OSError('WtMonSvr offline')

    runs_root = tmp_path / 'state/runs'
    runs_root.mkdir(parents=True)
    # 写入一个已退出（死 PID）的旧 CLI current-run.json
    ptr_dir = tmp_path / 'state/strategy-runtime/demo_s'
    ptr_dir.mkdir(parents=True)
    (ptr_dir / 'current-run.json').write_text(
        json.dumps({
            'run_id': 'f' * 32,
            'pid': 99999999,
            'process_created': '1999-01-01T00:00:00+00:00',
            'launch_source': 'cli',
            'strategy_id': 'demo_s',
            'strategy_version': 'v1',
            'execution_mode': 'read_only',
        }),
        encoding='utf-8',
    )
    from guanheng_app.settings import ConsoleSettings

    ctl = StrategyControl(
        ConsoleSettings(
            strategy_root=str(strat_root),
            runs_root=str(runs_root),
        ),
        BrokenMonitor(),
        Admission(tmp_path / 'gate.json'),
        runs_root=runs_root,
        config_version=lambda: 1,
    )
    # WtMonSvr 失联时绝不被旧 CLI stopped 记录伪装为 stopped
    from time import monotonic

    cur = ctl.current_run(monotonic() + 2, reconcile=False)
    assert cur['state'] == 'unknown'

    # 展示模式 strict=False 回退 unverified；启动提交 strict=True 严格 fail-closed 报 503
    manifest = StrategyManifest(strat_dir, 'demo_s', 'online')
    vals = manifest.resolve_settings({})
    display = ctl.probe_deployment_target(manifest, vals, None, strict=False)
    assert display['execution_mode'] == 'unverified'
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        ctl.probe_deployment_target(manifest, vals, None, strict=True)
    assert exc_info.value.status_code == 503
