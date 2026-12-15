"""受管 CTA 本地仿真分账。只接受 local_paper，绝不回落到原生执行器。"""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from hashlib import sha256
from threading import RLock
from time import monotonic, time
from uuid import uuid4

from account_ledger import AccountLedger, continuous, cumulative_fee
from account_allocation import Allocation, encode, mills
from runtime_paths import allocation_file
from proxy.paper_config import settings, is_etf


def open_book(path, client, expected, generation):
    from qmt.proxy.v1 import reference_pb2 as ref

    info = client.reference.GetRuntimeInfo(
        ref.RuntimeInfoRequest(), timeout=min(client.timeout, 2.5)
    )
    account = info.account
    if (
        info.process_generation != generation
        or info.source_id != expected["source_id"]
        or account.active_trade_route != "local_paper"
        or not account.HasField("paper_rules")
        or any(
            getattr(account, k) != v for k, v in expected.items() if k != "source_id"
        )
    ):
        raise ValueError("未核实本地仿真费率和可卖规则，请更新 Proxy")
    raw = account.paper_rules
    rules = settings(
        dict(
            commission_bps=raw.commission_bps,
            minimum_fee=raw.minimum_fee,
            sell_tax_bps=raw.sell_tax_bps,
            t0_etfs=list(raw.t0_etfs),
        )
    )

    def fees(gross, symbol, side):
        return cumulative_fee(gross, rules, taxable=side == 2 and not is_etf(symbol))

    return Allocation(path, expected, fees, rules["t0_etfs"], threaded=True)


def snapshot(client, expected, generation, clock=time):
    from qmt.proxy.v1 import accounts_pb2 as api

    binding = expected["binding_id"]
    options = dict(
        timeout=min(client.timeout, 2.5), metadata=(("x-qmt-paper-only", "1"),)
    )
    balance = client.accounts.GetAccount(
        api.AccountRequest(binding_id=binding), **options
    )
    day = balance.observation.trading_day

    def validate(obs):
        if (
            not day
            or obs.trading_day != day
            or obs.process_generation != generation
            or obs.account_environment != "simulation"
            or obs.active_trade_route != "local_paper"
            or any(getattr(obs, k) != v for k, v in expected.items())
            or not -2000 <= clock() * 1000 - obs.observed_at_ms <= 10000
        ):
            raise ValueError("仿真账户身份或观测时间不符")

    validate(balance.observation)
    if not balance.HasField("frozen_cash"):
        raise ValueError("仿真账户冻结资金未知")

    def pages(method, attr):
        token, seen, stamp = b"", set(), None
        while True:
            page = method(
                api.AccountListRequest(binding_id=binding, page_token=token), **options
            )
            validate(page.info.observation)
            if stamp is not None and stamp != page.info.observation.observed_at_ms:
                raise ValueError("分页观测变化")
            stamp = page.info.observation.observed_at_ms
            yield from getattr(page, attr)
            token = page.info.next_page_token
            if not token:
                return
            if token in seen:
                raise ValueError("重复分页")
            seen.add(token)

    positions, sellable, yesterday = {}, {}, {}
    frozen_positions = False
    for row in pages(client.accounts.ListPositions, "positions"):
        symbol = row.instrument.stock_code
        if (
            not symbol
            or symbol in positions
            or not row.HasField("frozen_quantity")
            or row.frozen_quantity > row.quantity
            or not row.HasField("yesterday_quantity")
            or row.yesterday_quantity > row.quantity
            or not row.HasField("sellable_quantity")
            or row.sellable_quantity > row.quantity
        ):
            raise ValueError("持仓观测不完整")
        frozen_positions |= bool(row.frozen_quantity)
        yesterday[symbol] = row.yesterday_quantity
        positions[symbol] = row.quantity
        sellable[symbol] = row.sellable_quantity
    orders = list(pages(client.accounts.ListOrders, "orders"))
    fills = list(pages(client.accounts.ListFills, "fills"))

    def fingerprint(rows):
        return sha256(
            b"".join(
                sorted(
                    sha256(r.SerializeToString(deterministic=True)).digest()
                    for r in rows
                )
            )
        ).hexdigest()

    for symbol in list(positions):
        if positions[symbol] == 0:
            del positions[symbol], sellable[symbol], yesterday[symbol]
    validate(balance.observation)
    return dict(
        day=day,
        orders=fingerprint(orders),
        fills=fingerprint(fills),
        identity=expected,
        available=mills(balance.available_cash) if balance.HasField("available_cash") else None,
        frozen=mills(balance.frozen_cash),
        positions=positions,
        sellable=sellable,
        yesterday=yesterday,
        working=frozen_positions or any(o.status not in (4, 6, 7) for o in orders),
    )


