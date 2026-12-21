"""使用正式 SDK、mTLS 和 Proxy 的行情轮询；替身 Agent 遇到任何交易调用立即失败。"""

import json
import queue
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import grpc
import pytest

ROOT = Path(__file__).resolve().parents[3]
ADAPTER = ROOT / "src/QmtAdapters"
sys.path[:0] = [str(ADAPTER), str(ROOT / "connectors/qmt_shm/agent"), str(ROOT / "connectors/qmt_shm/host")]
from proxy.generate import generate

sdk = TemporaryDirectory()
assert generate(Path(sdk.name)) == 0
sys.path.insert(0, sdk.name)
from proxy import paper_config, trade_mode
from proxy.identity import credentials
from proxy.market import MarketServices
from proxy.paper import PaperBroker
from proxy.server import create_server
from proxy.services import Services
from proxy.trades import TradeServices
from qmt.proxy.v1 import accounts_pb2 as acct, accounts_pb2_grpc, orders_pb2 as order, orders_pb2_grpc
from qmt.proxy.v1 import market_pb2_grpc, reports_pb2 as report, reports_pb2_grpc, reference_pb2_grpc
from sdk.python_client import Client
from shm.channel import SourceError

DAY = 20261221
STAMP = int(datetime(2026, 12, 21, 10, tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000)
ETF = "510300.SH"


def profile(**overrides):
    base = json.loads((ADAPTER / "proxy/readonly.example.json").read_bytes())
    template = json.loads((ADAPTER / "proxy/account-reports.readonly.example.json").read_bytes())
    binding = dict(
        template["trade_binding"],
        binding_id="paper-stock",
        account_id="paper-stock",
        account_environment="simulation",
    )
    return dict(
        base,
        operations=base["operations"] + sorted(paper_config.TRADE_OPS),
        trade_binding=binding,
        writes_enabled=True,
        paper_broker=paper_config.settings(dict(initial_cash="10000", **overrides)),
    )


class Source:
    generation = 1

    def __init__(self):
        self.ticks = queue.Queue()
        self.selected = []
        self.unexpected = []

    def call(self, op, args, deadline):
        if op == "SetSymbols":
            self.selected.append(set(args["codes"]))
        elif op == "GetInstrument":
            return dict(instrument={"stock_code": args["stock_code"]}, is_trading=True, price_tick="0.001")
        elif op == "GetTradingDays":
            return dict(days=[args["first_day"]])
        elif op == "GetSnapshot":
            return dict(
                ticks=[
                    dict(instrument={"stock_code": s}, time_ms=STAMP, trading_day=DAY, last=10)
                    for s in args["codes"]
                ]
            )
        elif op == "PollQuotes":
            try:
                return dict(ticks=[self.ticks.get_nowait()])
            except queue.Empty:
                return dict(ticks=[])
        else:
            self.unexpected.append(op)
            raise AssertionError(op)
        return {}


class Proxy(TradeServices, MarketServices, Services):
    pass


def until(check):
    deadline = time.monotonic() + 4
    while not check():
        assert time.monotonic() < deadline
        time.sleep(0.01)


PAPER_SOURCE = str(uuid.uuid4())
TARGET = dict(source_id=PAPER_SOURCE, binding_id="paper-stock", active_trade_route="local_paper",
              route_epoch=1, paper_ledger_generation="initial")


def request(side=1, price="10", qty=100, expires_at_ms=STAMP + 30000):
    ident = str(uuid.uuid4())
    return order.PlaceLimitOrderRequest(
        key=order.CommandKey(expected=TARGET, command_id=ident, binding_id="paper-stock"),
        instrument={"stock_code": ETF},
        side=side,
        quantity=qty,
        limit_price=price,
        client_order_id=ident,
        expires_at_ms=expires_at_ms,
    )


class Fixture:
    def __init__(self, path):
        self.path, self.stamp, self.source = path, STAMP, Source()
        self.ident = str(uuid.uuid4())
        fp = credentials(lambda n, b: (path / n).write_bytes(b), self.ident, "localhost")
        (path / "client.id").write_text(self.ident)
        self.cfg = dict(
            channel={"profile": profile()},
            source_id=PAPER_SOURCE,
            workers=6,
            rpc_timeout_seconds=2,
            page_size=100,
            max_page_tokens=10,
            page_ttl_seconds=30,
            heartbeat_seconds=0.02,
            reconnect_grace=5,
            quote_poll_seconds=0.01,
            quote_retention_batches=20,
            quote_poll_count=8,
            clients={fp: dict(client_id=self.ident, bindings=["paper-stock"], download=False)},
        )
        self.clock = patch("proxy.trades.now_ms", lambda: self.stamp)
        self.clock.start()

    def start(self):
        self.svc = Proxy(self.source, self.cfg)
        self.svc.pair_directory = self.path
        self.server = create_server(self.cfg)
        for register in (
            reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server,
            market_pb2_grpc.add_MarketDataServiceServicer_to_server,
            accounts_pb2_grpc.add_AccountQueryServiceServicer_to_server,
            orders_pb2_grpc.add_OrderServiceServicer_to_server,
            reports_pb2_grpc.add_TradeReportServiceServicer_to_server,
        ):
            register(self.svc, self.server)
        tls = grpc.ssl_server_credentials(
            [((self.path / "server.key").read_bytes(), (self.path / "server.pem").read_bytes())],
            (self.path / "ca.pem").read_bytes(),
            require_client_auth=True,
        )
        port = self.server.add_secure_port(f"127.0.0.1:{getattr(self, 'port', 0)}", tls)
        self.port = port
        self.svc.init_market()
        self.svc.init_trades(self.path)
        self.server.start()
        p = self.path / "client.json"
        p.write_text(
            json.dumps(
                dict(
                    endpoint=f"localhost:{port}",
                    ca_file=str(self.path / "ca.pem"),
                    cert_file=str(self.path / "client.pem"),
                    key_file=str(self.path / "client.key"),
                    client_id_file=str(self.path / "client.id"),
                    timeout_ms=2000,
                )
            )
        )
        self.client = Client(p)

    def stop(self):
        self.client.close()
        self.server.stop(0).wait()
        self.svc.close_market()
        self.svc.close_trades()

    def tick(self, qty, price=10):
        self.stamp += 10
        self.source.ticks.put(
            dict(
                instrument={"stock_code": ETF},
                time_ms=self.stamp,
                trading_day=DAY,
                asks={"levels": [dict(price=price, quantity=qty)]},
                last=price,
            )
        )
        until(self.source.ticks.empty)
        with self.svc.source_lock:
            pass  # 轮询和本批 SQLite 提交都已完成。


def test_sdk_paper_route_and_restart(tmp_path):
    host = Fixture(tmp_path)
    host.start()
    balance = acct.AccountRequest(binding_id="paper-stock")
    listing = acct.AccountListRequest(binding_id="paper-stock")
    try:
        client = host.client
        assert client.accounts.GetAccount(balance).available_cash == "10000"
        first = request(qty=200)
        with pytest.raises(grpc.RpcError) as denied:
            client.orders.PlaceLimitOrder(first)
        assert denied.value.code() == grpc.StatusCode.PERMISSION_DENIED
        trade_mode.change(tmp_path, host.cfg["source_id"], False, True)
        external = client.subscribe(["600000.SH"])
        assert client.orders.PlaceLimitOrder(first).phase == 4
        second = request(price="9.99")
        assert client.orders.PlaceLimitOrder(second).phase == 4
        assert client.orders.PlaceLimitOrder(first).phase == 4
        assert client.accounts.GetAccount(balance).frozen_cash == "3009"
        until(lambda: {ETF, "600000.SH"} in host.source.selected)
        host.tick(60)
        host.tick(60)
        fills = client.accounts.ListFills(listing).fills
        assert len(fills) == 1 and fills[0].quantity == 60
        assert fills[0].broker_order_id != first.key.command_id
        stream = client.reports.WatchTradeReports(
            report.WatchTradeReportsRequest(expected=TARGET, binding_id="paper-stock", initial=1)
        )
        acceptance = next(stream).event
        assert acceptance.command_id == first.key.command_id and acceptance.order.status == 2
        assert acceptance.order.broker_order_id == fills[0].broker_order_id
        cursor = acceptance.cursor
        stream.cancel()
        host.stop()
        host.start()
        client = host.client
        assert client.orders.GetCommand(first.key).phase == 4
        assert len(client.accounts.ListFills(listing).fills) == 1
        stream = client.reports.WatchTradeReports(
            report.WatchTradeReportsRequest(expected=TARGET, binding_id="paper-stock", after_cursor=cursor)
        )
        assert next(stream).event.command_id == second.key.command_id
        stream.cancel()
        external = client.subscribe(["600000.SH"])
        host.tick(60)
        assert len(client.accounts.ListFills(listing).fills) == 1
        host.tick(100, 9.99)
        rows = client.accounts.ListOrders(listing).orders
        assert [(r.filled_quantity, r.status) for r in rows] == [(160, 3), (0, 2)]
        for req, row in zip((first, second), rows, strict=True):
            cancel = order.CancelOrderRequest(
                key=order.CommandKey(expected=TARGET, binding_id="paper-stock", command_id=str(uuid.uuid4())),
                broker_order_id=row.broker_order_id,
                original_command_id=req.key.command_id,
                expires_at_ms=STAMP + 30000,
            )
            assert client.orders.CancelOrder(cancel).cancel_signal_sent
            assert client.orders.CancelOrder(cancel).cancel_signal_sent
        until(lambda: host.source.selected[-1] == {"600000.SH"})
        assert client.accounts.GetAccount(balance).available_cash == "8396"
        (pos,) = client.accounts.ListPositions(listing).positions
        assert (pos.quantity, pos.sellable_quantity) == (160, 0)
        assert client.orders.PlaceLimitOrder(request(side=2)).phase == 3
        host.stamp += 86400000
        assert client.accounts.ListPositions(listing).positions[0].sellable_quantity == 160
        assert not client.accounts.ListOrders(listing).orders
        # 同一标的旧委托到期后，次日的新委托仍要更新到期时间。
        host.stamp = STAMP + 86400000
        assert client.orders.PlaceLimitOrder(request(expires_at_ms=host.stamp + 30000)).phase == 4
        old_expiry = host.svc.paper_expiry
        host.stamp += 86400000
        assert client.orders.PlaceLimitOrder(request(expires_at_ms=host.stamp + 30000)).phase == 4
        assert host.svc.paper_expiry == old_expiry + 86400
        assert not host.source.unexpected
    finally:
        host.stop()
        host.clock.stop()


def test_settlement_fees_expiry_and_risk(tmp_path):
    db = sqlite3.connect(tmp_path / "fixture.sqlite3")
    db.row_factory = sqlite3.Row
    events = []
    broker = PaperBroker(db, profile(t0_etfs=[ETF]), events.append)

    def cmd(side, quantity, price="10", symbol=ETF):
        return dict(
            command_id=str(uuid.uuid4()),
            entrust_id="example",
            operation="order.insert",
            side=side,
            quantity=quantity,
            limit_price=price,
            symbol=symbol,
        )

    buy = cmd("buy", 100)
    broker.dispatch(buy, STAMP)
    broker.fill(broker.order(buy["command_id"]), 40, 10000, STAMP + 1)
    broker.fill(broker.order(buy["command_id"]), 60, 10000, STAMP + 2)
    assert broker.balance() == 8995000
    sale = cmd("sell", 100)
    broker.dispatch(sale, STAMP + 3)
    assert broker.position(ETF, DAY)["frozen_quantity"] == 100
    with pytest.raises(SourceError):
        broker.dispatch(cmd("sell", 100), STAMP + 4)
    broker.fill(broker.order(sale["command_id"]), 40, 10000, STAMP + 5)
    broker.expire(STAMP + 5 * 3600000)
    assert events[-1]["order"]["status"] == 6 and events[-1]["order"]["filled_quantity"] == 40
    assert broker.position(ETF, DAY)["sellable_quantity"] == 60
    assert broker.fees(1000000, "600000.SH", 2) == 5500
    for bad, stamp in [
        (cmd("buy", 10000), STAMP),
        (cmd("buy", 10), STAMP),
        (cmd("buy", 100), STAMP + 2 * 3600000),
        (cmd("buy", 100, "10.001", "600000.SH"), STAMP),
        (cmd("buy", 100, "10", "000001.SH"), STAMP),
    ]:
        with pytest.raises(SourceError):
            broker.dispatch(bad, stamp)
    db.close()


def test_market_only_model_and_portable_settings():
    from manager import configuration
    from manager.capabilities import compose, MARKET

    public = json.loads((ADAPTER / "proxy/readonly.example.json").read_bytes())
    paper = compose(public, MARKET, "", "live", {})
    agent = paper_config.market_profile(paper)
    assert not (set(agent["operations"]) & paper_config.TRADE_OPS)
    assert "trade_binding" not in agent and not agent["writes_enabled"]
    assert paper["trade_binding"]["account_environment"] == "simulation"
    loc = configuration.fields(ROOT)
    portable = configuration.parse(json.dumps(configuration.portable(loc, paper)))
    assert configuration.editor_profile(portable, public)["paper_broker"] == paper["paper_broker"]
    assert paper_config.market_profile(public) is public
    with pytest.raises(ValueError):
        compose(public, [], "", "live", {})
    for key, bad in [("initial_cash", "nan"), ("commission_bps", -1), ("t0_etfs", ["600000.SH"])]:
        with pytest.raises(ValueError):
            paper_config.settings({key: bad})


def test_generated_pair_reset_preserves_old_account(tmp_path, monkeypatch):
    import ast
    from manager.runtime import ProxyRuntime
    from manager.setup import Instances
    from proxy import pair
    from proxy.manifest import verify_manifest
    from guanheng_qmt_shm_agent import windows_security

    sdk_file = tmp_path / "sdk.json"
    sdk_file.write_text("{}")
    license_file = tmp_path / "license"
    license_file.write_text("fixture")
    monkeypatch.setattr(windows_security, "libraries", lambda: (None, None))
    monkeypatch.setattr(windows_security, "current_session", lambda _: 1)
    if sys.platform != "win32":
        monkeypatch.setattr(
            pair, "create_private_control_directory", lambda directory, **_: directory.mkdir(mode=0o700)
        )
        monkeypatch.setattr(pair, "write_private_new", lambda file, data, **_: file.write_bytes(data))
    monkeypatch.setattr(pair, "_prepare_runtime", lambda *_: ("", {"runtime_sha256": "0" * 64}))

    def create(directory, config):
        path = tmp_path / "profile.json"
        path.write_text(json.dumps(config))
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "pair",
                "--profile",
                str(path),
                "--sdk",
                str(sdk_file),
                "--license",
                str(license_file),
                "--out",
                str(directory),
            ],
        )
        pair.main()
        verify_manifest(directory)
        cfg = json.loads((directory / "proxy.json").read_bytes())
        script = (directory / "strategy.py").read_text()
        embedded = next(
            n
            for n in ast.parse(script).body
            if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "_settings"
        )
        assert ast.literal_eval(embedded.value)["profile"] == paper_config.market_profile(
            cfg["channel"]["profile"]
        )
        assert all(
            f'globals().get("{name}")' not in script
            for name in ("passorder", "cancel", "get_trade_detail_data")
        )
        assert next(iter(cfg["clients"].values()))["bindings"] == ["paper-stock"]
        return cfg

    first = tmp_path / "pair"
    base = profile()
    initial = base["paper_broker"]
    original = create(first, base)
    registry = Instances(tmp_path / "manager")
    registry.activate(first, tmp_path, "WT_PROXY", "", "", 0)
    manifest = registry.default()[3]
    saved = dict(initial, initial_cash="20000")
    registry.save_paper_defaults(manifest, initial, saved, initial)
    assert registry.paper_defaults(manifest, initial) == saved
    with pytest.raises(ValueError):
        registry.save_paper_defaults(manifest, initial, initial, initial)
    assert json.loads((first / "proxy.json").read_bytes())["channel"]["profile"]["paper_broker"] == initial
    runtime = ProxyRuntime(first)
    for cash in ("10000", "20000"):
        svc = Proxy(Source(), original)
        svc.init_market()
        try:
            svc.init_trades(first)
            assert svc.paper.query("GetAccount", STAMP)["rows"][0]["available_cash"] == cash
            assert not trade_mode.current(first, original["source_id"])
            with pytest.raises(RuntimeError, match="Proxy"):
                runtime.reset_paper_account(saved, "", lambda: None)
        finally:
            svc.close_market()
            svc.close_trades()
        if cash == "10000":
            archive = runtime.reset_paper_account(saved, "", lambda: None)
            with sqlite3.connect(archive) as old:
                assert old.execute("SELECT balance FROM paper_cash").fetchone() == (10000000,)
            verify_manifest(first)
            assert registry.default()[3] == manifest
            with pytest.raises(ValueError, match="已被重置"):
                runtime.reset_paper_account(saved, "", lambda: None)


