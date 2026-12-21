"""受管 CTA 分账。实盘按柜台逐笔费用记账，仿真按本地撮合规则计费。"""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
import json
from hashlib import sha256
from threading import RLock
from time import monotonic, time
from uuid import uuid4

from account_ledger import continuous, cumulative_fee, sell_fee_reserve
from account_allocation import Allocation, encode, mills
from runtime_paths import allocation_file, ledger_identity
from proxy.paper_config import settings, is_etf, validate_rules


def live_fee_rules(raw):
    # 实盘费率由对应账户部署提供，不继承仿真默认费率或 T+0 名单。
    if not isinstance(raw, dict) or set(raw) != {
        "minimum_fee", "commission_bps", "sell_tax_bps", "t0_etfs"
    }:
        raise ValueError("实盘分账须完整配置 live_allocation_rules")
    return validate_rules(raw)


def open_book(path, client, expected, generation, *, live_rules=None):
    from qmt.proxy.v1 import reference_pb2 as ref

    info = client.reference.GetRuntimeInfo(
        ref.RuntimeInfoRequest(), timeout=min(client.timeout, 2.5)
    )
    account = info.account
    if (
        info.process_generation != generation
        or info.source_id != expected["source_id"]
        or not account.route_committed
        or any(
            getattr(account, k) != v for k, v in expected.items() if k != "source_id"
        )
    ):
        raise ValueError("未核实分账账户或路由")
    if account.active_trade_route == "qmt_counter":
        if account.account_environment != "live" or account.HasField("paper_rules"):
            raise ValueError("实盘分账账户环境不符")
        from qmt.proxy.v1 import reports_pb2
        if "actual_fee" not in reports_pb2.Fill.DESCRIPTOR.fields_by_name:
            raise ValueError("实盘分账须更新成交费用协议")
        rules = live_fee_rules(live_rules)
    else:
        if not account.HasField("paper_rules"):
            raise ValueError("未核实本地仿真费率和可卖规则，请更新 Proxy")
        raw = account.paper_rules
        rules = settings(dict(commission_bps=raw.commission_bps, minimum_fee=raw.minimum_fee,
                              sell_tax_bps=raw.sell_tax_bps, t0_etfs=list(raw.t0_etfs)))

    def fees(gross, symbol, side):
        return cumulative_fee(gross, rules, taxable=side == 2 and not is_etf(symbol))

    def reserve_sale(price, symbol, gross, *, member):
        taxable = not is_etf(symbol)
        if not member:
            return sell_fee_reserve(price, gross, fees(gross, symbol, 2), rules, taxable=taxable)
        # 成员的首笔成交可能从合单的任意累计额开始。按分向上估算每项费用的增量。
        minimum = int(Decimal(rules["minimum_fee"]) * 1000) if not gross else 0
        commission = Decimal(rules["commission_bps"])
        tax = Decimal(rules["sell_tax_bps"]) if taxable else Decimal(0)

        def upper_fee(proceeds, rate):
            return int((proceeds * rate / 100000).to_integral_value(rounding=ROUND_CEILING)) * 10

        return max(0, *(max(minimum, upper_fee(proceeds, commission))
                        + upper_fee(proceeds, tax) - proceeds for proceeds in range(price, price + 25)))

    return Allocation(path, ledger_identity(expected), fees, rules["t0_etfs"], threaded=True,
                      sell_reserve=reserve_sale)


class FeePending(ValueError):
    """有成交但缺少本笔实际费用，保留游标待下次核对。"""


def _account_reader(client, expected, generation, clock, day=None):
    from qmt.proxy.v1 import accounts_pb2 as api

    binding = expected["binding_id"]
    ledger_identity(expected)
    paper = expected["active_trade_route"] == "local_paper"
    options = dict(timeout=min(client.timeout, 2.5))
    if paper:
        options["metadata"] = (("x-qmt-paper-only", "1"),)
    balance = None
    if day is None:
        balance = client.accounts.GetAccount(api.AccountRequest(binding_id=binding), **options)
        day = balance.observation.trading_day

    def validate(obs):
        if (
            not day
            or obs.trading_day != day
            or obs.process_generation != generation
            or obs.account_environment != ("simulation" if paper else "live")
            or any(getattr(obs, k) != v for k, v in expected.items())
            or not -2000 <= clock() * 1000 - obs.observed_at_ms <= 10000
        ):
            raise ValueError("分账账户身份或观测时间不符")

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

    if balance is not None:
        validate(balance.observation)
    return balance, pages