def _check_recovery(pending, seeds, new_members, plan):
    if any(name not in seeds for row in pending for name, _ in json.loads(row["original"])):
        raise ValueError("请使用含原委托成员的策略组恢复未结委托")
    if new_members or plan:
        raise ValueError("未结委托核对期间不能增加成员或接管持仓")


def preview(root, client, expected, generation, seeds, clock=time, *, inventory=None):
    path = allocation_file(root, expected)
    observation = snapshot(client, expected, generation, clock)
    with closing(
        open_book(path if path.exists() else ":memory:", client, expected, generation)
    ) as allocation:
        result = allocation.preview(seeds, observation["available"])
        plan = allocation.inventory(observation, seeds, inventory) if inventory else {}
        pending = allocation.pending()
        if pending:
            _check_recovery(pending, seeds, result["new"], plan)
        elif "baseline" not in plan:
            allocation.reconcile(observation)
        elif inventory.get("quantities"):
            opening_marks(client, plan, observation["day"], int(clock() * 1000))
        result.update(plan)
        return result


def opening_marks(client, plan, day, stamp):
    from qmt.proxy.v1 import market_pb2 as api

    symbols = {r["symbol"] for r in plan["holdings"] if r["remaining"] < r["quantity"]}
    if not symbols:
        return {}
    request = api.GetSnapshotRequest(
        instruments=[{"stock_code": s} for s in sorted(symbols)]
    )
    response = client.market.GetSnapshot(request, timeout=min(client.timeout, 2.5))
    marks = {}
    for tick in response.ticks:
        symbol = tick.instrument.stock_code
        if (
            symbol in marks
            or tick.trading_day != day
            or not 0 < tick.time_ms <= stamp + 2000
            or not tick.last > 0
        ):
            raise ValueError("接管快照时间或价格无效")
        marks[symbol] = mills(tick.last)
    if response.unavailable or marks.keys() != symbols:
        raise ValueError("缺少接管证券原价快照")
    return marks