def test_quote_age_missing_book_and_fifo(tmp_path):
    from qmt.proxy.v1 import common_pb2

    db = sqlite3.connect(tmp_path / "quotes.sqlite3")
    db.row_factory = sqlite3.Row
    events = []
    broker = PaperBroker(db, profile(), events.append)

    def place(price):
        ident = str(uuid.uuid4())
        broker.dispatch(
            dict(
                command_id=ident,
                entrust_id=ident,
                operation="order.insert",
                side="buy",
                quantity=100,
                limit_price=price,
                symbol=ETF,
            ),
            STAMP,
        )
        return ident

    low, high, equal = place("9.9"), place("10"), place("10")

    def tick(offset, volume, delay=0):
        msg = common_pb2.Tick(time_ms=STAMP + offset, trading_day=DAY, instrument={"stock_code": ETF})
        if volume is not None:
            msg.asks.levels.add(price=9.9, quantity=volume)
        broker.tick(msg, STAMP + offset + delay)

    tick(1, 150, 20000)
    assert not any("fill" in event for event in events)
    tick(2, 150)
    tick(3, None)
    tick(4, 150)
    assert [broker.order(i)["filled"] for i in (low, high, equal)] == [0, 100, 50]
    tick(5, 220)
    assert [broker.order(i)["filled"] for i in (low, high, equal)] == [20, 100, 100]
    db.close()