def snapshot(client, expected, generation, clock=time):
    balance, pages = _account_reader(client, expected, generation, clock)
    day = balance.observation.trading_day
    paper = expected["active_trade_route"] == "local_paper"
    if not balance.HasField("frozen_cash"):
        raise ValueError("分账账户冻结资金未知")

    positions, sellable, yesterday = {}, {}, {}
    frozen_positions = False
    for row in pages(client.accounts.ListPositions, "positions"):
        symbol = row.instrument.stock_code
        if (
            not symbol
            or symbol in positions
            or not row.HasField("frozen_quantity")
            or row.frozen_quantity > row.quantity
            or (paper and (not row.HasField("yesterday_quantity") or row.yesterday_quantity > row.quantity))
            or not row.HasField("sellable_quantity")
            or row.sellable_quantity > row.quantity
        ):
            raise ValueError("持仓观测不完整")
        frozen_positions |= bool(row.frozen_quantity)
        yesterday[symbol] = row.yesterday_quantity if paper else row.sellable_quantity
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
    if clock() * 1000 - balance.observation.observed_at_ms > 10000:
        raise ValueError("分账账户观测已过期")
    return dict(
        day=day,
        orders=fingerprint(orders),
        order_rows=[dict(broker_order_id=o.broker_order_id, symbol=o.instrument.stock_code,
                         side=o.side, ordered_quantity=o.ordered_quantity,
                         filled_quantity=o.filled_quantity, status=o.status) for o in orders],
        fills=fingerprint(fills),
        identity=expected,
        available=mills(balance.available_cash) if balance.HasField("available_cash") else None,
        frozen=mills(balance.frozen_cash),
        positions=positions,
        sellable=sellable,
        yesterday=yesterday,
        working=frozen_positions or any(o.status not in (4, 6, 7) for o in orders),
    )


def _check_recovery(pending, seeds, new_members, plan, *, account, expected_epoch):
    epoch = account["route_epoch"] if account else None
    if type(epoch) is not int or epoch <= 0:
        raise ValueError("无法核实未结委托的路由代次，请人工核对账本")
    if epoch != expected_epoch:
        raise ValueError("存在跨路由切换的未结委托，请人工核对账本")
    if any(name not in seeds for row in pending for name, _ in json.loads(row["original"])):
        raise ValueError("请使用含原委托成员的策略组恢复未结委托")
    if new_members or plan:
        raise ValueError("未结委托核对期间不能增加成员或接管持仓")


