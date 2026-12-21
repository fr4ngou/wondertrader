"""仅使用内存柜台、临时账本和合成回报。"""
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "strategies"), str(ROOT / "src/QmtAdapters")]
from host.manifest import StrategyManifest, instantiate_user_strategy
from host.runner import extract_allocation_seeds
from host.adapters import MemberOrderPort
from paper_allocation import PaperChannel, snapshot, live_fee_rules, preview
from runtime_paths import ledger_digest, allocation_file
from qmt.proxy.v1 import accounts_pb2 as acct, orders_pb2 as orders, reference_pb2 as ref

DAY = 20261218
NOW = int(datetime(2026, 12, 18, 10, tzinfo=timezone(timedelta(hours=8))).timestamp()*1000)
LIVE = dict(source_id="mock", binding_id="stock", active_trade_route="qmt_counter",
            route_epoch=1, paper_ledger_generation="")
RULES = dict(minimum_fee="5", commission_bps="3", sell_tax_bps="5", t0_etfs=[])
MEMBER = "manual/manual"


class Stream(list):
    def cancel(self):
        pass


class Counter:
    identity = "test"
    timeout = 2

    def __init__(self):
        self.reference = self.accounts = self.reports = self.market = self.orders = self
        self.sent = []
        self.events = []
        self.obs = dict(**LIVE, process_generation="one", account_environment="live",
                        trading_day=DAY, observed_at_ms=NOW)
        self.position_day = DAY

    def GetRuntimeInfo(self, req, **opts):
        fields = dict(LIVE)
        return ref.RuntimeInfo(source_id=fields.pop("source_id"), process_generation="one",
                               account=dict(**fields, account_environment="live", route_committed=True))

    def GetAccount(self, req, **opts):
        assert "metadata" not in opts
        return acct.AccountBalance(observation=self.obs, available_cash="10000", frozen_cash="0")

    def ListPositions(self, req, **opts):
        return acct.PositionPage(info=dict(observation=dict(self.obs, trading_day=self.position_day)),
                                 positions=[dict(instrument=dict(stock_code="510300.SH"), quantity=500,
                                                 sellable_quantity=500, yesterday_quantity=500, frozen_quantity=0)])

    def ListOrders(self, req, **opts):
        return acct.OrderPage(info=dict(observation=self.obs))

    def ListFills(self, req, **opts):
        return acct.FillPage(info=dict(observation=self.obs))

    def GetSnapshot(self, req, **opts):
        return NS(ticks=[NS(instrument=req.instruments[0], trading_day=DAY, time_ms=NOW, last=4)],
                  unavailable=[])

    def WatchTradeReports(self, req, **opts):
        return Stream(self.events + [NS(HasField=lambda field: field == "heartbeat", heartbeat=NS(proxy_time_ms=NOW))])

    def PlaceLimitOrder(self, req, **opts):
        self.sent.append(req)
        return NS(key=req.key, phase=orders.COMMAND_PHASE_SDK_RETURNED)


@pytest.fixture
def manual(tmp_path, monkeypatch):
    manifest = StrategyManifest(ROOT / "strategies/manual", "manual")
    parameters = dict(initial_cash=2000, signal_path=str(tmp_path/"in"), result_path=str(tmp_path/"out"))
    resolved = manifest.resolve_settings(dict(parameters=parameters))
    strategy = instantiate_user_strategy(manifest, resolved)
    monkeypatch.setitem(strategy.on_idle.__globals__, "time_ns", lambda: NOW*1000000)
    seeds = dict(extract_allocation_seeds(manifest, resolved, "manual"))
    launch = NS(root=tmp_path/"runs", expected=LIVE, generation="one", enabled=True,
                live_rules=RULES, check=lambda sdk: None, inventory=dict(
                    instruments=resolved["instruments"], quantities={MEMBER: {"510300.SH": 300}}))
    counter = Counter()
    channel = PaperChannel(launch, counter, seeds, clock=lambda: NOW/1000)
    try:
        strategy.bind_host(MemberOrderPort(channel, MEMBER, resolved["instruments"], 100, lambda: True, lambda: True))
        yield strategy, channel, counter
    finally:
        channel.close()


def send(manual, **changes):
    strategy, channel, _ = manual
    signal = dict(id=str(uuid4()), account=ledger_digest(LIVE), symbol="510300.SH", side="buy",
                  quantity=100, price="4.20", expires_ms=NOW+20000)
    if changes.get("side") == "cancel":
        signal = {k: signal[k] for k in ("account", "expires_ms")}
    signal.update(changes)
    strategy.signal.write_text(json.dumps(signal))
    strategy.on_idle()
    return json.loads(strategy.result.read_bytes())


def test_manual_reports(manual):
    strategy, channel, sdk = manual
    strategy.on_idle()
    assert not sdk.sent
    assert send(manual, side="sell", quantity=400)["state"] == "rejected"
    assert send(manual, side="sell", quantity=200)["state"] == "pending"
    req, = sdk.sent
    assert req.side == 2 and req.quantity == 200 and req.limit_price == "4.2"
    command = req.key.command_id
    channel.group.apply(command, DAY, "510300.SH", 2, execution="one", quantity=100, price=4200, actual_fee=1230)
    assert channel.group.books()[MEMBER].cash == 2418770
    strategy.on_idle()
    assert json.loads(strategy.result.read_bytes())["state"] == "partial"
    channel.group.apply(command, DAY, "510300.SH", 2, terminal=100)
    strategy.on_idle()
    assert json.loads(strategy.result.read_bytes())["state"] == "partial_closed"
    assert len(sdk.sent) == 1


@pytest.mark.parametrize("bad", [dict(quantity=0), dict(quantity=101), dict(quantity=10000),
                                 dict(expires_ms=NOW), dict(price="0"), dict(account="wrong"),
                                 dict(symbol="000001.SZ"), dict(side="other")])
def test_skip(manual, bad):
    assert send(manual, **bad)["state"] == "rejected"
    assert not manual[2].sent