def test_account_marks_include_quotes_received_during_the_snapshot_rpc(tmp_path):
    host = Fixture(tmp_path)
    try:
        host.start()
        try:
            trade_mode.change(tmp_path, host.cfg["source_id"], False, True)
            assert host.client.orders.PlaceLimitOrder(request()).phase == 4
            until(lambda: any(ETF in selected for selected in host.source.selected))
            host.tick(100)
            original_call = host.source.call

            def snapshot(op, args, deadline):
                if op == "GetSnapshot":
                    host.stamp += 10
                    return dict(ticks=[dict(instrument={"stock_code": ETF}, time_ms=host.stamp, last=11)])
                return original_call(op, args, deadline)

            with patch.object(host.source, "call", side_effect=snapshot):
                account = host.client.accounts.GetAccount(acct.AccountRequest(binding_id="paper-stock"))
            assert account.market_value == "1100"
            assert account.observation.observed_at_ms == host.stamp
        finally:
            host.stop()
    finally:
        host.clock.stop()


def test_paper_sell_reserves_fees_across_partial_fill_rounding():
    symbol = "520000.SH"
    config = profile(commission_bps="1000", minimum_fee="0", t0_etfs=[symbol])
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    try:
        broker = PaperBroker(db, config, lambda event: None)
        db.execute("UPDATE paper_cash SET balance=0")
        db.execute("INSERT INTO paper_positions VALUES(?,?,?,?,?,?)", (symbol, 100, 0, DAY, 1, STAMP))
        ident = str(uuid.uuid4())
        broker.dispatch(dict(command_id=ident, entrust_id=ident, operation="order.insert", side="sell",
                             quantity=100, limit_price="0.001", symbol=symbol), STAMP)
        broker.fill(broker.order(ident), 49, 1, STAMP + 1)
        assert broker.balance() == 49
        assert broker.frozen_cash() == 9
        db.execute("UPDATE paper_cash SET balance=9")  # Another order spends the available cash.
        broker.fill(broker.order(ident), 1, 1, STAMP + 2)
        assert broker.balance() == 0
        assert broker.frozen_cash() == 0
    finally:
        db.close()