class PaperChannel:
    def __init__(self, launch, sdk, seeds, clock=time):
        self.launch, self.sdk, self.clock = launch, sdk, clock
        self.expected = launch.expected
        path = allocation_file(launch.root.parent, self.expected)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.binding = self.expected["binding_id"]
        self.lock = RLock()
        self.ready = 0
        self.trade_status = ("unverified", None)
        self.next_poll = 0
        self.group = open_book(path, sdk, self.expected, launch.generation)
        try:
            obs = self.observe()
            inventory = getattr(launch, "inventory", None)
            baseline = getattr(launch, "opening_baseline", None)
            plan = self.group.inventory(obs, seeds, inventory) if inventory else {}
            if baseline != plan.get("baseline"):
                raise ValueError("建账条件已变化，请重新预览")
            pending = self.group.pending()
            if pending:
                _check_recovery(pending, seeds, self.group.preview(seeds, obs["available"])["new"], plan)
                # 已有账本不能经过首次建账的无冻结校验。只启动恢复，未核对前禁写。
                self.state()
                return
            cursor = self.replay(bootstrap=bool(plan))
            stamp = int(self.clock() * 1000)
            marks = opening_marks(sdk, plan, obs["day"], stamp) if plan else {}
            self.group.start(
                seeds,
                self.observe,
                inventory=inventory,
                baseline=baseline,
                cursor=cursor,
                stamp=stamp,
                marks=marks,
            )
            self.poll()
        except BaseException:
            self.group.close()
            raise

    def close(self):
        self.group.close()

    def observe(self):
        self.launch.check(self.sdk)
        return snapshot(self.sdk, self.expected, self.launch.generation, self.clock)

    def replay(self, *, bootstrap=False):
        from qmt.proxy.v1 import reports_pb2 as reports

        account = self.group.account()
        cursor = account["cursor"] if account else None
        start = dict(after_cursor=cursor) if cursor else dict(initial=1)
        stream = self.sdk.reports.WatchTradeReports(
            reports.WatchTradeReportsRequest(
                binding_id=self.binding, expected=self.expected, **start
            ),
            timeout=min(self.sdk.timeout, 3),
        )
        try:
            for frame in stream:
                if frame.HasField("heartbeat"):
                    self.proxy_ms = frame.heartbeat.proxy_time_ms
                    return cursor
                event = frame.event
                if bootstrap:
                    # 首次建账前的回报已体现在完整账户基线中，不产生策略成交。
                    if account or not event.cursor or not event.WhichOneof("report"):
                        raise ValueError("无法确认期初回报游标")
                    cursor = event.cursor
                    continue
                command = event.command_id
                if not self.group.db.execute(
                    "SELECT 1 FROM plans WHERE command=?", (command,)
                ).fetchone():
                    raise ValueError("发现未归属的委托，请核对仿真账户")
                if event.HasField("fill"):
                    fill = event.fill
                    self.group.apply(
                        command,
                        event.trading_day,
                        fill.instrument.stock_code,
                        fill.side,
                        execution=fill.execution_id,
                        quantity=fill.quantity,
                        price=mills(fill.price),
                        cursor=event.cursor,
                        executed_ms=fill.executed_at_ms or event.source_time_ms,
                    )
                elif event.HasField("order") and event.order.status in (4, 6, 7):
                    order = event.order
                    self.group.apply(
                        command,
                        event.trading_day,
                        order.instrument.stock_code,
                        order.side,
                        terminal=order.filled_quantity,
                        cursor=event.cursor,
                    )
                elif event.HasField("order") and event.order.status in (2, 3):
                    self.group.accepted(command, event.trading_day, event.order, event.cursor)
                elif event.HasField("rejection"):
                    raise ValueError("仿真委托遭拒，请核对命令结果")
            raise ValueError("未取得回报追平心跳")
        finally:
            stream.cancel()

    def _reconciled(self, restriction):
        self.trade_status = ("reduce_only", restriction) if restriction else ("ready", None)

    def _pause(self, reason):
        self.ready = 0
        self.trade_status = ("paused", reason)

    def _key(self, command):
        from qmt.proxy.v1 import orders_pb2 as orders
        return orders.CommandKey(expected=self.expected, binding_id=self.binding, command_id=command)

    def _lookup(self, command):
        import grpc
        key = self._key(command)
        try:
            receipt = self.sdk.orders.GetCommand(key, timeout=min(self.sdk.timeout, 3))
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.NOT_FOUND:
                return None
            raise
        if receipt.key != key:
            raise ValueError("命令收据与当前账户不符")
        return receipt

    def _recover(self, plan, allow_cancel):
        from qmt.proxy.v1 import orders_pb2 as orders

        command = plan["command"]
        record = self.group.db.execute("SELECT * FROM dispatch WHERE command=?", (command,)).fetchone()
        if plan["terminal"] is not None:
            return  # 等待剩余逐笔成交
        if record and record["owner"] != self.sdk.identity:
            return
        if not record or not record["broker"]:
            if record and not record["attempted"]:
                not_called = True
            else:
                receipt = self._lookup(command)
                # 先读 Proxy 追平心跳，再查原命令。派发事务在持锁时重新检查截止时间。
                not_called = (receipt.phase == orders.COMMAND_PHASE_NOT_CALLED if receipt is not None
                              else record and self.proxy_ms >= record["expires"] + 2000)
            if not_called and not plan["gross"]:
                self.group.apply(command, plan["day"], plan["symbol"], plan["side"], terminal=0)
            return
        if not allow_cancel or not self.launch.enabled or self.proxy_ms < record["accepted"] + 30000:
            return
        cancel_id = record["cancel_id"]
        if cancel_id:
            receipt = self._lookup(cancel_id)
            if receipt is not None and receipt.phase != orders.COMMAND_PHASE_NOT_CALLED:
                return
            if self.proxy_ms < record["cancel_expires"] + 2000:
                return
        self.launch.check(self.sdk)
        cancel_id = str(uuid4())
        expires = self.proxy_ms + 10000
        with self.group.transaction():
            self.group.db.execute("UPDATE dispatch SET cancel_id=?,cancel_expires=? WHERE command=?",
                                  (cancel_id, expires, command))
        self.sdk.orders.CancelOrder(orders.CancelOrderRequest(
            key=self._key(cancel_id), original_command_id=command,
            broker_order_id=record["broker"], expires_at_ms=expires), timeout=min(self.sdk.timeout, 3))
        # 撤单收据不能证明原单终结。只由成交和委托回报释放预留。
        self.replay()

    def poll(self, *, allow_cancel=True):
        try:
            self.replay()
            for plan in self.group.pending():
                self._pause("pending_order")
                self.launch.check(self.sdk)
                self._recover(plan, allow_cancel)
            if self.group.pending():
                self._pause("pending_order")
                return
            obs = self.observe()
            restriction = self.group.reconcile(obs, allow_reduce_only=True)
            self.ready = obs["day"]
            self._reconciled(restriction)
            return obs
        except Exception:
            self._pause("pending_order" if self.group.pending() else "reconciliation_failed")
            raise
        finally:
            self.next_poll = monotonic() + 2

    def state(self):
        with self.lock:
            if monotonic() >= self.next_poll:
                try:
                    self.poll()
                except Exception as exc:
                    print("分账通道暂停", type(exc).__name__, flush=True)
            return self.ready

    def drain(self):
        with self.lock:
            try:
                self.poll(allow_cancel=False)
                return not self.group.pending()
            except Exception:
                return False

    def submit(self, decision, symbol, day, price, targets):
        from qmt.proxy.v1 import orders_pb2 as orders

        with self.lock:
            if self.ready != day or not self.launch.enabled or self.group.pending():
                return
            # 心跳的上一次读数可能早于订单或回报变化。每笔都刷新证据。
            observation = self.poll()
            if self.ready != day or observation is None:
                return
            now = datetime.fromtimestamp(self.proxy_ms / 1000, timezone(timedelta(hours=8)))
            if not continuous(now) or int(now.strftime("%Y%m%d")) != day:
                return
            expires = self.proxy_ms + 5000
            order = self.group.prepare(
                decision, symbol, day, price, targets, lambda: observation,
                dispatch=(self.sdk.identity, expires),
            )
            if order is None:
                return
            command = order["command_id"]
            key = self._key(command)
            request = orders.PlaceLimitOrderRequest(
                key=key,
                client_order_id=command,
                instrument={"stock_code": symbol},
                quantity=order["quantity"],
                side=order["side"],
                limit_price=format(Decimal(price) / 1000, "f"),
                expires_at_ms=expires,
            )
            try:
                self.launch.check(self.sdk)
            except Exception:
                self.group.apply(command, day, symbol, order["side"], terminal=0)
                self._pause("reconciliation_failed")
                raise
            with self.group.transaction():
                self.group.db.execute("UPDATE dispatch SET attempted=1 WHERE command=?", (command,))
            try:
                receipt = self.sdk.orders.PlaceLimitOrder(
                    request, timeout=min(self.sdk.timeout, 3)
                )
            except Exception:
                try:
                    receipt = self.sdk.orders.GetCommand(
                        key, timeout=min(self.sdk.timeout, 3)
                    )
                except Exception:
                    self._pause("pending_order")
                    raise
            if receipt.key != key:
                self._pause("pending_order")
                raise ValueError("命令收据与当前账户不符")
            if receipt.phase == orders.COMMAND_PHASE_NOT_CALLED:
                self.group.apply(command, day, symbol, order["side"], terminal=0)
            elif receipt.phase != orders.COMMAND_PHASE_SDK_RETURNED:
                self._pause("pending_order")
                raise ValueError("命令结果待核对，禁止补发")
            self.next_poll = 0