def test_identity_and_rules(tmp_path):
    from account_allocation import mills

    assert mills(6.6370000000000005) == 6637
    assert mills("197996800.38000003") == 197996800380
    assert mills("77.21000000000001") == 77210
    assert mills("197996729.01000002") == 197996729010
    assert mills("197996730.92000002") == 197996730920
    assert mills("6.637001") == mills("6.636999") == 6637
    for invalid in ("6.63700101", "-0.0000001", "NaN", "Infinity"):
        with pytest.raises(ValueError):
            mills(invalid)
    with pytest.raises(ValueError):
        mills("6.6375")
    with pytest.raises(ValueError):
        mills("6.63701")
    with pytest.raises(ValueError):
        live_fee_rules({})
    paper = dict(LIVE, active_trade_route="local_paper", paper_ledger_generation="one")
    assert allocation_file(tmp_path, paper) != allocation_file(tmp_path, LIVE)
    assert ledger_digest(LIVE) == ledger_digest(dict(LIVE, route_epoch=2))
    counter = Counter()
    counter.position_day += 3
    with pytest.raises(ValueError, match="身份"):
        snapshot(counter, LIVE, "one", lambda: NOW/1000)



def test_submit_once_across_restart_and_timeout(manual, monkeypatch):
    strategy, channel, sdk = manual
    def lose_receipt(req, **opts):
        sdk.sent.append(req)
        raise TimeoutError()
    monkeypatch.setattr(sdk, "PlaceLimitOrder", lose_receipt)
    reply = send(manual)
    assert reply["state"] == "unknown"
    assert sdk.sent[0].quantity == 100 and sdk.sent[0].side == 1
    strategy.result.unlink()
    restarted = type(strategy)(strategy.name(), ["SSE.ETF.510300"], strategy.signal, strategy.result, 100)
    restarted.bind_host(strategy.host)
    restarted.on_idle()
    assert json.loads(strategy.result.read_bytes())["state"] == "unknown"
    assert len(sdk.sent) == 1


def test_adapter_stop_readonly_and_full_fill(manual, monkeypatch):
    from host.adapters import build_managed_cta_adapter
    from threading import Event
    strategy, channel, sdk = manual
    monkeypatch.setitem(sys.modules, "wtpy", NS(BaseCtaStrategy=type("Base", (), {
        "__init__": lambda self, name: None,
    })))
    heartbeat = NS(stop=Event(), enter_callback=lambda: True, leave_callback=lambda: None,
                   update=lambda **fields: None)
    adapter = build_managed_cta_adapter(strategy, mode="online", heartbeat=heartbeat,
                                        allow_write_fn=lambda: True, member_id=MEMBER, order_port=strategy.host)
    adapter.on_init(None)
    ctx = adapter._wrap_ctx(None)
    assert ctx.get_position("SSE.ETF.510300") == 300
    assert strategy.host.available_cash() == 2000000
    with pytest.raises(NotImplementedError):
        ctx.stra_get_fund_data()
    with pytest.raises(ValueError):
        strategy.host.position("600000.SH")
    signal = dict(id=str(uuid4()), account=ledger_digest(LIVE), symbol="510300.SH", side="buy",
                  quantity=100, price="4.20", expires_ms=NOW+20000)
    strategy.signal.write_text(json.dumps(signal))
    heartbeat.stop.set()
    adapter.on_idle()
    heartbeat.stop.clear()
    adapter.observe_only = True
    adapter.on_idle()
    assert not sdk.sent
    adapter.observe_only = False
    adapter.on_idle()
    req, = sdk.sent
    command = req.key.command_id
    channel.group.apply(command, DAY, "510300.SH", 1, execution="fill", quantity=100,
                        price=4150, executed_ms=NOW, actual_fee=0)
    assert channel.group.books()[MEMBER].cash == 1585000
    channel.group.apply(command, DAY, "510300.SH", 1, terminal=100)
    adapter.on_idle()
    assert json.loads(strategy.result.read_bytes())["state"] == "filled"
    assert channel.group.books()[MEMBER].position("510300.SH", DAY, False)["quantity"] == 400
    assert len(sdk.sent) == 1


def test_live_lock_survives_restart(manual, tmp_path):
    from host.account_locks import AccountWriteLock
    with AccountWriteLock(LIVE, run_id=str(uuid4()), strategy_id="manual", root=tmp_path / "locks") as lock:
        ledger = lock.verify_allocation_mode(allocation_enabled=True, state_root=tmp_path)
        lock.bind_allocation_ledger(ledger)
    with AccountWriteLock(dict(LIVE, route_epoch=2), run_id=str(uuid4()), strategy_id="manual", root=tmp_path / "locks") as lock:
        with pytest.raises(ValueError, match="原生"):
            lock.verify_allocation_mode(allocation_enabled=False, state_root=tmp_path)
        with pytest.raises(ValueError, match="换目录"):
            lock.verify_allocation_mode(allocation_enabled=True, state_root=tmp_path / "other")



def test_explicit_rejection_and_replay(manual):
    from qmt.proxy.v1 import reports_pb2 as reports
    strategy, channel, sdk = manual
    assert send(manual)["state"] == "pending"
    event = reports.TradeEvent(command_id=sdk.sent[0].key.command_id, trading_day=DAY, cursor=b"reject",
                               rejection=dict(operation=reports.Rejection.OPERATION_PLACE))
    sdk.events.append(NS(HasField=lambda name: False, event=event))
    channel.poll()
    strategy.on_idle()
    assert json.loads(strategy.result.read_bytes())["state"] == "unfilled"
    assert not channel.group.pending()
    assert channel.group.account()["cursor"] == b"reject"


def test_reopen_existing_live_book(manual, tmp_path):
    strategy, channel, sdk = manual
    launch = NS(root=tmp_path/"runs", expected=LIVE, generation="one", enabled=True,
                live_rules=RULES, check=lambda sdk: None)
    channel.close()
    reopened = PaperChannel(launch, sdk, {MEMBER: "2000"}, clock=lambda: NOW/1000)
    try:
        assert reopened.group.books()[MEMBER].position("510300.SH", DAY, False)["quantity"] == 300
        assert not sdk.sent
    finally:
        reopened.close()


def report(sdk, execution, **fields):
    from qmt.proxy.v1 import reports_pb2 as reports
    event = reports.TradeEvent(command_id=sdk.sent[0].key.command_id, trading_day=DAY,
                               cursor=execution.encode(), source_time_ms=NOW,
                               fill=dict(execution_id=execution, broker_order_id="broker",
                                         instrument=dict(stock_code="510300.SH"), side=1,
                                         quantity=100, price="4.15", **fields))
    sdk.events[:] = [NS(HasField=lambda name: False, event=event)]
    return event.fill


def test_live_fee_partial_duplicate_and_conflict(manual):
    _, channel, sdk = manual
    assert send(manual, quantity=200)["state"] == "pending"
    report(sdk, "first", actual_fee="1.235")
    channel.replay()
    channel.replay()
    assert channel.group.books()[MEMBER].cash == 1583765
    report(sdk, "first", actual_fee="1.24")
    with pytest.raises(ValueError, match="成交编号冲突"):
        channel.replay()
    report(sdk, "second", actual_fee="0.12350000000000001")
    channel.replay()
    assert channel.group.books()[MEMBER].cash == 1168641