def test_same_client_after_paper_reset(tmp_path, monkeypatch):
    from manager.runtime import ProxyRuntime
    from proxy import paper_ledger
    from proxy.manifest import build_manifest

    host = Fixture(tmp_path)
    generate(tmp_path / "sdk")
    (tmp_path / "proxy.json").write_text(json.dumps(host.cfg))
    (tmp_path / "pair.json").write_text(json.dumps(build_manifest(tmp_path, "")))
    runtime = ProxyRuntime(tmp_path)
    active = profile()["paper_broker"]
    new = dict(active, initial_cash="25000", minimum_fee="12")
    listing = acct.AccountListRequest(binding_id="paper-stock")
    balance = acct.AccountRequest(binding_id="paper-stock")
    first = request(qty=200)
    try:
        host.start()
        try:
            config = (tmp_path / "client.json").read_bytes()
            trade_mode.change(tmp_path, host.cfg["source_id"], False, True)
            host.client.orders.PlaceLimitOrder(first)
            host.tick(60)
            until(lambda: bool(host.client.accounts.ListFills(listing).fills))
            stream = host.client.reports.WatchTradeReports(report.WatchTradeReportsRequest(expected=TARGET, binding_id="paper-stock", initial=1))
            cursor = next(stream).event.cursor
            stream.cancel()
        finally:
            host.stop()

        with monkeypatch.context() as patcher:
            def fail_backup(*_):
                raise OSError("disk full")
            patcher.setattr(paper_ledger, "_archive", fail_backup)
            with pytest.raises(OSError, match="disk full"):
                runtime.reset_paper_account(new, "", lambda: None)
        assert not list(runtime.root.glob("paper-*.sqlite3"))
        archive = runtime.reset_paper_account(new, "", lambda: None)
        with sqlite3.connect(archive) as old:
            assert old.execute("SELECT COUNT(*) FROM paper_fills").fetchone() == (1,)
            assert paper_ledger.ledger_state(old, active) == ("", active)
        generation, effective = paper_ledger.read_state(tmp_path, active)
        assert generation and effective == new
        host.start()
        try:
            assert (tmp_path / "client.json").read_bytes() == config
            client = host.client
            assert client.accounts.GetAccount(balance).available_cash == "25000"
            assert not client.accounts.ListPositions(listing).positions
            assert not client.accounts.ListFills(listing).fills
            replay = client.reports.WatchTradeReports(report.WatchTradeReportsRequest(expected=TARGET, binding_id="paper-stock", after_cursor=cursor))
            with pytest.raises(grpc.RpcError) as gap:
                next(replay)
            assert gap.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            with pytest.raises(grpc.RpcError) as stale:
                client.orders.PlaceLimitOrder(first)
            assert stale.value.code() == grpc.StatusCode.FAILED_PRECONDITION
            current = dict(TARGET, paper_ledger_generation=generation)
            replay = client.reports.WatchTradeReports(report.WatchTradeReportsRequest(
                expected=current, binding_id="paper-stock", after_cursor=cursor))
            with pytest.raises(grpc.RpcError) as gap:
                next(replay)
            assert gap.value.code() == grpc.StatusCode.OUT_OF_RANGE
            duplicate = request()
            duplicate.key.expected.paper_ledger_generation = generation
            duplicate.client_order_id = first.client_order_id
            with pytest.raises(grpc.RpcError) as conflict:
                client.orders.PlaceLimitOrder(duplicate)
            assert conflict.value.code() == grpc.StatusCode.ALREADY_EXISTS
            assert not client.accounts.ListOrders(listing).orders
            new_request = request()
            new_request.key.expected.paper_ledger_generation = generation
            assert client.orders.PlaceLimitOrder(new_request).phase == 4
            assert client.accounts.GetAccount(balance).frozen_cash == "1012"
            assert not host.source.unexpected
        finally:
            host.stop()
    finally:
        host.clock.stop()