class DualBatch:
    """同标的、同周期的 Dual Thrust 成员在同一根已闭合 K 线上提交一次。"""

    def __init__(self, channel, names, code, heartbeat):
        self.channel, self.names = channel, names
        exchange, _, number = code.split(".")
        self.symbol = number + (".SH" if exchange == "SSE" else ".SZ")
        self.heartbeat = heartbeat
        self.bar = None
        self.signals = {}

    def _skip(self, reason):
        print("分账策略跳过", reason, flush=True)
        self.heartbeat.decision("skipped")

    def signal(self, name, day, bar, price, enter, exit_long, lot, *, label=None):
        with self.channel.lock:
            if self.bar != (day, bar):
                self.bar, self.signals = (day, bar), {}
            self.signals[name] = (enter, exit_long, price, lot, label)
            if len(self.signals) != len(self.names):
                return
            signals, self.signals = self.signals, {}
            if not self.heartbeat.allow_write() or self.channel.group.pending():
                return
            labels = {v[4] for v in signals.values() if v[4] is not None}
            if len(labels) > 1:
                self._skip("成员 K 线时间不一致")
                return
            group = self.channel.group
            books = group.books()
            targets, directions = {}, set()
            quotes = [v[2] for v in signals.values() if v[2] is not None]
            if not quotes:
                return
            price = mills(quotes[-1])
            for member in self.names:
                buy, sell, _, unit, _ = signals[member]
                book = books[member]
                current = book.position(self.symbol, day, self.symbol in group.t0)
                if not current["quantity"] and buy:
                    side, qty = 1, unit
                elif sell and current["sellable_quantity"]:
                    side, qty = 2, current["sellable_quantity"]
                else:
                    continue
                fee = group.fee(price * (qty if side == 1 else 1), self.symbol, side)
                if AccountLedger.reserve(side, price, qty, fee) > book.cash:
                    self._skip(f"{member} 资金不足")
                    continue
                directions.add(side)
                targets[member] = qty if side == 1 else current["quantity"] - qty
            if len(directions) > 1:
                self._skip(f"{self.symbol} 成员买卖方向冲突")
                return
            if targets:
                self.channel.submit(
                    encode([self.names, day, next(iter(labels), bar), self.symbol]),
                    self.symbol, day, price, targets,
                )