def test_missing_fee_waits_and_recovers_only_same_fill(manual):
    strategy, channel, sdk = manual
    assert send(manual)["state"] == "pending"
    cursor = channel.group.account()["cursor"]
    fill = report(sdk, "delayed")
    with pytest.raises(ValueError, match="费用"):
        channel.poll()
    strategy.on_idle()
    assert json.loads(strategy.result.read_bytes())["state"] == "fee_pending"
    assert channel.group.account()["cursor"] == cursor
    assert channel.group.books()[MEMBER].cash == 2000000
    page = acct.FillPage(info=dict(observation=sdk.obs), fills=[fill])
    sdk.ListFills = lambda *args, **kwargs: page
    row = page.fills[0]
    row.actual_fee = "0.87"
    row.broker_order_id = "other"
    with pytest.raises(ValueError, match="不符"):
        channel.replay()
    row.broker_order_id = fill.broker_order_id
    channel.replay()
    assert channel.group.account()["cursor"] == b"delayed"
    assert channel.group.books()[MEMBER].cash == 1584130
    assert len(sdk.sent) == 1


def test_merged_live_fill_only_splits_actual_charge(tmp_path):
    from contextlib import closing
    from account_allocation import Allocation

    def observe():
        return dict(identity=LIVE, day=DAY, available=10000000, frozen=0,
                    positions={}, sellable={}, working=False)

    with closing(Allocation(tmp_path / "merged", LIVE, lambda *_: 5000)) as group:
        group.start({"A": "4000", "B": "5000"}, observe)
        order = group.prepare("intent", "510300.SH", DAY, 10000, {"A": 100, "B": 200}, observe)
        args = (order["command_id"], DAY, "510300.SH", 1)
        fill = dict(execution="trade", executed_ms=NOW, quantity=300, price=10000)
        with pytest.raises(ValueError):
            group.apply(*args, **fill)
        group.apply(*args, **fill, actual_fee=1000)
        books = group.books()
        assert books["A"].cash == 2999667
        assert books["B"].cash == 2999333


def test_bad_receipt_after_dispatch_is_not_a_local_rejection(manual):
    strategy, channel, sdk = manual

    def wrong_receipt(request, **opts):
        sdk.sent.append(request)
        return NS(key=None)

    sdk.PlaceLimitOrder = wrong_receipt
    assert send(manual)["state"] == "unknown"
    strategy.on_idle()
    assert json.loads(strategy.result.read_bytes())["state"] == "unknown"
    assert len(sdk.sent) == 1 and channel.group.pending()


def test_truncated_receipt_with_matching_digest_does_not_crash_or_submit(manual):
    from hashlib import sha256

    strategy, channel, sdk = manual
    signal = dict(id=str(uuid4()), account=ledger_digest(LIVE), symbol="510300.SH", side="buy",
                  quantity=100, price="4.20", expires_ms=NOW+20000)
    raw = json.dumps(signal).encode()
    strategy.signal.write_bytes(raw)
    damaged = json.dumps(dict(id=signal["id"], digest=sha256(raw).hexdigest())).encode()
    strategy.result.write_bytes(damaged)
    strategy.on_idle()
    assert strategy.result.read_bytes() == damaged
    assert not sdk.sent
    strategy.result.unlink()
    strategy.on_idle()
    assert len(sdk.sent) == 1

def test_partial_file_and_broken_receipt_do_not_dispatch(manual):
    strategy, _, sdk = manual
    strategy.result.write_text('{"digest":"old"}')
    strategy.signal.write_text('{"id":')
    strategy.on_idle()
    assert json.loads(strategy.result.read_bytes()) == {"digest": "old"}
    strategy.result.write_text("{")
    strategy.signal.write_text(json.dumps(dict(id=str(uuid4()), account=ledger_digest(LIVE),
        symbol="510300.SH", side="buy", quantity=100, price="4.20", expires_ms=NOW+20000)))
    strategy.on_idle()
    assert not sdk.sent
    strategy.result.unlink()
    strategy.on_idle()
    assert len(sdk.sent) == 1


def test_before_prepare_retry_and_normalized_signal(manual, monkeypatch):
    strategy, channel, sdk = manual
    original = sdk.GetAccount
    monkeypatch.setattr(strategy.host, "_allow_write", lambda: channel.state() > 0)
    monkeypatch.setattr(sdk, "GetAccount", lambda *a, **kw: (_ for _ in ()).throw(TimeoutError()))
    key = str(uuid4())
    result = send(manual, id=key.upper(), expires_ms=NOW+90000, note="review")
    assert result["state"] == "retrying" and result["id"] == key and not sdk.sent
    assert "TimeoutError" in result["reason"]
    strategy.on_idle()
    assert json.loads(strategy.result.read_bytes())["state"] == "retrying" and not sdk.sent
    monkeypatch.setattr(sdk, "GetAccount", original)
    channel.next_poll = 0
    strategy.on_idle()
    strategy.on_idle()
    assert len(sdk.sent) == 1


def test_unlinked_rejection_does_not_close_or_block_later_order(manual):
    from qmt.proxy.v1 import reports_pb2 as reports
    strategy, channel, sdk = manual
    key = send(manual)["id"]
    rejected = reports.TradeEvent(trading_day=DAY, cursor=b"notice",
        rejection=dict(operation=reports.Rejection.OPERATION_PLACE, reason_code="qmt_order_error"))
    sdk.events = [NS(HasField=lambda _: False, event=rejected)]
    channel.replay()
    assert channel.group.account()["cursor"] == b"notice"
    assert channel.group.pending() and strategy.host.status(key)["state"] == "unknown"
    rejected_order = reports.TradeEvent(command_id=sdk.sent[0].key.command_id,
        trading_day=DAY, cursor=b"terminal", order=dict(status=7, side=1,
        instrument=dict(stock_code="510300.SH"), filled_quantity=0))
    sdk.events = [NS(HasField=lambda _: False, event=rejected_order)]
    channel.replay()
    assert strategy.host.status(key)["state"] == "unfilled"