def test_reset_unopened_paper_account_only(tmp_path):
    from proxy import paper_ledger

    initial = profile()
    params = dict(initial["paper_broker"], initial_cash="15000")
    market_only = paper_config.market_profile(initial)
    with pytest.raises(ValueError, match="本地仿真"):
        paper_ledger.reset_offline(tmp_path, market_only, params, "", tmp_path)
    assert not (tmp_path / "trade.sqlite3").exists()
    assert paper_ledger.reset_offline(tmp_path, initial, params, "", tmp_path) is None
    with sqlite3.connect(tmp_path / "trade.sqlite3") as db:
        broker = PaperBroker(db, initial, lambda _: None)
        assert broker.balance() == 15000000


def test_member_books_with_real_paper_sdk(tmp_path):
    from contextlib import closing
    from types import SimpleNamespace

    sys.path.insert(0, str(ROOT / "strategies"))
    from paper_allocation import DualBatch, PaperChannel, preview

    host = Fixture(tmp_path)
    host.start()
    try:
        trade_mode.change(tmp_path, host.cfg["source_id"], False, True)
        launch = SimpleNamespace(root=tmp_path / "runs", expected=TARGET, enabled=True,
                                 generation=host.svc.runtime_generation, check=lambda sdk: None)
        seeds = {"A":"4000", "B":"5000"}
        assert preview(tmp_path, host.client, TARGET, launch.generation, seeds,
                       lambda: host.stamp/1000)["required"] == 9000000
        with closing(PaperChannel(launch, host.client, seeds, lambda: host.stamp/1000)) as channel:
            batch = DualBatch(channel, list(seeds), "SSE.ETF.510300", SimpleNamespace(allow_write=lambda: True))
            for name in seeds:
                batch.signal(name, DAY, 931, 10.0, True, False, 100)
            until(lambda: {ETF} in host.source.selected)
            host.tick(100)
            channel.poll()
            assert channel.group.books()["A"].cash == 2995000
            assert channel.group.books()["B"].cash == 5000000
            assert channel.group.pending()
            (row,) = host.client.accounts.ListOrders(acct.AccountListRequest(binding_id="paper-stock")).orders
            assert row.ordered_quantity == 200
            host.client.orders.CancelOrder(order.CancelOrderRequest(
                key=order.CommandKey(expected=TARGET, binding_id="paper-stock", command_id=str(uuid.uuid4())),
                original_command_id=channel.group.pending()[0]["command"], broker_order_id=row.broker_order_id,
                expires_at_ms=STAMP+30000))
            assert channel.drain()
        with closing(PaperChannel(launch, host.client, seeds, lambda: host.stamp/1000)) as channel:
            assert channel.group.books()["A"].position(ETF, DAY)["quantity"] == 100
            assert channel.group.books()["B"].positions == {}
            assert channel.group.reserves() == ({}, {})
        assert not host.source.unexpected
    finally:
        host.stop()
        host.clock.stop()