def preview(root, client, expected, generation, seeds, clock=time, *, inventory=None, live_rules=None):
    path = allocation_file(root, expected)
    observation = snapshot(client, expected, generation, clock)
    with closing(
        open_book(path if path.exists() else ":memory:", client, expected, generation, live_rules=live_rules)
    ) as allocation:
        result = allocation.preview(seeds, observation["available"])
        plan = allocation.inventory(observation, seeds, inventory) if inventory else {}
        pending = allocation.pending()
        account = allocation.account()
        if pending:
            _check_recovery(pending, seeds, result["new"], plan,
                            account=account, expected_epoch=expected["route_epoch"])
        elif "baseline" not in plan:
            restriction = allocation.reconcile(
                observation, allow_reduce_only=allocation.can_resume(result, expected["route_epoch"])
            )
            if restriction:
                result["restriction"] = restriction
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
        self.retry_reason = None
        self.next_poll = 0
        self.group = open_book(path, sdk, self.expected, launch.generation,
                               live_rules=getattr(launch, "live_rules", None))
        try:
            obs = self.observe()
            inventory = getattr(launch, "inventory", None)
            baseline = getattr(launch, "opening_baseline", None)
            if isinstance(inventory, dict) and baseline is None and not self.group.account():
                if inventory.get("baseline"):
                    baseline = inventory["baseline"]
                else:
                    from account_allocation import encode as _alloc_encode
                    from hashlib import sha256 as _alloc_sha256
                    import re as _alloc_re

                    _universe = {
                        code.split(".")[2] + {"SSE": ".SH", "SZSE": ".SZ"}[code.split(".")[0]]
                        for code in inventory.get("instruments", ())
                        if isinstance(code, str) and _alloc_re.fullmatch(r"(SSE|SZSE)\.(ETF|STK)\.[0-9]{6}", code)
                    }
                    if _universe:
                        live_baseline = _alloc_sha256(
                            _alloc_encode([obs, list(seeds), sorted(_universe)]).encode()
                        ).hexdigest()
                        inventory = dict(inventory, baseline=live_baseline)
                        baseline = live_baseline
            plan = self.group.inventory(obs, seeds, inventory) if inventory else {}
            if baseline is not None and baseline != plan.get("baseline"):
                raise ValueError("建账条件已变化，请重新预览")
            pending = self.group.pending()
            account = self.group.account()
            epoch = self.expected.get("route_epoch")
            if pending:
                _check_recovery(
                    pending,
                    seeds,
                    self.group.preview(seeds, obs["available"])["new"],
                    plan,
                    account=account,
                    expected_epoch=epoch,
                )
                # 已有账本不能经过首次建账的无冻结校验。只启动恢复，未核对前禁写。
                self.state()
                return
            opening = account is None
            epoch_changed = bool(account and account["route_epoch"] != epoch)
            if opening and (obs["working"] or obs["frozen"]):
                raise ValueError("存在未结委托或冻结")
            if epoch_changed:
                self.group.reconcile(obs)
            cursor = self.replay(bootstrap=opening or epoch_changed)
            stamp = int(self.clock() * 1000)
            marks = opening_marks(sdk, plan, obs["day"], stamp) if plan else {}
            baseline_state = (
                obs["day"], obs["available"], obs["frozen"], obs["working"],
                obs["positions"], obs["sellable"], obs["orders"], obs["fills"],
            )

            def verified_observe():
                after = self.observe()
                if (opening or epoch_changed) and (
                    after["day"], after["available"], after["frozen"], after["working"],
                    after["positions"], after["sellable"], after["orders"], after["fills"],
                ) != baseline_state:
                    raise ValueError("建账或切换路由核对期间账户发生变化，请重新启动")
                return after

            self.group.start(
                seeds,
                verified_observe,
                inventory=inventory,
                baseline=baseline,
                cursor=cursor,
                reset_cursor=opening or epoch_changed,
                route_epoch=epoch,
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

    def _actual_fee(self, event, cache):
        if not self.group.live:
            return None
        fill = event.fill
        # 零值可能只是未结算的默认值，逐笔查询也为零时没有最终金额证据。
        if not fill.HasField("actual_fee") or Decimal(fill.actual_fee) == 0:
            day = event.trading_day
            if day not in cache:
                _, pages = _account_reader(self.sdk, self.expected, self.launch.generation, self.clock, day)
                index = {}
                for row in pages(self.sdk.accounts.ListFills, "fills"):
                    key = row.instrument.stock_code, row.execution_id
                    index[key] = None if key in index else row
                cache[day] = index
            row = cache[day].get((fill.instrument.stock_code, fill.execution_id))
            if row is None or not row.HasField("actual_fee") or Decimal(row.actual_fee) == 0:
                raise FeePending("等待柜台返回逐笔成交费用")
            if (not fill.broker_order_id or row.broker_order_id != fill.broker_order_id
                    or row.side != fill.side or row.quantity != fill.quantity
                    or mills(row.price) != mills(fill.price)):
                raise ValueError("补查成交与回报不符")
            fill = row
        # 账本以厘为最小单位，逐笔四舍五入，拒绝负值与非有限值。
        fee = Decimal(fill.actual_fee)
        if not fee.is_finite() or fee < 0:
            raise ValueError("成交费用无效")
        return mills(fee.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))

    def replay(self, *, bootstrap=False):
        from qmt.proxy.v1 import reports_pb2 as reports

        account = self.group.account()
        cursor = account["cursor"] if account and not bootstrap else None
        start = dict(after_cursor=cursor) if cursor else dict(initial=1)
        stream = self.sdk.reports.WatchTradeReports(
            reports.WatchTradeReportsRequest(
                binding_id=self.binding, expected=self.expected, **start
            ),
            timeout=min(self.sdk.timeout, 3),
        )
        events = []
        try:
            for frame in stream:
                if frame.HasField("heartbeat"):
                    self.proxy_ms = frame.heartbeat.proxy_time_ms
                    break
                event = frame.event
                if bootstrap:
                    # 首次建账或已通过完整基线对账的跨路由恢复，刷新当前事件流游标。
                    if not event.cursor or not event.WhichOneof("report"):
                        raise ValueError("无法确认期初回报游标")
                    cursor = event.cursor
                    continue
                events.append(event)
            else:
                raise ValueError("未取得回报追平心跳")
        finally:
            stream.cancel()

        # 先释放回报流，再按交易日批量补查，避免在流式 RPC 内嵌套分页请求。
        cache = {}
        for event in events:
            if not event.command_id and event.HasField("rejection"):
                # orderError_callback 没有唯一标识。保留原计划及预留，仅推进通知游标。
                with self.group.transaction():
                    self.group.db.execute("UPDATE account SET cursor=?", (event.cursor,))
                    self.group.db.execute("UPDATE dispatch SET attempted=1 WHERE broker IS NULL "
                                          "AND attempted=2 AND command IN (SELECT command FROM plans WHERE closed=0)")
                print("收到无归属拒单通知，等待原委托核实", flush=True)
                continue
            command = event.command_id
            if not self.group.db.execute(
                "SELECT 1 FROM plans WHERE command=?", (command,)
            ).fetchone():
                raise ValueError("发现未归属的委托，请核对分账账户")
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
                    actual_fee=self._actual_fee(event, cache),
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
                # 下单明确被拒才能按零成交结束。撤单失败不能推断原单已撤。
                if event.rejection.operation != reports.Rejection.OPERATION_PLACE:
                    raise ValueError("撤单结果待核对")
                plan = self.group.db.execute(
                    "SELECT symbol,side FROM plans WHERE command=?", (command,)
                ).fetchone()
                self.group.apply(command, event.trading_day, plan["symbol"], plan["side"],
                                 terminal=0, cursor=event.cursor)
        return cursor

    def _reconciled(self, restriction):
        self.retry_reason = None
        self.trade_status = ("reduce_only", restriction) if restriction else ("ready", None)

    def _pause(self, reason):
        self.retry_reason = None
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

    def cancel(self, decision, member, expiry):
        # 撤单不依赖可开新仓状态，但必须绑定已受理的本成员原单。
        with self.lock:
            self.launch.check(self.sdk)
            try:
                self.replay()
            except FeePending:
                # 已受理的剩余挂单仍需可撤，柜台会再次验证原委托和在挂状态。
                self._pause("fee_pending")
            plan = self.group.db.execute("SELECT * FROM plans WHERE decision=?", (decision,)).fetchone()
            if not plan or list(dict(json.loads(plan["original"]))) != [member]:
                raise ValueError("找不到该成员的独立委托")
            if plan["closed"] or plan["terminal"] is not None:
                return
            record = self.group.db.execute("SELECT * FROM dispatch WHERE command=?", (plan["command"],)).fetchone()
            if not record or record["owner"] != self.sdk.identity or not record["broker"]:
                raise ValueError("等待原委托受理后再撤单")
            if not self.launch.enabled or expiry <= max(self.proxy_ms, int(self.clock() * 1000)):
                raise ValueError("撤单未授权或已过期")
            if not record["cancel_id"] and record["cancel_signal_expiry"] != expiry:
                self._cancel(plan["command"], record, min(self.proxy_ms + 5000, expiry), signal_expiry=expiry)

    def _clear_unsent_cancel(self, cancel_id, receipt, expires):
        """只依据同一撤单命令的未派发证据解锁，不改变原委托及预留。"""
        from qmt.proxy.v1 import orders_pb2 as orders

        if receipt is None:
            if expires is None or self.proxy_ms < expires + 2000:
                return False
        elif receipt.phase != orders.COMMAND_PHASE_NOT_CALLED and not (
            receipt.phase == orders.COMMAND_PHASE_SDK_RETURNED
            and receipt.HasField("cancel_signal_sent") and not receipt.cancel_signal_sent
        ):
            return False
        with self.group.transaction():
            self.group.db.execute("UPDATE dispatch SET cancel_id=NULL,cancel_expires=NULL WHERE cancel_id=?",
                                  (cancel_id,))
        return True

    def _recover(self, plan, allow_cancel):
        from qmt.proxy.v1 import orders_pb2 as orders

        command = plan["command"]
        record = self.group.db.execute("SELECT * FROM dispatch WHERE command=?", (command,)).fetchone()
        if plan["terminal"] is not None:
            return  # 等待剩余逐笔成交
        if record and record["owner"] != self.sdk.identity:
            return
        if record and not record["broker"] and record["attempted"] == 2:
            return  # 已有 SDK 收据，等待委托号。命令查询不能推翻已有派发证据。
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
        # 实盘也核对已登记的撤单，但仅仿真允许自动发起下一次。
        cancel_id = record["cancel_id"]
        if cancel_id and not self._clear_unsent_cancel(cancel_id, self._lookup(cancel_id), record["cancel_expires"]):
            return
        if not allow_cancel or not self.launch.enabled or self.proxy_ms < record["accepted"] + 30000:
            return
        self.launch.check(self.sdk)
        self._cancel(command, record, self.proxy_ms + 10000)

    def _cancel(self, command, record, expires, *, signal_expiry=None):
        from qmt.proxy.v1 import orders_pb2 as orders

        cancel_id = str(uuid4())
        key = self._key(cancel_id)
        request = orders.CancelOrderRequest(key=key, original_command_id=command,
                                            broker_order_id=record["broker"], expires_at_ms=expires)
        with self.group.transaction():
            self.group.db.execute("UPDATE dispatch SET cancel_id=?,cancel_expires=?,"
                                  "cancel_signal_expiry=COALESCE(?,cancel_signal_expiry) WHERE command=?",
                                  (cancel_id, expires, signal_expiry, command))
        receipt = self.sdk.orders.CancelOrder(request, timeout=min(self.sdk.timeout, 3))
        if receipt.key != key:
            raise RuntimeError("撤单收据身份不符，请核对")
        if self._clear_unsent_cancel(cancel_id, receipt, expires):
            raise ValueError("撤单信号未发送，原委托仍需核对")
        # 撤单收据不能证明原单终结。只由成交和委托回报释放预留。
        if self.trade_status != ("paused", "fee_pending"):
            self.replay()

    def poll(self, *, allow_cancel=True):
        try:
            self.replay()
            plans = self.group.pending()
            if plans:
                self.launch.check(self.sdk)
                for plan in plans:
                    self._recover(plan, allow_cancel and self.expected["active_trade_route"] == "local_paper")
            for attempt in range(2):
                if attempt:
                    self.replay()
                if any(not p["broker"] and p["attempted"] != 2 for p in self.group.pending()):
                    self._pause("pending_order")
                    return
                obs = self.observe()
                try:
                    restriction = self.group.reconcile(obs, allow_reduce_only=True)
                    break
                except ValueError:
                    # 账户投影可能先于本轮回报流到达。只追平一次，再用新快照核对。
                    if attempt or not self.group.pending():
                        raise
            self.ready = obs["day"]
            self._reconciled(restriction)
            return obs
        except FeePending:
            self._pause("fee_pending")
            # 已受理的余单可以在等费时撤销，核对撤单结果也无需等待费用。
            for row in self.group.db.execute(
                "SELECT cancel_id,cancel_expires FROM dispatch JOIN plans USING(command) "
                "WHERE closed=0 AND owner=? AND cancel_id IS NOT NULL", (self.sdk.identity,)
            ).fetchall():
                self.launch.check(self.sdk)
                self._clear_unsent_cancel(row["cancel_id"], self._lookup(row["cancel_id"]), row["cancel_expires"])
            raise
        except Exception as exc:
            import grpc

            self._pause("pending_order" if self.group.pending() else "reconciliation_failed")
            # 只重试明确的瞬时通信故障，不把账户数据异常或权限拒绝当作网络抖动。
            if isinstance(exc, (TimeoutError, ConnectionError)):
                self.retry_reason = type(exc).__name__
            elif isinstance(exc, grpc.RpcError) and exc.code() in (
                grpc.StatusCode.DEADLINE_EXCEEDED, grpc.StatusCode.UNAVAILABLE
            ):
                self.retry_reason = exc.code().name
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

    def flush_pending(self):
        """闭合 K 线触发决策且仍有未结委托时，绕过轮询节流强制追平一次回报。"""
        with self.lock:
            if self.group.pending():
                self.next_poll = 0
                return self.state()
            return self.ready

    def drain(self):
        with self.lock:
            try:
                self.poll(allow_cancel=False)
                return not self.group.pending()
            except Exception:
                return False

    def submit(
        self,
        decision,
        symbol,
        day,
        price,
        targets,
        *,
        lot=100,
        extra_reserve=0,
        partial_buy=True,
        on_skip=None,
        exact=False,
        relative=False,
        expires_ms=None,
    ):
        from qmt.proxy.v1 import orders_pb2 as orders

        with self.lock:
            if self.ready != day or not self.launch.enabled:
                return None
            # 心跳的上一次读数可能早于订单或回报变化。每笔都刷新证据。
            observation = self.poll()
            if self.ready != day or observation is None:
                return None
            now = datetime.fromtimestamp(self.proxy_ms / 1000, timezone(timedelta(hours=8)))
            if not continuous(now) or int(now.strftime("%Y%m%d")) != day:
                return None
            request = encode([symbol, day, price, targets])
            prior = self.group.db.execute(
                "SELECT request FROM plans WHERE decision=?", (decision,)
            ).fetchone()
            if prior:
                if request != prior["request"]:
                    raise ValueError("同一决策内容冲突")
                return True
            raw_targets = targets
            if relative:
                # 刷新期间可能收到上一笔成交。按最新持仓换算本次指定增量，避免少买或反向卖出。
                books = self.group.books()
                targets = {name: books[name].position(symbol, day, symbol in self.group.t0)["quantity"] + delta
                           for name, delta in raw_targets.items()}
            adjusted, skipped = self.group.executable_targets(
                symbol,
                day,
                price,
                targets,
                observation,
                lot=lot,
                extra_reserve=extra_reserve,
                partial_buy=partial_buy,
            )
            for target_name, reason in skipped:
                if on_skip is not None:
                    on_skip(f"{target_name} {reason}")
                else:
                    print("分账标的跳过", symbol, target_name, reason, flush=True)
            if exact and adjusted != targets:
                if on_skip is not None and not skipped:
                    on_skip("无法按指定数量申报")
                return False
            if not adjusted:
                return False
            expires = self.proxy_ms + 5000
            if expires_ms is not None:
                expires = min(expires, expires_ms)
                if expires <= max(self.proxy_ms, int(self.clock() * 1000)):
                    return False
            order = self.group.prepare(
                decision, symbol, day, price, adjusted, lambda: observation,
                dispatch=(self.sdk.identity, expires),
                raw_targets=raw_targets,
            )
            if order is None:
                return False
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
            else:
                # 0 未尝试，1 派发结果未知，2 已取得 SDK 返回收据。
                with self.group.transaction():
                    self.group.db.execute("UPDATE dispatch SET attempted=2 WHERE command=?", (command,))
            self.next_poll = 0
            return True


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
            if self.channel.group.has_pending(members=self.names, symbol=self.symbol):
                self.channel.flush_pending()
            if not self.heartbeat.allow_write() or self.channel.group.has_pending(members=self.names, symbol=self.symbol):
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
                if group.cash_reserve(side, price, qty, self.symbol) > book.cash:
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
                    partial_buy=False,
                    on_skip=self._skip,
                )