@pytest.mark.parametrize("waiting_fee", [False, True])
def test_cancel_once_only_after_acceptance(manual, waiting_fee):
    from qmt.proxy.v1 import reports_pb2 as reports
    strategy, channel, sdk = manual
    key = send(manual, quantity=200)["id"]
    command = sdk.sent[0].key.command_id
    channel.group.accepted(command, DAY, reports.OrderUpdate(broker_order_id="broker",
        instrument=dict(stock_code="510300.SH"), side=1, ordered_quantity=200, created_at_ms=NOW), b"order")
    if waiting_fee:
        report(sdk, "partial")
    calls = []
    def cancel(req, **opts):
        calls.append(req)
        return orders.CommandReceipt(key=req.key, phase=orders.COMMAND_PHASE_SDK_RETURNED, cancel_signal_sent=True)
    sdk.CancelOrder = cancel
    strategy.signal.write_text(json.dumps(dict(id=key, account=ledger_digest(LIVE),
        side="cancel", expires_ms=NOW+30000)))
    channel.ready = 0
    strategy.on_idle()
    strategy.on_idle()
    assert len(calls) == 1 and calls[0].original_command_id == command
    assert calls[0].broker_order_id == "broker"
    assert json.loads(strategy.result.read_bytes())["state"] == "cancel_pending"
    assert channel.group.pending()


def test_zero_fee_batch_query_once_no_balance_call(manual):
    _, channel, sdk = manual
    send(manual, quantity=200)
    a = report(sdk, "a", actual_fee="0")
    first = sdk.events[0]
    b = report(sdk, "b", actual_fee="0")
    sdk.events.insert(0, first)
    page = acct.FillPage(info=dict(observation=sdk.obs), fills=[a,b])
    calls = []
    sdk.GetAccount = lambda *a, **kw: pytest.fail("unexpected GetAccount")
    sdk.ListFills = lambda req, **kw: calls.append(req) or page
    with pytest.raises(ValueError, match="费用"):
        channel.replay()
    assert channel.group.books()[MEMBER].cash == 2000000
    page.fills[0].actual_fee = "0.1234"
    page.fills[1].actual_fee = "0.1245"
    channel.replay()
    assert len(calls) == 2
    assert channel.group.books()[MEMBER].cash == 1169752


def test_live_intraday_inventory_and_instrument_overrides(manual):
    _, channel, sdk = manual
    original = sdk.ListPositions
    page = original(None)
    page.positions[0].yesterday_quantity = 800
    page.positions[0].sellable_quantity = 300
    sdk.ListPositions = lambda *a, **kw: page
    obs = channel.observe()
    assert obs["yesterday"] == obs["sellable"] == {"510300.SH": 300}
    manifest = StrategyManifest(ROOT / "strategies/manual", "manual")
    catalogue = json.loads((ROOT / "strategies/wtpy_demos/common/qmt_contracts.json").read_bytes())
    for codes in [["SSE.ETF.510300"], manifest.instruments + ["SZSE.ETF.159915"]]:
        assert manifest.resolve_settings(dict(instruments=codes))["instruments"] == codes
        for code in codes:
            exchange, product, number = code.split(".")
            assert catalogue[exchange][number]["product"] == product


def test_unknown_frozen_cash_does_not_create_zero_balance(manual):
    _, channel, sdk = manual
    balance = sdk.GetAccount(None)
    balance.ClearField("frozen_cash")
    sdk.GetAccount = lambda *a, **kw: balance
    with pytest.raises(ValueError, match="冻结资金未知"):
        channel.observe()
    assert "initial_cash" not in live_fee_rules(RULES)
    assert not sdk.sent


def test_stop_during_reconciliation_backoff_rejects_signal(manual, monkeypatch):
    strategy, channel, sdk = manual
    monkeypatch.setattr(strategy.host, "_allow_write", lambda: False)
    monkeypatch.setattr(strategy.host, "_allow_cancel", lambda: False)
    channel._pause("reconciliation_failed")
    channel.retry_reason = "TimeoutError"
    assert send(manual)["state"] == "rejected"
    assert not sdk.sent


def test_permanent_account_failure_does_not_retry(manual, monkeypatch):
    strategy, channel, sdk = manual
    monkeypatch.setattr(strategy.host, "_allow_write", lambda: channel.state() > 0)
    balance = sdk.GetAccount(None)
    balance.ClearField("frozen_cash")
    sdk.GetAccount = lambda *a, **kw: balance
    channel.next_poll = 0
    result = send(manual)
    assert result["state"] == "rejected" and result["reason"]
    assert not sdk.sent


def test_signal_byte_limit_before_json_decode(manual):
    strategy, _, sdk = manual
    strategy.result.write_bytes(b'{"id":"old","state":"filled","digest":"old"}')
    before = strategy.result.read_bytes()
    raw = json.dumps(dict(id=str(uuid4()), account=ledger_digest(LIVE), symbol="510300.SH",
                          side="buy", quantity=100, price="4.20", expires_ms=NOW+30000)).encode()
    for size in (4097, 6000):
        strategy.signal.write_bytes(raw.ljust(size))
        strategy.on_idle()
        assert strategy.result.read_bytes() == before and not sdk.sent
    strategy.signal.write_bytes(raw.ljust(4096))
    strategy.on_idle()
    assert len(sdk.sent) == 1