def test_adopt_prior_simulated_fill_once(tmp_path):
    from contextlib import closing
    from types import SimpleNamespace
    sys.path.insert(0, str(ROOT / "strategies"))
    from paper_allocation import PaperChannel, preview

    host = Fixture(tmp_path)
    host.start()
    try:
        trade_mode.change(tmp_path, host.cfg["source_id"], False, True)
        client = host.client
        client.orders.PlaceLimitOrder(request(qty=300))
        until(lambda: {ETF} in host.source.selected)
        host.tick(300)
        clock = lambda: host.stamp / 1000
        seeds = {"A": "1000", "B": "2000"}
        gen = host.svc.runtime_generation
        scope = dict(instruments=["SSE.ETF.510300"])
        first = preview(tmp_path, client, TARGET, gen, seeds, clock, inventory=scope)
        assert first["holdings"][0]["remaining"] == 300
        choice = dict(scope, baseline=first["baseline"], quantities={"B": {ETF: 200}})
        plan = preview(tmp_path, client, TARGET, gen, seeds, clock, inventory=choice)
        assert plan["holdings"][0]["remaining"] == 100
        launch = SimpleNamespace(root=tmp_path/"runs", expected=TARGET, enabled=True,
                                 generation=gen, check=lambda sdk: None, inventory=choice,
                                 opening_baseline=plan["baseline"])
        with closing(PaperChannel(launch, client, seeds, clock)) as channel:
            assert channel.ready == DAY
            assert channel.group.account()["cursor"]
            assert channel.group.view("B", DAY, {ETF: 10000})["pnl"] == 0
            assert not channel.group.books()["A"].positions
        launch.inventory, launch.opening_baseline = scope, None
        with closing(PaperChannel(launch, client, seeds, clock)) as channel:
            assert channel.group.books()["B"].position(ETF, DAY)["quantity"] == 200
            assert not channel.group.db.execute("SELECT * FROM fills").fetchall()
            client.orders.PlaceLimitOrder(request())
            with pytest.raises(ValueError, match="未归属"):
                channel.poll()
        assert not host.source.unexpected
    finally:
        host.stop()
        host.clock.stop()