@pytest.mark.parametrize("recovery", ["not_called", "not_found", "partial", "fee_pending"])
def test_live_cancel_lookup_and_republish_after_lost_receipt(manual, recovery):
    from qmt.proxy.v1 import reports_pb2 as reports
    strategy, channel, sdk = manual
    key = send(manual, quantity=200)["id"]
    command = sdk.sent[0].key.command_id
    channel.group.accepted(command, DAY, reports.OrderUpdate(broker_order_id="broker",
        instrument=dict(stock_code="510300.SH"), side=1, ordered_quantity=200, created_at_ms=NOW), b"order")
    calls = []

    def lost(req, **opts):
        calls.append(req)
        raise TimeoutError()

    if recovery == "partial":
        channel.group.apply(command, DAY, "510300.SH", 1, execution="first", quantity=100,
                            price=4150, executed_ms=NOW, actual_fee=1000)
        page = sdk.ListPositions(None)
        page.positions[0].quantity += 100
        sdk.ListPositions = lambda *a, **kw: page
    elif recovery == "fee_pending":
        report(sdk, "first")
    sdk.CancelOrder = lost
    cancel = dict(id=key, account=ledger_digest(LIVE), side="cancel", expires_ms=NOW+30000)
    strategy.signal.write_text(json.dumps(cancel))
    strategy.on_idle()
    assert json.loads(strategy.result.read_bytes())["state"] == "cancel_pending"
    assert len(calls) == 1
    def check(state):
        if recovery == "fee_pending":
            with pytest.raises(ValueError, match="费用"):
                channel.poll()
        else:
            channel.poll()
        strategy.on_idle()
        assert strategy.host.status(key)["state"] == state
        assert json.loads(strategy.result.read_bytes())["state"] == state
        assert len(calls) == 1

    for phase in (orders.COMMAND_PHASE_OUTCOME_UNKNOWN, orders.COMMAND_PHASE_SDK_RETURNED):
        sdk.GetCommand = lambda req, **opts: orders.CommandReceipt(key=req, phase=phase)
        check("cancel_pending")
    if recovery == "not_found":
        import grpc

        class Missing(grpc.RpcError):
            def code(self):
                return grpc.StatusCode.NOT_FOUND

        def not_found(req, **opts):
            assert req == calls[0].key
            raise Missing()

        sdk.GetCommand = not_found
        sdk.WatchTradeReports = lambda *a, **kw: Stream([
            NS(HasField=lambda name: name == "heartbeat", heartbeat=NS(proxy_time_ms=proxy_ms))])
        proxy_ms = calls[0].expires_at_ms + 1999
        check("cancel_pending")
        proxy_ms += 1
    else:
        sdk.GetCommand = lambda req, **opts: orders.CommandReceipt(key=req, phase=orders.COMMAND_PHASE_NOT_CALLED)
    check(recovery if recovery in ("partial", "fee_pending") else "pending")
    row = channel.group.db.execute("SELECT cancel_id,cancel_expires FROM dispatch").fetchone()
    assert tuple(row) == (None, None)
    # 回执丢失或重启时，信号槽中的旧撤单也不能自动重发。
    strategy.result.unlink()
    strategy.on_idle()
    assert len(calls) == 1
    strategy.signal.write_text(json.dumps(dict(cancel, expires_ms=NOW+40000)))
    strategy.on_idle()
    assert len(calls) == 2 and calls[0].key != calls[1].key


def working(sdk, index=0):
    from qmt.proxy.v1 import reports_pb2 as reports
    req = sdk.sent[index]
    return reports.OrderUpdate(broker_order_id=f"broker-{index}", instrument=req.instrument,
                               ordered_quantity=req.quantity, side=req.side, status=2, created_at_ms=NOW)


def project(sdk, rows, *, available="10000", frozen="0", quantity=500, sellable=500):
    sdk.ListOrders = lambda *a, **kw: acct.OrderPage(info=dict(observation=sdk.obs), orders=rows)
    sdk.GetAccount = lambda *a, **kw: acct.AccountBalance(observation=sdk.obs, available_cash=available,
                                                          frozen_cash=frozen)
    sdk.ListPositions = lambda *a, **kw: acct.PositionPage(info=dict(observation=sdk.obs), positions=[
        dict(instrument=dict(stock_code="510300.SH"), quantity=quantity, sellable_quantity=sellable,
             frozen_quantity=0, yesterday_quantity=500)])


def test_parallel_signals_cancel_first_and_check_member_coverage(manual):
    strategy, channel, sdk = manual
    first = send(manual, quantity=200)
    # 第一笔仅有 SDK 收据，第二笔仍应立即派发。
    second = send(manual, quantity=200)
    assert first["state"] == second["state"] == "pending" and first["id"] != second["id"]
    assert len(sdk.sent) == 2 and strategy.host.available_cash() == 310000
    assert send(manual, symbol="510500.SH")["state"] == "rejected"
    assert "opposite_pending_order" in send(manual, side="sell")["reason"]
    assert len(sdk.sent) == 2
    with pytest.raises(ValueError, match="成员资金不足"):
        channel.group.prepare("overbuy", "510500.SH", DAY, 4200, {MEMBER: 100}, channel.observe)
    rows = [working(sdk, i) for i in range(2)]
    for req, row in zip(sdk.sent, rows):
        channel.group.accepted(req.key.command_id, DAY, row, b"accepted")
    project(sdk, rows, available="8310.02", frozen="1689.98")
    assert channel.poll()["day"] == DAY
    calls = []
    def cancel(req, **opts):
        calls.append(req)
        return orders.CommandReceipt(key=req.key, phase=orders.COMMAND_PHASE_SDK_RETURNED, cancel_signal_sent=True)
    sdk.CancelOrder = cancel
    assert send(manual, id=first["id"], side="cancel", expires_ms=NOW+30000)["state"] == "cancel_pending"
    assert calls[0].original_command_id == sdk.sent[0].key.command_id
    channel.group.apply(sdk.sent[0].key.command_id, DAY, "510300.SH", 1, terminal=0)
    assert strategy.host.status(first["id"])["state"] == "unfilled"
    assert strategy.host.status(second["id"])["state"] == "pending"
    assert strategy.host.available_cash() == 1155000
    command = sdk.sent[1].key.command_id
    channel.group.apply(command, DAY, "510300.SH", 1, execution="trade", quantity=200,
                        price=4100, executed_ms=NOW, actual_fee=1234)
    channel.group.apply(command, DAY, "510300.SH", 1, terminal=200)
    project(sdk, [], available="9178.766", quantity=700)
    assert not channel.group.has_pending()
    channel.group.reconcile(channel.poll())
    assert channel.trade_status == ("ready", None)
    seeds = {MEMBER: "2000", "new": "1"}
    for amount, free in [("9178.767", 8000000), ("1179.765", 999), ("1178.766", 0)]:
        project(sdk, [], available=amount, quantity=700)
        obs = channel.poll()
        assert channel.trade_status == ("ready", None)
        assert channel.group.reconcile(obs) is None
        assert channel.group.preview(seeds, obs["available"])["available"] == free
        assert strategy.host.available_cash() == 1178766
    with pytest.raises(ValueError, match="可分配金额不足"):
        channel.group.start(seeds, channel.observe, route_epoch=1)
    assert channel.group.account()["unallocated"] == 8000000
    project(sdk, [], available="1178.765", quantity=700)
    channel.poll()
    assert channel.trade_status == ("reduce_only", "cash_mismatch")


def test_concurrent_sell_reserves_and_opposite_side(manual):
    strategy, channel, sdk = manual
    assert send(manual, side="sell", quantity=200)["state"] == "pending"
    assert send(manual, side="sell")["state"] == "pending"
    assert strategy.host.position("510300.SH")["sellable_quantity"] == 0
    assert send(manual, side="sell")["state"] == "rejected"
    assert "opposite_pending_order" in send(manual)["reason"]
    assert send(manual, symbol="510500.SH")["state"] == "pending"
    assert len(sdk.sent) == 3
    with pytest.raises(ValueError, match="可卖持仓不足"):
        channel.group.prepare("oversell", "510300.SH", DAY, 4200, {MEMBER: 200}, channel.observe)
    with pytest.raises(ValueError, match="反向"):
        channel.group.prepare("opposite", "510300.SH", DAY, 4200, {MEMBER: 400}, channel.observe)


def test_live_broker_freeze_above_reserve_allows_other_member(manual):
    _, channel, sdk = manual
    group = channel.group
    group.start({MEMBER: "2000", "auto": "8000"}, channel.observe, route_epoch=1)
    assert group.account()["unallocated"] == 0
    assert send(manual, symbol="159780.SZ", price="0.715")["state"] == "pending"
    row = working(sdk)
    group.accepted(sdk.sent[0].key.command_id, DAY, row, b"ack")
    # 挂单预留 76.50，柜台冻结 76.51。冻结额只证明资金在户，不增加购买力。
    project(sdk, [row], available="9923.49", frozen="76.51")
    obs = channel.poll()
    assert channel.trade_status == ("ready", None)
    assert group._resources(obs, False)[1] == 9923490
    assert group._resources(dict(obs, available=9923510, frozen=0), False)[1] == 9923500
    assert group.reconcile(dict(obs, available=9923489), allow_reduce_only=True) == "cash_mismatch"
    assert group.reconcile(dict(obs, available=None), allow_reduce_only=True) == "cash_unknown"
    assert channel.submit("other", "510500.SH", DAY, 4200, {"auto": 100})
    assert [req.instrument.stock_code for req in sdk.sent] == ["159780.SZ", "510500.SH"]
    # 第二笔只有 SDK 收据，尚未反映在柜台可用额里，仍需额外预留 425 元。
    assert group._resources(channel.poll(), False)[1] == 9498490


def test_unprojected_reserves_and_external_order_pause(manual):
    _, channel, sdk = manual
    send(manual)
    project(sdk, [], available="849.99")
    assert send(manual, symbol="510500.SH")["state"] == "rejected"
    row = working(sdk)
    project(sdk, [row], available="425", frozen="424.99")
    with pytest.raises(ValueError, match="未归属"):
        channel.poll()
    assert not channel.ready
    channel.group.accepted(sdk.sent[0].key.command_id, DAY, row, b"ack")
    channel.poll()
    assert channel.trade_status == ("reduce_only", "cash_mismatch")
    # 已知受管挂单只扣一次，当前余款须覆盖 2000 - 425 的成员净额。
    project(sdk, [row], available="1575", frozen="424.99")
    channel.poll()
    assert channel.trade_status == ("ready", None)
    assert send(manual, symbol="510500.SH")["state"] == "pending"
    assert len(sdk.sent) == 2


def test_partial_fill_between_replay_and_snapshot_uses_latest_position(manual):
    strategy, channel, sdk = manual
    key = send(manual, quantity=200)["id"]
    row = working(sdk)
    channel.group.accepted(sdk.sent[0].key.command_id, DAY, row, b"ack")
    row.filled_quantity, row.status = 100, 3
    project(sdk, [row], quantity=600, available="9159", frozen="425")
    before = sdk.ListOrders
    def race(*args, **kwargs):
        report(sdk, "partial", actual_fee="1")
        sdk.ListOrders = before
        return before(*args, **kwargs)
    sdk.ListOrders = race
    assert send(manual)["state"] == "pending"
    assert sdk.sent[1].quantity == 100
    assert strategy.host.status(key)["state"] == "partial"
    assert channel.ready == DAY


@pytest.mark.parametrize("problem", ["unknown", "fee_pending"])
def test_unresolved_dispatch_or_fee_blocks_other_instrument(manual, problem):
    _, channel, sdk = manual
    if problem == "unknown":
        sdk.PlaceLimitOrder = lambda req, **kw: (sdk.sent.append(req) or NS(key=req.key, phase=orders.COMMAND_PHASE_OUTCOME_UNKNOWN))
        sdk.GetCommand = lambda key, **kw: NS(key=key, phase=orders.COMMAND_PHASE_OUTCOME_UNKNOWN)
        assert send(manual)["state"] == "unknown"
        assert channel.poll() is None
    else:
        send(manual)
        report(sdk, "delayed")
        with pytest.raises(ValueError, match="费用"):
            channel.poll()
    assert not channel.ready
    assert send(manual, symbol="510500.SH")["state"] == "rejected"
    assert len(sdk.sent) == 1


def test_heterogeneous_group_settings_and_members(tmp_path):
    from host.manifest import resolve_saved_group
    root = ROOT / "strategies"
    main = StrategyManifest(root / "wtpy_demos/cta")
    item = dict(name="desk", strategy="manual", parameters=dict(initial_cash=1000))
    data = dict(parameters=dict(initial_cash=2000), members=[item], inventory_quantities={"dual_thrust_etf/desk": {}})
    settings = main.resolve_settings(data, strategy_root=root)
    assert len(settings["inventory"]["instruments"]) == 7
    assert main.resolve_settings(settings, strategy_root=root) == settings
    with pytest.raises(ValueError, match="多实例"):
        main.resolve_settings(dict(data, members=[item, dict(item, name="twice")]), strategy_root=root)
    with pytest.raises(ValueError, match="版本"):
        main.resolve_settings(dict(data, members=[dict(item, version="bad")]), strategy_root=root)
    with pytest.raises(ValueError, match="数量"):
        main.resolve_settings(dict(instruments=settings["inventory"]["instruments"]))
    with pytest.raises(ValueError, match="重复"):
        main.resolve_settings(dict(data, members=[dict(item, instruments=main.instruments*2)]), strategy_root=root)
    row = dict(uid=uuid4().hex, strategy_id="manual", strategy_version="v1", definition=dict(
        strategy="manual", members=[dict(name="auto", strategy="dual_thrust_etf", parameters=dict(period="m1"))]))
    (tmp_path/"groups.json").write_text(json.dumps(dict(dual=row)))
    _, spec, values = resolve_saved_group(tmp_path, root, "dual")
    assert [m["strategy"] for m in spec.members] == ["manual", "dual_thrust_etf"]
    assert values["members"][0]["parameters"]["period"] == "m1"