def test_reduce_only_submits_verified_sale_and_blocks_unknown_old_sale(tmp_path, monkeypatch):
    from contextlib import closing
    from types import SimpleNamespace
    sys.path.insert(0, str(ROOT / "strategies"))
    from paper_allocation import PaperChannel, preview

    host = Fixture(tmp_path)
    host.cfg["channel"]["profile"] = profile(t0_etfs=[ETF])
    host.start()
    try:
        trade_mode.change(tmp_path, host.cfg["source_id"], False, True)
        client = host.client
        client.orders.PlaceLimitOrder(request(qty=300))
        until(lambda: {ETF} in host.source.selected)
        host.tick(300)
        clock = lambda: host.stamp / 1000
        seeds = {"A": "1000", "B": "2000"}
        scope = dict(instruments=["SSE.ETF.510300"])
        gen = host.svc.runtime_generation
        initial = preview(tmp_path, client, TARGET, gen, seeds, clock, inventory=scope)
        choice = dict(scope, baseline=initial["baseline"], quantities={"A": {ETF: 200}})
        launch = SimpleNamespace(root=tmp_path/"runs", expected=TARGET, enabled=True,
                                 generation=gen, check=lambda sdk: None, inventory=choice,
                                 opening_baseline=initial["baseline"])
        with closing(PaperChannel(launch, client, seeds, clock)) as channel:
            observe = channel.observe
            initial_orders = client.accounts.ListOrders(acct.AccountListRequest(binding_id="paper-stock"))
            assert len(initial_orders.orders) == 1
            monkeypatch.setattr(channel, "observe", lambda: dict(observe(), available=None))
            channel.poll()
            assert channel.trade_status == ("reduce_only", "cash_unknown")
            monkeypatch.setattr(channel, "observe", lambda: dict(observe(), sellable={ETF: 299}, available=0))
            with pytest.raises(ValueError, match="可卖"):
                channel.poll()
            assert channel.trade_status == ("paused", "reconciliation_failed")
            monkeypatch.setattr(channel, "observe", observe)
            channel.poll()
            assert channel.trade_status == ("ready", None)

            def mismatch():
                row = observe()
                return dict(row, available=row["available"] + 1000)

            monkeypatch.setattr(channel, "observe", mismatch)
            channel.submit("block-buy", ETF, DAY, 10000, {"B": 100})
            assert channel.trade_status == ("reduce_only", "cash_mismatch")
            assert not channel.group.pending()

            place = client.orders.PlaceLimitOrder
            calls = []
            def drop_reply_after_send(req, **options):
                calls.append(req)
                place(req, **options)
                raise TimeoutError

            def unknown_command(*args, **kwargs):
                raise TimeoutError

            monkeypatch.setattr(client.orders, "PlaceLimitOrder", drop_reply_after_send)
            monkeypatch.setattr(client.orders, "GetCommand", unknown_command)
            with pytest.raises(TimeoutError):
                channel.submit("mixed", ETF, DAY, 10000, {"A": 100, "B": 100})
            assert len(calls) == 1 and calls[0].side == 2 and calls[0].quantity == 100
            assert channel.trade_status == ("paused", "pending_order")
            channel.submit("block-second-sale", ETF, DAY, 10000, {"A": 0})
            assert len(calls) == 1
            channel.poll()
            # 丢收据时禁止新单，追到受理回报和券商编号后仅冻结在途份额。
            assert channel.group.pending()[0]["broker"]
            # 收据追平后，仿真账户仍须精确核对之前注入的现金差额。
            assert channel.trade_status == ("reduce_only", "cash_mismatch")
            monkeypatch.setattr(channel, "observe", observe)
            channel.poll()
            assert channel.trade_status == ("ready", None)
            assert channel.group.reserves()[1]["A", ETF] == 100
            orders = client.accounts.ListOrders(acct.AccountListRequest(binding_id="paper-stock")).orders
            assert sorted((r.side, r.ordered_quantity) for r in orders) == [(1, 300), (2, 100)]
        assert not host.source.unexpected
    finally:
        host.stop()
        host.clock.stop()


@pytest.mark.parametrize("case", ["prepared", "unknown", "partial", "warmup", "cash", "lost_reply"])
def test_member_recovery_without_resending(tmp_path, monkeypatch, case):
    from contextlib import closing
    from types import SimpleNamespace
    from unittest.mock import Mock
    sys.path.insert(0, str(ROOT / "strategies"))
    from paper_allocation import DualBatch, PaperChannel, preview

    host = Fixture(tmp_path)
    host.start()
    try:
        trade_mode.change(tmp_path, host.cfg["source_id"], False, True)
        launch = SimpleNamespace(root=tmp_path / "runs", expected=TARGET, enabled=True,
                                 generation=host.svc.runtime_generation, check=lambda sdk: None)
        seeds = {"A": "4000", "B": "5000"}
        def opened():
            return closing(PaperChannel(launch, host.client, seeds, lambda: host.stamp/1000))

        with opened() as channel:
            if case == "prepared":
                channel.group.prepare("lost", ETF, DAY, 10000, {"A": 100}, channel.observe,
                                      dispatch=(host.client.identity, host.stamp+5000))
            elif case == "unknown":
                monkeypatch.setattr(host.client.orders, "PlaceLimitOrder", Mock(side_effect=TimeoutError))
                with pytest.raises(grpc.RpcError):
                    channel.submit("lost", ETF, DAY, 10000, {"A": 100})
            elif case == "lost_reply":
                place = host.client.orders.PlaceLimitOrder
                def delivered(req, **kwargs):
                    place(req, **kwargs)
                    raise TimeoutError
                with monkeypatch.context() as scoped:
                    scoped.setattr(host.client.orders, "PlaceLimitOrder", delivered)
                    scoped.setattr(host.client.orders, "GetCommand", Mock(side_effect=TimeoutError))
                    with pytest.raises(TimeoutError):
                        channel.submit("lost", ETF, DAY, 10000, {"A": 100})
            elif case == "partial":
                channel.submit("active", ETF, DAY, 10000, {"A": 200})
                until(lambda: {ETF} in host.source.selected)
                host.tick(100)
            else:
                batch = DualBatch(channel, list(seeds), "SSE.ETF.510300", Mock())
                batch.signal("A", DAY, 931, None, case == "cash", False, 1000)
                batch.signal("B", DAY, 931, 10.0, True, False, 100)
            assert channel.group.pending()
        if case == "lost_reply":
            def preflight(members, **options):
                return preview(tmp_path, host.client, TARGET, launch.generation, members,
                               lambda: host.stamp/1000, inventory=dict(instruments=["SSE.ETF.510300"], **options))

            assert preflight(seeds)["new"] == []
            with pytest.raises(ValueError, match="原委托成员"):
                preflight({"B": "5000"})
            with pytest.raises(ValueError, match="不能增加成员"):
                preflight(dict(seeds, C="1000"))
            with pytest.raises(ValueError, match="不能重新接管"):
                preflight(seeds, quantities={"A": {ETF: 100}})
            with pytest.raises(ValueError, match="原委托成员"):
                PaperChannel(launch, host.client, {"B": "5000"}, lambda: host.stamp/1000)
        with opened() as channel:
            if case != "prepared":
                assert channel.group.pending()
                host.stamp += 31000
                channel.poll()
            assert channel.trade_status == ("ready", None)
            assert channel.group.reserves() == ({}, {})
            rows = host.client.accounts.ListOrders(acct.AccountListRequest(binding_id="paper-stock")).orders
            assert len(rows) == int(case in ("partial", "cash", "warmup", "lost_reply"))
            if case == "partial":
                assert channel.group.books()["A"].position(ETF, DAY)["quantity"] == 100
            elif rows:
                assert rows[0].ordered_quantity == 100
    finally:
        host.stop()
        host.clock.stop()