def test_online_runner_shared_channel_and_mixed_markets(tmp_path, monkeypatch):
    from unittest.mock import Mock
    import paper_allocation
    from host.runner import OnlineRunner, QmtProxyDriver
    from proxy.exchange_calendar import calendar_version
    from host.adapters import wt_code_to_qmt_symbol

    class Base:
        def __init__(self, name):
            self._name = name

        def name(self):
            return self._name

    monkeypatch.setitem(sys.modules, "wtpy", NS(BaseCtaStrategy=Base, CtaContext=object))
    root = ROOT / "strategies"
    codes = StrategyManifest(root / "manual").instruments
    catalogue = json.loads((root / "wtpy_demos/common/qmt_contracts.json").read_bytes())
    for code in StrategyManifest(root / "strategy_v1_wtpy").instruments:
        exchange, product, number = code.split(".")
        assert catalogue[exchange][number]["product"] == product
    symbols = {wt_code_to_qmt_symbol(code): 100 for code in codes}
    counter = Counter()
    positions = [dict(instrument=dict(stock_code=s), quantity=q, sellable_quantity=q,
                      frozen_quantity=0, yesterday_quantity=q) for s, q in symbols.items()]
    counter.ListPositions = lambda *a, **kw: acct.PositionPage(info=dict(observation=counter.obs), positions=positions)
    counter.GetSnapshot = lambda req, **kw: NS(ticks=[NS(instrument=i, trading_day=DAY, time_ms=NOW, last=4)
                                                       for i in req.instruments], unavailable=[])
    monkeypatch.setattr(paper_allocation, "PaperChannel", lambda *a: PaperChannel(*a, clock=lambda: NOW/1000))
    for sub in ("work/market", "history/his"):
        (tmp_path/sub).mkdir(parents=True)
    cal = dict(source="test", calendar_coverage={s: [20200101, 20301231] for s in ("SH", "SZ")},
               calendar_weekday_closures=dict(SH=[], SZ=[]))
    cal["version"] = calendar_version(cal)
    calendar = tmp_path/"calendar.json"
    calendar.write_text(json.dumps(cal))
    dep = tmp_path/"deployment.json"
    dep.write_text(json.dumps(dict(enable_execution=True, trade_route="qmt_counter", live_allocation_rules=RULES)))
    session = NS(runtime_dir=tmp_path/"runtime", recovery_id="mock", expected=LIVE, sdk=counter, changed=None,
                 process_generation="one", writable=True, identity_digest="test", account_lock=Mock(),
                 storage_root=tmp_path, calendar_file=calendar, session_file=tmp_path/"sessions.json",
                 proxy_config={}, client_id="test", paper_channel=None, trader_channel=None)
    driver = QmtProxyDriver(ROOT, check_native_fn=lambda *_: None)
    driver.verify_and_lock = Mock(return_value=session)
    driver.check_runtime_alive = Mock()
    engine = Mock()
    mounted, idle = [], []
    engine.add_cta_strategy.side_effect = mounted.append
    runner = OnlineRunner(ROOT, driver=driver, engine_factory=lambda *_: engine, exit_process=False)
    loader = NS(_gh_calendar=lambda *_: [], ensure_session=lambda *_: None)
    runner._build_resonance_live_loader = Mock(return_value=loader)
    desk = "dual_thrust_etf/desk"
    params = dict(parameters=dict(initial_cash=1500), inventory_quantities={desk: symbols}, members=[
        dict(strategy="manual", name="desk", parameters=dict(initial_cash=2000, signal_path=str(tmp_path/"in"),
                                                              result_path=str(tmp_path/"out"))),
        dict(strategy="resonance_v1", name="eight", parameters=dict(use_allocation=True, capital=2000)),
        dict(name="other", instruments=["SSE.ETF.510500"], parameters=dict(period="m1", initial_cash=1500)),
    ])
    def run(_):
        auto, signal, eight, other = mounted
        assert [a.user_strategy.name() for a in mounted] == ["dual_thrust_etf", "desk", "eight", "other"]
        channel = session.paper_channel
        assert signal._allocation is None and eight._allocation is None
        assert auto._allocation.channel is other._allocation.channel is channel
        assert auto._allocation.member_ids == [auto.member_id]
        assert other._allocation.member_ids == [other.member_id]
        assert set(channel.group.books()[desk].positions) == set(symbols)
        ctx = NS(stra_get_date=lambda: DAY, stra_get_time=lambda: 1000,
                 stra_get_bars=lambda *a, **kw: NS(bartimes=[DAY*10000+1000], closes=[4.2]))
        assert auto._online_bars_fn(ctx, "SSE.ETF.510300", "m5", 1).closes == [4.2]
        signal.on_init(None)
        monkeypatch.setitem(signal.user_strategy.on_idle.__globals__, "time_ns", lambda: NOW*1000000)
        manual = signal.user_strategy, channel, counter
        assert send(manual)["state"] == "pending"
        auto.main_bars_ready = True
        auto._allocation.report_turn(member_id=auto.member_id, trading_day=DAY, wt_time=1000,
                                     bar_label=DAY*10000+1000, price=4.2, target_shares=100)
        assert len(counter.sent) == 2
        group = channel.group
        command = counter.sent[1].key.command_id
        group.apply(command, DAY, "510300.SH", 1, execution="auto", quantity=100, price=4200,
                    executed_ms=NOW, actual_fee=1000)
        group.apply(command, DAY, "510300.SH", 1, terminal=100)
        next(p for p in positions if p["instrument"]["stock_code"] == "510300.SH")["quantity"] += 100
        counter.GetAccount = lambda *a, **kw: acct.AccountBalance(observation=counter.obs,
                                                                 available_cash="9579", frozen_cash="0")
        assert channel.poll()["day"] == DAY
        assert group.has_pending(members=[desk]) and not group.has_pending(members=[auto.member_id])
        assert group.books()[auto.member_id].cash == 1079000
        assert eight.user_strategy.allocation.view(DAY, {})["available"] == 2000000
        group.apply(counter.sent[0].key.command_id, DAY, "510300.SH", 1, terminal=0)
        channel.poll()
        auto.user_strategy.on_idle = lambda: idle.append(auto.heartbeat._in_flight)
    engine.run.side_effect = run
    invalid = dict(params, inventory_quantities={"dual_thrust_etf/dual_thrust_etf": {"588030.SH": 100}})
    with pytest.raises(ValueError, match="接管证券超出成员"):
        runner.run(strategy_id="dual_thrust_etf", params=invalid, deployment_path=dep, state_root=tmp_path/"state")
    driver.verify_and_lock.assert_not_called()
    result = runner.run(strategy_id="dual_thrust_etf", params=params, deployment_path=dep,
                        state_root=tmp_path/"state", max_run_seconds=0.05)
    assert idle and all(n > 0 for n in idle)
    driver.verify_and_lock.assert_called_once()
    session.account_lock.commit_last_writer.assert_called_once()
    assert runner._build_resonance_live_loader.call_args.args[-1].id == "resonance_v1"
    assert not result["wt_config"]["executers"]