def test_legacy_pending_order_is_blocked_after_route_epoch_changes(tmp_path):
    from contextlib import closing
    from types import SimpleNamespace

    sys.path.insert(0, str(ROOT / "strategies"))
    from paper_allocation import PaperChannel, preview
    from proxy import trade_route
    from runtime_paths import allocation_file

    host = Fixture(tmp_path)
    next(iter(host.cfg["clients"].values()))["writes_enabled"] = True
    seeds = {"A": "4000"}
    clock = lambda: host.stamp / 1000

    def launch(expected):
        return SimpleNamespace(root=tmp_path / "runs", expected=expected, enabled=True,
                               generation=host.svc.runtime_generation, check=lambda sdk: None)

    try:
        trade_route.write_route(tmp_path, "local_paper", dict(initial_cash="10000"))
        host.start()
        try:
            with closing(PaperChannel(launch(TARGET), host.client, seeds, clock)) as channel:
                channel.submit("legacy", ETF, DAY, 10000, {"A": 100})
                assert len(channel.group.pending()) == 1
        finally:
            host.stop()
        with closing(sqlite3.connect(allocation_file(tmp_path, TARGET))) as db, db:
            db.execute("UPDATE account SET identity=?", (json.dumps(TARGET),))
            db.execute("ALTER TABLE account DROP COLUMN route_epoch")

        # 只写临时路由配置，全程由 mock 源提供行情。
        trade_route.write_route(tmp_path, "qmt_counter")
        route = trade_route.write_route(tmp_path, "local_paper")
        assert route["route_epoch"] == 3
        host.start()
        try:
            current = dict(TARGET, route_epoch=3)
            with pytest.raises(ValueError, match="跨路由切换的未结委托"):
                preview(tmp_path, host.client, current, host.svc.runtime_generation, seeds, clock)
            with pytest.raises(ValueError, match="跨路由切换的未结委托"):
                PaperChannel(launch(current), host.client, seeds, clock)
            with closing(sqlite3.connect(allocation_file(tmp_path, current))) as db:
                assert db.execute("SELECT route_epoch FROM account").fetchone() == (1,)
                assert db.execute("SELECT closed FROM plans").fetchone() == (0,)
        finally:
            host.stop()
    finally:
        host.clock.stop()


def test_bar_signal_flushes_pending_reports_within_poll_throttle(tmp_path):
    from contextlib import closing
    from types import SimpleNamespace

    sys.path.insert(0, str(ROOT / "strategies"))
    from paper_allocation import DualBatch, PaperChannel

    host = Fixture(tmp_path)
    host.start()
    try:
        trade_mode.change(tmp_path, host.cfg["source_id"], False, True)
        seeds = {"A": "4000", "B": "4000"}
        launch = SimpleNamespace(root=tmp_path / "runs", expected=TARGET, enabled=True,
                                 generation=host.svc.runtime_generation, check=lambda sdk: None)
        with closing(PaperChannel(launch, host.client, seeds, lambda: host.stamp / 1000)) as channel:
            hb = SimpleNamespace(allow_write=lambda: True, decision=lambda *_: None)
            batch = DualBatch(channel, list(seeds), "SSE.ETF.510300", hb)
            for name in seeds:
                batch.signal(name, DAY, 931, 10.0, True, False, 100)
            assert channel.group.pending()
            until(lambda: {ETF} in host.source.selected)
            channel.poll()  # 设置 2 秒轮询节流窗口
            host.tick(200)  # 窗口内完全成交，本地账本尚未追平
            assert channel.group.pending()
            for name in seeds:
                batch.signal(name, DAY, 932, 10.0, False, False, 100)
            # 新 K 线决策前强制追平：成交与终态回报已入账，不再被旧未结委托跳过。
            assert not channel.group.pending()
            assert channel.group.books()["A"].position(ETF, DAY)["quantity"] == 100
            assert channel.group.books()["B"].position(ETF, DAY)["quantity"] == 100
    finally:
        host.stop()
        host.clock.stop()