def test_account_sellable_reserves_before_projection(manual):
    _, channel, sdk = manual
    assert send(manual, side="sell")["state"] == "pending"
    project(sdk, [], sellable=150)
    assert send(manual, side="sell")["state"] == "rejected"
    assert len(sdk.sent) == 1
    project(sdk, [], sellable=0)
    assert channel.group._resources(channel.poll(), False)[2] == {"510300.SH": 0}
    row = working(sdk)
    channel.group.accepted(sdk.sent[0].key.command_id, DAY, row, b"ack")
    # ListPositions 先返回尚未冻结的 500 份，ListOrders 随后已显示卖出 100 份。
    for observed, limit in [(500, 400), (100, 100)]:
        project(sdk, [row], sellable=observed)
        obs = channel.poll()
        assert channel.trade_status == ("ready", None)
        assert channel.group._resources(obs, False)[2] == {"510300.SH": limit}
    with pytest.raises(ValueError, match="可卖持仓不符"):
        channel.group.reconcile(dict(obs, sellable={"510300.SH": 100, "510500.SH": 1}))
    assert send(manual, side="sell", quantity=200)["state"] == "rejected"
    assert len(sdk.sent) == 1
    project(sdk, [row], sellable=400)
    channel.poll()
    assert send(manual, side="sell")["state"] == "pending"


def test_all_fills_before_terminal_do_not_freeze_other_symbols(manual):
    _, channel, sdk = manual
    send(manual)
    report(sdk, "complete", actual_fee="1")
    project(sdk, [], available="9584", quantity=600)
    assert send(manual, symbol="510500.SH")["state"] == "pending"
    assert len(sdk.sent) == 2


@pytest.mark.parametrize("amount,reason", [("1178.765", "cash_mismatch"), (None, "cash_unknown")])
def test_shortfall_preview_restart_and_reduce_only_sale(manual, tmp_path, amount, reason):
    from contextlib import closing
    _, channel, sdk = manual
    seeds = {MEMBER: "2000"}
    assert send(manual, quantity=200)["state"] == "pending"
    command = sdk.sent[0].key.command_id
    channel.group.apply(command, DAY, "510300.SH", 1, execution="trade", quantity=200,
                        price=4100, executed_ms=NOW, actual_fee=1234)
    channel.group.apply(command, DAY, "510300.SH", 1, terminal=200)
    project(sdk, [], available=amount, quantity=700)
    obs = channel.poll()
    assert channel.trade_status == ("reduce_only", reason)
    with pytest.raises(ValueError):
        channel.group.reconcile(obs)
    with pytest.raises(ValueError):
        channel.group.start(seeds, channel.observe, reset_cursor=True, route_epoch=2)
    assert channel.group.account()["route_epoch"] == 1
    channel.close()
    launch = NS(root=tmp_path/"runs", expected=LIVE, generation="one", enabled=True,
                live_rules=RULES, check=lambda sdk: None)
    clock = lambda: NOW/1000
    check = preview(tmp_path, sdk, LIVE, "one", seeds, clock, live_rules=RULES)
    assert check["restriction"] == reason and check["available"] == 0
    with pytest.raises(ValueError):
        preview(tmp_path, sdk, LIVE, "one", dict(seeds, new="1"), clock, live_rules=RULES)
    with pytest.raises(ValueError):
        PaperChannel(launch, sdk, dict(seeds, new="1"), clock)
    with closing(PaperChannel(launch, sdk, seeds, clock)) as resumed:
        assert resumed.trade_status == ("reduce_only", reason)
        assert list(resumed.group.books()) == [MEMBER]
        assert resumed.group.books()[MEMBER].cash == 1178766
        assert not resumed.submit("buy", "510300.SH", DAY, 4200, {MEMBER: 600})
        assert resumed.submit("sell", "510300.SH", DAY, 6000, {MEMBER: 400})
        assert sdk.sent[-1].side == 2 and sdk.sent[-1].quantity == 100


def test_live_async_etf_commission_and_cancel_cash(tmp_path):
    from contextlib import closing
    from account_allocation import Allocation, mills

    seeds = {"desk": "1000000"}
    obs = dict(identity=LIVE, day=DAY, available=mills("197996805.52"), frozen=0,
               positions={}, sellable={}, working=False)
    with closing(Allocation(tmp_path/"ledger", LIVE, lambda *_: 5000)) as group:
        group.start(seeds, lambda: obs, route_epoch=1)
        for available in ("197996805.53", "197996805.52"):
            assert group.reconcile(dict(obs, available=mills(available))) is None
        order = group.prepare("etf", "159780.SZ", DAY, 746, {"desk": 100}, lambda: obs)
        args = order["command_id"], DAY, "159780.SZ", 1
        group.apply(*args, execution="fill", quantity=100, price=746, executed_ms=NOW, actual_fee=5010)
        group.apply(*args, terminal=100)
        after = dict(obs, positions={"159780.SZ": 100}, sellable={"159780.SZ": 0})
        for available in ("197996730.92000002", "197996725.92"):
            after["available"] = mills(available)
            assert group.reconcile(after) is None
            assert group.books()["desk"].cash == mills("999920.39")
            assert group.preview(seeds, after["available"])["available"] == mills("196996805.52")
        with pytest.raises(ValueError, match="可卖持仓"):
            group.reconcile(dict(after, sellable={"159780.SZ": 1}))
        with pytest.raises(ValueError, match="持仓不符"):
            group.reconcile(dict(after, positions={"159780.SZ": 101}))


def test_no_buffer_shortfall_and_all_members_count(tmp_path):
    from contextlib import closing
    from account_allocation import Allocation

    obs = dict(identity=LIVE, day=DAY, available=3000000, frozen=0, positions={}, sellable={}, working=False)
    with closing(Allocation(tmp_path/"ledger", LIVE, lambda *_: 0)) as group:
        with pytest.raises(ValueError, match="未知"):
            group.start({"A": "1000"}, lambda: dict(obs, available=None))
        group.start({"A": "1000", "B": "2000"}, lambda: obs, route_epoch=1)
        assert group.account()["unallocated"] == 0
        shortage = dict(obs, available=2999990)
        assert group.start({"A": "1000"}, lambda: shortage, route_epoch=1)["restriction"] == "cash_mismatch"
        assert group.prepare("buy", "159780.SZ", DAY, 746, {"A": 100}, lambda: shortage) is None
        assert group.preview({"A": "1000"}, 3000010)["available"] == 0
