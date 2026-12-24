"""L2 透明宿主代理层（ManagedCtaAdapter / ManagedHftAdapter + GuardedContext）。

核心职责（对应 V2 §3.2）：
1. 完整透传官方 wtpy 回调与 Context 接口，保持用户策略代码 100% 纯净；
2. 在线模式：
   - 停机门控与心跳刷新（CTA 串行可重入；HFT 采用 `in_turn + pending_events` FIFO 非阻塞信箱，
     杜绝 `on_tick -> stra_buy -> TradeOwner` 与 `TradeOwner -> on_order` 跨线程死锁，并保证
     `stra_buy` 返回本地登记严格先于回报回调消费）；
   - `enable_execution=False` 仅观察写拦截；
   - `driver.allow_write()` Python 前置写门控；
   - `MainBars` 透明预热自愈（用户未调 `stra_sub_ticks` 时屏蔽内部补订的预热 Tick）；
   - 基于 `commodities.json / stra_get_comminfo` 的多空方向与最小交易单位校验；
   - `paper_allocation` 严格读写子集（总持仓查询 + 无条件单参数多头调仓）及全员预热就绪 +
     同根闭合 K 线全员明确返回合单协调器；
3. 回测模式：
   - 捕获 `ctypes` 回调内未处理异常并在 `run_backtest()` 结束后显式抛出；
   - 零副作用 `ReplayTrace` 被动采样（绝不旁路调用 `CtaMocker::stra_get_bars`）。
"""
from __future__ import annotations

from collections import deque
from math import isfinite
from threading import Lock, RLock
from typing import Callable, Protocol, runtime_checkable


@runtime_checkable
class HostAccountPort(Protocol):
    """策略绑定的宿主权限接口，分账策略由成员端口提供交易操作。"""

    mode: str  # 'online' | 'backtest'

    def execution_enabled(self) -> bool: ...

    def allow_write(self) -> bool: ...


@runtime_checkable
class HostAwareStrategy(Protocol):
    def bind_host(self, host: HostAccountPort) -> None: ...


class UnsupportedAllocationApiError(NotImplementedError, ValueError):
    """分账受管子集之外的读/写调用错误（同时满足 NotImplementedError 与 ValueError）。"""


def strip_exright_suffix(std_code: str) -> str:
    if std_code and std_code[-1] in ('+', '-'):
        return std_code[:-1]
    return std_code


def wt_code_to_qmt_symbol(std_code: str) -> str:
    raw = strip_exright_suffix(std_code)
    parts = raw.split('.')
    if len(parts) == 3 and parts[0] in ('SSE', 'SZSE'):
        suffix = '.SH' if parts[0] == 'SSE' else '.SZ'
        return parts[2] + suffix
    return raw


class AllocationBatchCoordinator:
    """同标的、同主周期多成员（或单成员）分账全员就绪合单协调器。

    严格遵守评审定稿规则：
    1. 组内全部成员完成主周期预热（`main_bars_ready == True`）后才开放合单；
    2. 同一根闭合 K 线 `(trading_day, bar_label)` 仅在全部成员均实际进入 `on_calculate`
       并明确返回当轮结果（调仓目标或保持不变）后提交唯一一次；
    3. 缺少任何成员（未触发回调、窗口校验跳过或异常）则整批跳过，下一根线重新收集。
    """

    def __init__(
        self,
        *,
        channel,
        member_ids: list[str],
        std_code: str,
        lot: int,
        allow_write_fn: Callable[[], bool],
        on_skip_fn: Callable[[str], None] | None = None,
    ):
        if not member_ids or len(set(member_ids)) != len(member_ids):
            raise ValueError('分账合单成员列表为空或存在重复成员编号')
        self.channel = channel
        self.member_ids = list(member_ids)
        self.std_code = strip_exright_suffix(std_code)
        self.symbol = wt_code_to_qmt_symbol(self.std_code)
        self.lot = int(lot)
        self._allow_write = allow_write_fn
        self._on_skip = on_skip_fn
        self._adapters: dict[str, object] = {}
        self._current_slot: tuple[int, int] | None = None
        self._reported: dict[str, dict] = {}
        self._tainted_slot: tuple[int, int] | None = None

    def register_adapter(self, member_id: str, adapter) -> None:
        if member_id not in self.member_ids:
            raise ValueError(f'未知分账成员: {member_id}')
        self._adapters[member_id] = adapter

    def all_members_ready(self) -> bool:
        if len(self._adapters) != len(self.member_ids):
            return False
        return all(getattr(self._adapters[m], 'main_bars_ready', False) for m in self.member_ids)

    def member_total_shares(self, member_id: str) -> int:
        with self.channel.lock:
            books = self.channel.group.books()
            if member_id not in books:
                raise ValueError(f'分账账本中不存在成员 {member_id}')
            book = books[member_id]
            lots = book.positions.get(self.symbol, ())
            return int(sum(item.quantity for item in lots))

    def _skip(self, reason: str) -> None:
        if self._on_skip is not None:
            self._on_skip(reason)

    def report_skipped(self, member_id: str, trading_day: int, wt_time: int, bar_label: int | None) -> None:
        slot = (int(trading_day), int(wt_time))
        with self.channel.lock:
            if self._current_slot != slot:
                self._current_slot = slot
                self._reported = {}
            self._tainted_slot = slot
            self._reported.pop(member_id, None)

    def report_turn(
        self,
        *,
        member_id: str,
        trading_day: int,
        wt_time: int,
        bar_label: int | None,
        price: float | None,
        target_shares: int | None,
    ) -> None:
        from account_allocation import encode, mills

        slot = (int(trading_day), int(wt_time))
        with self.channel.lock:
            if not self.all_members_ready():
                return
            if self._current_slot != slot:
                self._current_slot = slot
                self._reported = {}
            if self._tainted_slot == slot:
                return
            self._reported[member_id] = dict(
                bar_label=bar_label,
                wt_time=wt_time,
                price=price,
                target_shares=target_shares,
            )
            if len(self._reported) != len(self.member_ids):
                return

            batch = self._reported
            self._reported = {}
            # 标记该 slot 已消费，防止同一根 K 线重复触发提交
            self._tainted_slot = slot

            labels = {item['bar_label'] for item in batch.values() if item['bar_label'] is not None}
            if len(labels) > 1:
                self._skip('成员 K 线闭合标签不一致')
                return

            if self.channel.group.has_pending(members=self.member_ids, symbol=self.symbol):
                self.channel.flush_pending()
            if not self._allow_write() or self.channel.group.has_pending(members=self.member_ids, symbol=self.symbol):
                return

            quotes = [
                item['price']
                for item in batch.values()
                if item['price'] is not None and isfinite(item['price']) and item['price'] > 0
            ]
            group = self.channel.group
            books = group.books()
            targets: dict[str, int] = {}
            directions: set[int] = set()

            # 先判断是否真的有成员需要调仓
            desired_changes: list[tuple[str, int, dict]] = []
            for m_id in self.member_ids:
                item = batch[m_id]
                desired = item['target_shares']
                if desired is None:
                    continue
                book = books[m_id]
                current = book.position(self.symbol, trading_day, self.symbol in group.t0)
                cur_qty = int(current['quantity'])
                if desired == cur_qty:
                    continue
                desired_changes.append((m_id, desired, current))

            if not desired_changes:
                return
            if not quotes:
                self._skip(f'{self.symbol} 缺少有效参考价格')
                return
            price_mills = mills(quotes[-1])

            for m_id, desired, current in desired_changes:
                book = books[m_id]
                cur_qty = int(current['quantity'])
                sellable_qty = int(current['sellable_quantity'])
                if desired > cur_qty:
                    buy_qty = desired - cur_qty
                    if buy_qty % self.lot != 0:
                        self._skip(f'{m_id} 买入股数 {buy_qty} 非整手 {self.lot}')
                        continue
                    if group.cash_reserve(1, price_mills, buy_qty, self.symbol) > book.cash:
                        self._skip(f'{m_id} 资金不足')
                        continue
                    directions.add(1)
                    targets[m_id] = desired
                else:
                    wanted_sell = cur_qty - desired
                    exec_sell = min(wanted_sell, sellable_qty)
                    if exec_sell <= 0:
                        continue
                    if group.cash_reserve(2, price_mills, exec_sell, self.symbol) > book.cash:
                        self._skip(f'{m_id} 资金不足以预留卖出费用')
                        continue
                    directions.add(2)
                    targets[m_id] = cur_qty - exec_sell

            if len(directions) > 1:
                self._skip(f'{self.symbol} 成员买卖方向冲突')
                return
            if targets:
                decision_label = next(iter(labels), wt_time)
                self.channel.submit(
                    encode([self.member_ids, trading_day, decision_label, self.symbol]),
                    self.symbol,
                    trading_day,
                    price_mills,
                    targets,
                    lot=self.lot,
                    partial_buy=False,
                    on_skip=self._skip,
                )


class GuardedCtaContext:
    """包装原生 CtaContext，透明执行写拦截、规则保护、分账桥接与零副作用回测轨迹记录。"""

    def __init__(self, adapter, raw_context):
        self._adapter = adapter
        self._managed_account = adapter._allocation is not None or adapter._order_port is not None
        self._raw = raw_context
        # 显式绑定 wtpy.CtaContext.__alias__ 全部官方短名，防止原生策略通过短名穿透 __getattr__ 绕过保护
        self.enter_long = self.stra_enter_long
        self.enter_short = self.stra_enter_short
        self.exit_long = self.stra_exit_long
        self.exit_short = self.stra_exit_short
        self.get_all_position = self.stra_get_all_position
        self.get_bars = self.stra_get_bars
        self.get_detail_cost = self.stra_get_detail_cost
        self.get_detail_entertime = self.stra_get_detail_entertime
        self.get_detail_profit = self.stra_get_detail_profit
        self.get_first_entertime = self.stra_get_first_entrytime
        self.get_fund_data = self.stra_get_fund_data
        self.get_last_entrytag = self.stra_get_last_entrytag
        self.get_last_entrytime = self.stra_get_last_entrytime
        self.get_last_exittime = self.stra_get_last_exittime
        self.get_position = self.stra_get_position
        self.get_position_avgpx = self.stra_get_position_avgpx
        self.get_position_profit = self.stra_get_position_profit
        self.prepare_bars = self.stra_prepare_bars
        self.set_position = self.stra_set_position
        self.sub_ticks = self.stra_sub_ticks

    def __getattr__(self, name: str):
        return getattr(self._raw, name)

    @property
    def indicators(self):
        return self._adapter._ensure_indicators(self._raw)

    def stra_sub_ticks(self, stdCode: str):
        self._adapter._record_user_tick_sub(stdCode)
        return self._raw.stra_sub_ticks(stdCode)

    def stra_prepare_bars(self, stdCode: str, period: str, count: int, isMain: bool = False):
        return self._adapter._handle_prepare_bars(self._raw, stdCode, period, count, isMain)

    def stra_get_bars(self, stdCode: str, period: str, count: int, isMain: bool = False):
        return self._adapter._handle_get_bars(self._raw, stdCode, period, count, isMain)

    def stra_get_position(self, stdCode: str = '', bonlyvalid: bool = False, usertag: str = '') -> float:
        if self._managed_account:
            if bonlyvalid:
                raise UnsupportedAllocationApiError('分账首版仅支持查询成员总持仓，不支持 bonlyvalid=True')
            if usertag:
                raise UnsupportedAllocationApiError('分账不支持按 usertag 标签过滤查询持仓')
            if self._adapter._order_port is not None:
                return float(self._adapter._order_port.position(wt_code_to_qmt_symbol(stdCode))["quantity"])
            target_code = strip_exright_suffix(stdCode) if stdCode else self._adapter._allocation.std_code
            if target_code != self._adapter._allocation.std_code:
                return 0.0
            return float(self._adapter._allocation.member_total_shares(self._adapter.member_id))
        return self._raw.stra_get_position(stdCode, bonlyvalid, usertag)

    def stra_get_detail_cost(self, stdCode: str, usertag: str) -> float:
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持按开仓标签查询持仓成本 stra_get_detail_cost')
        return self._raw.stra_get_detail_cost(stdCode, usertag)

    def stra_get_detail_entertime(self, stdCode: str, usertag: str) -> int:
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持按开仓标签查询开仓时间 stra_get_detail_entertime')
        return self._raw.stra_get_detail_entertime(stdCode, usertag)

    def stra_get_detail_profit(self, stdCode: str, usertag: str, flag: int = 0) -> float:
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持按开仓标签查询盈亏 stra_get_detail_profit')
        return self._raw.stra_get_detail_profit(stdCode, usertag, flag)

    def stra_get_position_avgpx(self, stdCode: str = '') -> float:
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持查询持仓均价 stra_get_position_avgpx')
        return self._raw.stra_get_position_avgpx(stdCode)

    def stra_get_position_profit(self, stdCode: str = '') -> float:
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持查询持仓盈亏 stra_get_position_profit')
        return self._raw.stra_get_position_profit(stdCode)

    def stra_get_all_position(self):
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持全量持仓映射查询 stra_get_all_position')
        return self._raw.stra_get_all_position()

    def stra_get_fund_data(self, flag: int = 0) -> float:
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持原生资金查询 stra_get_fund_data')
        return self._raw.stra_get_fund_data(flag)

    def stra_get_first_entrytime(self, stdCode: str) -> int:
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持 stra_get_first_entrytime')
        return self._raw.stra_get_first_entrytime(stdCode)

    def stra_get_last_entrytime(self, stdCode: str) -> int:
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持 stra_get_last_entrytime')
        return self._raw.stra_get_last_entrytime(stdCode)

    def stra_get_last_exittime(self, stdCode: str) -> int:
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持 stra_get_last_exittime')
        return self._raw.stra_get_last_exittime(stdCode)

    def stra_get_last_enterprice(self, stdCode: str) -> float:
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持 stra_get_last_enterprice')
        return self._raw.stra_get_last_enterprice(stdCode)

    def stra_get_last_entrytag(self, stdCode: str) -> str:
        if self._managed_account:
            raise UnsupportedAllocationApiError('分账不支持 stra_get_last_entrytag')
        return self._raw.stra_get_last_entrytag(stdCode)

    def stra_set_position(
        self,
        stdCode: str,
        qty: float,
        usertag: str = '',
        limitprice: float = 0.0,
        stopprice: float = 0.0,
    ):
        return self._adapter._handle_cta_write(
            self._raw,
            op='set_position',
            std_code=stdCode,
            qty=qty,
            user_tag=usertag,
            limit_price=limitprice,
            stop_price=stopprice,
        )

    def stra_enter_long(
        self,
        stdCode: str,
        qty: float,
        usertag: str = '',
        limitprice: float = 0.0,
        stopprice: float = 0.0,
    ):
        return self._adapter._handle_cta_write(
            self._raw,
            op='enter_long',
            std_code=stdCode,
            qty=qty,
            user_tag=usertag,
            limit_price=limitprice,
            stop_price=stopprice,
        )

    def stra_exit_long(
        self,
        stdCode: str,
        qty: float,
        usertag: str = '',
        limitprice: float = 0.0,
        stopprice: float = 0.0,
    ):
        return self._adapter._handle_cta_write(
            self._raw,
            op='exit_long',
            std_code=stdCode,
            qty=qty,
            user_tag=usertag,
            limit_price=limitprice,
            stop_price=stopprice,
        )

    def stra_enter_short(
        self,
        stdCode: str,
        qty: float,
        usertag: str = '',
        limitprice: float = 0.0,
        stopprice: float = 0.0,
    ):
        return self._adapter._handle_cta_write(
            self._raw,
            op='enter_short',
            std_code=stdCode,
            qty=qty,
            user_tag=usertag,
            limit_price=limitprice,
            stop_price=stopprice,
        )

    def stra_exit_short(
        self,
        stdCode: str,
        qty: float,
        usertag: str = '',
        limitprice: float = 0.0,
        stopprice: float = 0.0,
    ):
        return self._adapter._handle_cta_write(
            self._raw,
            op='exit_short',
            std_code=stdCode,
            qty=qty,
            user_tag=usertag,
            limit_price=limitprice,
            stop_price=stopprice,
        )


class MemberOrderPort:
    """只允许操作绑定成员、标的和单成员委托，策略不接触分账库或共享锁。"""

    def __init__(self, channel, member, instruments, lot, allow_write, allow_cancel):
        from runtime_paths import ledger_digest
        self._channel = channel
        self._member = member
        self._symbols = {wt_code_to_qmt_symbol(code) for code in instruments}
        self._lot = lot
        self._allow_write = allow_write
        self._allow_cancel = allow_cancel
        self.account_id = ledger_digest(channel.expected)

    mode = "online"

    def execution_enabled(self):
        return self._channel.launch.enabled

    def allow_write(self):
        return self._allow_write()

    def view(self, day, marks, *, flush=False):
        channel = self._channel
        with channel.lock:
            if not marks.keys() <= self._symbols:
                raise ValueError("估值标的超出成员范围")
            if flush and channel.group.has_pending(members=[self._member]):
                channel.flush_pending()
            if channel.state() != day or channel.group.has_pending(members=[self._member]):
                return None
            return channel.group.view(self._member, day, marks)

    def fee(self, gross, symbol, side):
        if symbol not in self._symbols:
            raise ValueError("标的超出成员范围")
        return self._channel.group.fee(gross, symbol, side)

    def submit_target(self, key, symbol, day, price, quantity, *, extra_reserve=0):
        if symbol not in self._symbols:
            raise ValueError("标的超出成员范围")
        if self._allow_write():
            return self._channel.submit(self._decision(key), symbol, day, price, {self._member: quantity},
                                        extra_reserve=extra_reserve, lot=self._lot)

    def _decision(self, key):
        return f"order/{self._member}/{key}"

    def position(self, symbol):
        channel = self._channel
        with channel.lock:
            if symbol not in self._symbols or channel.ready <= 0:
                raise ValueError("需指定已绑定的证券且账户已就绪")
            book = channel.group.books()[self._member]
            _, held = channel.group.reserves()
            return book.position(symbol, channel.ready, symbol in channel.group.t0,
                                 held.get((self._member, symbol), 0))

    def available_cash(self):
        with self._channel.lock:
            group = self._channel.group
            frozen, _ = group.reserves()
            return group.books()[self._member].available(frozen.get(self._member, 0))

    def status(self, key):
        channel = self._channel
        with channel.lock:
            status = channel.group.decision_status(self._decision(key), self._member)
            if (status and status["state"] in ("pending", "partial", "reconciling", "unknown")
                    and channel.trade_status == ("paused", "fee_pending")):
                status.update(state="fee_pending", reason="分账等待成交费用，已入账份额见 filled，禁止重发")
            return status

    def cancel(self, key, expiry):
        channel = self._channel
        with channel.lock:
            if not self._allow_cancel():
                raise ValueError("当前禁止撤单")
            channel.cancel(self._decision(key), self._member, expiry)
            return self.status(key)

    def _unavailable(self):
        # 调用方持有通道锁。停机、切日、会话变更优先于之前的对账退避。
        channel = self._channel
        if self._allow_cancel() and channel.trade_status == ("paused", "reconciliation_failed"):
            if channel.retry_reason:
                return dict(state="retrying", reason=f"账户对账暂不可用（{channel.retry_reason}）")
            raise ValueError("账户对账失败，请检查通道日志")
        raise ValueError("交易通道未就绪")

    def place(self, key, symbol, side, qty, price, expiry):
        channel = self._channel
        if symbol not in self._symbols or side not in ("buy", "sell"):
            raise ValueError("标的或方向无效")
        if type(qty) is not int or qty <= 0 or type(price) is not int or price <= 0:
            raise ValueError("份额和限价必须为正整数，价格以厘计")
        allowed = self._allow_write()
        with channel.lock:
            if not allowed:
                return self._unavailable()
            day = channel.ready
            pos = self.position(symbol)
            if side == "sell" and qty > pos["sellable_quantity"]:
                raise ValueError("成员可卖份额不足")
            delta = qty if side == "buy" else -qty
            reasons = []
            try:
                sent = channel.submit(self._decision(key), symbol, day, price, {self._member: delta}, relative=True,
                                      lot=self._lot, partial_buy=False, exact=True,
                                      expires_ms=expiry, on_skip=reasons.append)
            except Exception:
                # 计划一旦落库，只核对原单。无计划时也须确认是可重试的通道故障。
                status = self.status(key)
                if status is not None:
                    return status
                if channel.retry_reason:
                    return self._unavailable()
                raise
            if not sent:
                raise ValueError("; ".join(reasons) or "未提交，请检查交易时段、在途委托和指令有效期")
            return self.status(key)


def build_managed_cta_adapter(
    user_strategy,
    *,
    mode: str,
    observe_only: bool = False,
    heartbeat=None,
    allow_write_fn: Callable[[], bool] | None = None,
    online_bars_fn: Callable | None = None,
    commodity_rules: dict[str, dict] | None = None,
    default_lot: int = 100,
    allocation: AllocationBatchCoordinator | None = None,
    member_id: str | None = None,
    replay_trace=None,
    order_port=None,
    session_config: dict | None = None,
    calendar: dict | None = None,
    align_by_section: bool = False,
):
    """创建继承自当前环境 `wtpy.BaseCtaStrategy` 的透明 CTA 宿主适配器实例。"""
    from wtpy import BaseCtaStrategy

    class _ManagedCtaAdapter(BaseCtaStrategy):
        def __init__(self):
            super().__init__(user_strategy.name())
            self.user_strategy = user_strategy
            self.mode = mode
            self.observe_only = bool(observe_only)
            self.heartbeat = heartbeat
            self._allow_write = allow_write_fn
            self._online_bars_fn = online_bars_fn
            self._commodity_rules = dict(commodity_rules or {})
            self._default_lot = int(default_lot)
            self._allocation = allocation
            self.member_id = member_id or user_strategy.name()
            self._replay = replay_trace
            self._backtest_context = None
            self._order_port = order_port
            self._session_config = session_config
            self._calendar = calendar
            self._align_by_section = bool(align_by_section)
            self._indicators = None
            self._ind_raw_ctx = None
            if order_port is not None:
                user_strategy.bind_host(order_port)

            self._turn_lock = RLock()
            self._user_tick_subs: set[str] = set()
            self._internal_tick_subs: set[str] = set()
            self._main_bars = None
            self.main_bars_ready = online_bars_fn is None
            self.captured_error: BaseException | None = None
            self._turn_bar_label: int | None = None
            self._turn_target_shares: int | None = None
            self._turn_window_failed = False
            self._in_calculate = False

            if self._allocation is not None:
                self._allocation.register_adapter(self.member_id, self)

        def raise_if_failed(self) -> None:
            if self.captured_error is not None:
                raise self.captured_error

        def _wrap_ctx(self, raw_ctx) -> GuardedCtaContext:
            return GuardedCtaContext(self, raw_ctx)

        def _ensure_indicators(self, raw_ctx):
            self._ind_raw_ctx = raw_ctx
            if self._indicators is None:
                from .indicators import IndicatorChain, SessionCloseResolver

                resolver = SessionCloseResolver(
                    self._session_config,
                    calendar=self._calendar,
                    align_by_section=self._align_by_section,
                )

                def _resolve_session_id(key) -> str | None:
                    if self._ind_raw_ctx is None or not self._session_config:
                        return None
                    get_comm = getattr(self._ind_raw_ctx, 'stra_get_comminfo', None)
                    if callable(get_comm):
                        comm = get_comm(key.symbol)
                        sid = getattr(comm, 'session', None) if comm is not None else None
                        if isinstance(sid, str) and sid in self._session_config:
                            return sid
                    return None

                def _on_register_main(key, warmup_bars: int) -> None:
                    if self.mode == 'online' and self._online_bars_fn is not None:
                        if key.period not in ('m1', 'm5', 'd1'):
                            raise ValueError(
                                f'online_bars 仅支持 m1/m5/d1 主周期，收到 {key.period!r}'
                            )
                    if self._ind_raw_ctx is not None:
                        self._handle_prepare_bars(
                            self._ind_raw_ctx,
                            key.wt_code,
                            key.period,
                            warmup_bars,
                            True,
                        )

                def _on_register_series(key, warmup_bars: int, is_main: bool) -> None:
                    if self._ind_raw_ctx is None:
                        return
                    if not is_main:
                        prep = getattr(self._ind_raw_ctx, 'stra_prepare_bars', None)
                        if callable(prep):
                            prep(key.wt_code, key.period, warmup_bars, False)
                    sub_ev = getattr(self._ind_raw_ctx, 'stra_sub_bar_events', None)
                    if callable(sub_ev):
                        # Positional call (wtpy CtaContext parameter has typo 'perriod').
                        sub_ev(key.wt_code, key.period)

                self._indicators = IndicatorChain(
                    resolver=resolver,
                    on_register_main=_on_register_main,
                    on_register_series=_on_register_series,
                    resolve_session_id=_resolve_session_id,
                    dedup_failed_backfill=(self.mode == 'backtest'),
                    verify_qfq_across_sessions=(self.mode == 'online'),
                )
            return self._indicators

        def _internal_get_bars(self, raw_ctx, std_code: str, period: str, bar_cnt: int, is_main: bool):
            """Internal indicator bar read: never records ReplayTrace or mutates _turn_bar_label."""
            if self.mode == 'online' and is_main and self._online_bars_fn is not None:
                try:
                    bars = self._online_bars_fn(raw_ctx, std_code, period, bar_cnt)
                except Exception as exc:
                    self._turn_window_failed = True
                    log_fn = getattr(raw_ctx, 'stra_log_text', None)
                    if callable(log_fn):
                        detail = exc if isinstance(exc, ValueError) else type(exc).__name__
                        log_fn(f'暂停本轮计算，历史数据不完整 {detail}')
                    return None
                if bars is not None and len(bars.closes) and not self.main_bars_ready:
                    self.main_bars_ready = True
                return bars
            self._clear_bar_cache(raw_ctx, std_code, period, bar_cnt)
            return raw_ctx.stra_get_bars(std_code, period, bar_cnt, is_main)

        def close_indicators(self) -> None:
            with self._turn_lock:
                if self._indicators is not None:
                    self._indicators.release()

        def _warmup_indicators_if_ready(self, raw_ctx, *, from_tick: bool = False) -> None:
            if self._indicators is None:
                return
            self._indicators.freeze()
            get_date = getattr(raw_ctx, 'stra_get_date', None)
            get_time = getattr(raw_ctx, 'stra_get_time', None)
            cur_date = int(get_date()) if callable(get_date) else 0
            cur_time = int(get_time()) if callable(get_time) else 0
            if cur_date <= 0:
                return
            if from_tick and cur_time > 0:
                # During an intraday tick, WT stra_get_time() already reports the forming
                # minute's close label (e.g. 0935 at 09:34:30); clamp back 1 minute so
                # unclosed bars are never admitted into warmup.
                hh, mm = cur_time // 100, cur_time % 100
                total_m = hh * 60 + mm - 1
                if total_m >= 0:
                    cur_time = (total_m // 60) * 100 + (total_m % 60)
                else:
                    cur_time = 0
            try:
                for key in self._indicators.series_keys():
                    st = self._indicators._series.get(key)
                    if st is None or st.has_last:
                        continue
                    cutoff = self._indicators._resolver.expected_closed_for_turn(
                        key.period, cur_date, cur_time, session_id=st.session_id
                    )
                    try:
                        bars = self._internal_get_bars(raw_ctx, key.wt_code, key.period, st.warmup_bars, st.is_main)
                    except ValueError:
                        continue
                    if bars is not None:
                        self._indicators.warmup(key, bars, cutoff=cutoff)
            finally:
                # Never leak warmup turn state into subsequent callbacks.
                self._turn_bar_label = None
                self._turn_window_failed = False

        def _on_bar_indicators(self, raw_ctx, std_code: str, period: str, new_bar) -> None:
            if self._indicators is None:
                return
            from .indicators import NonMonotonicBarError, SeriesKey, _coerce_bar_value, extract_bars

            try:
                key = SeriesKey.make(std_code, period)
            except ValueError:
                return
            st = self._indicators._series.get(key)
            if st is None:
                return
            get_date = getattr(raw_ctx, 'stra_get_date', None)
            get_time = getattr(raw_ctx, 'stra_get_time', None)
            cur_date = int(get_date()) if callable(get_date) else 0
            cur_time = int(get_time()) if callable(get_time) else 0
            incoming = _coerce_bar_value(key.period, new_bar)
            cutoff = None
            if cur_date > 0:
                cutoff = self._indicators._resolver.expected_closed_for_turn(
                    key.period, cur_date, cur_time, session_id=st.session_id
                )
                if key.period != 'd1' and self._indicators._resolver._offset_minutes(st.session_id) == 0:
                    close_hhmm = self._indicators._resolver.session_close_hhmm(st.session_id)
                    if cur_time < close_hhmm and incoming.close_time == cur_date * 10000 + close_hhmm:
                        cutoff = incoming.close_time
                        self._forced_close_lift = (cur_date, close_hhmm)
            if not st.has_last and (cutoff is None or incoming.close_time <= cutoff):
                if (
                    self.mode == 'online'
                    and st.is_main
                    and self._online_bars_fn is not None
                    and not self.main_bars_ready
                ):
                    return
                failed = False
                bars = None
                try:
                    bars = self._internal_get_bars(
                        raw_ctx, key.wt_code, key.period, st.warmup_bars, st.is_main
                    )
                except ValueError:
                    bars = None
                finally:
                    failed = self._turn_window_failed
                    self._turn_bar_label = None
                    self._turn_window_failed = False
                if failed:
                    return
                if bars is not None:
                    extracted = extract_bars(key.period, bars)
                    prior = [b for b in extracted if b.close_time < incoming.close_time]
                    if prior:
                        if not st.allow_sparse_bars and len(prior) > 1:
                            for a, b in zip(prior, prior[1:]):
                                if b.close_time <= a.close_time:
                                    raise NonMonotonicBarError(
                                        f'non-monotonic warmup bars in {key}: {a.close_time} >= {b.close_time}'
                                    )
                            want_prior = self._indicators._resolver.expected_slots_between(
                                prior[0].close_time,
                                prior[-1].close_time,
                                key.period,
                                session_id=st.session_id,
                                max_slots=max(len(prior), self._indicators._max_backfill_bars) + 1,
                            )
                            if [b.close_time for b in prior[1:]] != want_prior:
                                return
                        self._indicators.warmup(key, prior, cutoff=cutoff)
            self._indicators.on_bar(std_code, key.period, incoming, cutoff=cutoff)

        def _record_user_tick_sub(self, std_code: str) -> None:
            self._user_tick_subs.add(std_code)
            self._user_tick_subs.add(strip_exright_suffix(std_code))

        def _is_user_tick_subscribed(self, std_code: str) -> bool:
            return std_code in self._user_tick_subs or strip_exright_suffix(std_code) in self._user_tick_subs

        def _resolve_rule(self, raw_ctx, std_code: str) -> tuple[bool, int, bool]:
            raw = strip_exright_suffix(std_code)
            parts = raw.split('.')
            key = f'{parts[0]}.{parts[1]}' if len(parts) >= 2 else raw
            configured = self._commodity_rules.get(key) or self._commodity_rules.get(raw)
            if configured is not None:
                return (
                    bool(configured.get('long_only', False)),
                    int(configured.get('minlots', 1) or 1),
                    bool(configured.get('trade_disabled', False)),
                )
            get_comm = getattr(raw_ctx, 'stra_get_comminfo', None)
            comminfo = get_comm(raw) if callable(get_comm) else None
            is_spot = len(parts) >= 2 and parts[1] in ('STK', 'ETF')
            if comminfo is not None:
                lot = int(getattr(comminfo, 'minlots', 1) or 1)
                return is_spot, lot, False
            return is_spot, (self._default_lot if is_spot else 1), False

        def _validate_write_rules(self, raw_ctx, op: str, std_code: str, qty: float) -> None:
            if not isfinite(qty) or (qty < 0 and op != 'set_position'):
                raise ValueError(f'{std_code} 委托数量无效: {qty}')
            long_only, minlots, trade_disabled = self._resolve_rule(raw_ctx, std_code)
            if trade_disabled:
                raise ValueError(f'{std_code} 品种交易规则禁止交易 (trademode=TM_None)')
            if long_only:
                if op in ('enter_short', 'exit_short') or (op == 'set_position' and qty < 0):
                    raise ValueError(f'{std_code} 品种交易规则不支持做空')
            if qty != 0:
                rounded = round(qty)
                if minlots >= 1 and abs(qty - rounded) > 1e-6:
                    raise ValueError(f'{std_code} 委托数量 {qty} 须为整数')
                if minlots > 1:
                    if op in ('enter_long', 'enter_short') and abs(rounded) % minlots != 0:
                        raise ValueError(f'{std_code} 开仓数量 {rounded} 不符合最小交易单位 {minlots}')
                    if op == 'set_position':
                        cur = self._current_pos(raw_ctx, std_code)
                        cur_rounded = round(cur)
                        delta = rounded - cur_rounded
                        if rounded > cur_rounded and delta % minlots != 0:
                            raise ValueError(f'{std_code} 增仓数量 {delta} 不符合最小交易单位 {minlots}')
                        if rounded < 0 and abs(rounded) > abs(cur_rounded) and abs(delta) % minlots != 0:
                            raise ValueError(f'{std_code} 做空开仓数量 {abs(delta)} 不符合最小交易单位 {minlots}')

        def _current_pos(self, raw_ctx, std_code: str) -> float:
            if self._allocation is not None:
                if self._turn_target_shares is not None:
                    return float(self._turn_target_shares)
                return float(self._allocation.member_total_shares(self.member_id))
            get_pos = getattr(raw_ctx, 'stra_get_position', None)
            return float(get_pos(std_code)) if callable(get_pos) else 0.0

        @staticmethod
        def _clear_bar_cache(raw_ctx, std_code: str, period: str, bar_cnt: int) -> None:
            cache = getattr(raw_ctx, '__bar_cache__', None)
            if isinstance(cache, dict):
                cache.pop(f'{std_code}#{period}#{bar_cnt}', None)
                cache.pop(f'{std_code}#{period}', None)

        def _handle_prepare_bars(self, raw_ctx, std_code: str, period: str, bar_cnt: int, is_main: bool):
            if self.mode == 'online' and is_main and self._online_bars_fn is not None:
                from market_data import MainBars

                self._main_bars = MainBars(std_code, period, bar_cnt, self._online_bars_fn)
                self.main_bars_ready = bool(self._main_bars.prepare(raw_ctx))
                # 仅在首次预热未齐时内部补订 Tick，且保留原始复权后缀避免覆盖 WtEngine::_tick_sub_map 的复权 opt
                if not self.main_bars_ready:
                    sub_fn = getattr(raw_ctx, 'stra_sub_ticks', None)
                    if callable(sub_fn):
                        self._internal_tick_subs.add(std_code)
                        sub_fn(std_code)
                return None
            return raw_ctx.stra_prepare_bars(std_code, period, bar_cnt, is_main)

        def _handle_get_bars(self, raw_ctx, std_code: str, period: str, bar_cnt: int, is_main: bool):
            if self.mode == 'online' and is_main and self._online_bars_fn is not None:
                try:
                    bars = self._online_bars_fn(raw_ctx, std_code, period, bar_cnt)
                except Exception as exc:
                    self._turn_window_failed = True
                    log_fn = getattr(raw_ctx, 'stra_log_text', None)
                    if callable(log_fn):
                        detail = exc if isinstance(exc, ValueError) else type(exc).__name__
                        log_fn(f'暂停本轮计算，历史数据不完整 {detail}')
                    return None
                if bars is not None and len(bars.closes):
                    self._turn_bar_label = int(bars.bartimes[-1])
                    if not self.main_bars_ready:
                        self.main_bars_ready = True
                return bars

            bars = raw_ctx.stra_get_bars(std_code, period, bar_cnt, is_main)
            if bars is not None and len(getattr(bars, 'closes', ())):
                if is_main:
                    if not self.main_bars_ready:
                        self.main_bars_ready = True
                    if hasattr(bars, 'bartimes') and len(bars.bartimes):
                        self._turn_bar_label = int(bars.bartimes[-1])
                # 回测零副作用轨迹采样：只被动记录策略自身已请求的原价 K 线，绝不额外调用 stra_get_bars
                if self.mode == 'backtest' and self._replay is not None and not std_code.endswith(('+', '-')):
                    self._replay.bar(
                        raw_ctx,
                        std_code,
                        int(bars.bartimes[-1]),
                        [float(series[-1]) for series in (bars.opens, bars.highs, bars.lows, bars.closes)],
                    )
            return bars

        def _handle_cta_write(
            self,
            raw_ctx,
            *,
            op: str,
            std_code: str,
            qty: float,
            user_tag: str,
            limit_price: float,
            stop_price: float,
        ):
            if order_port is not None:
                raise UnsupportedAllocationApiError('已绑定委托端口的成员须通过该端口交易')
            if self._allocation is not None and not (self.mode == 'online' and self.observe_only):
                if not self._in_calculate:
                    raise UnsupportedAllocationApiError('分账模式仅允许在 on_calculate 回调内调整仓位')
                if strip_exright_suffix(std_code) != self._allocation.std_code:
                    raise UnsupportedAllocationApiError(
                        f'分账成员仅允许交易已绑定的标的 {self._allocation.std_code}，收到 {std_code}'
                    )
                if op in ('enter_short', 'exit_short'):
                    raise UnsupportedAllocationApiError('分账不支持做空写接口')
                if limit_price != 0.0 or stop_price != 0.0:
                    raise UnsupportedAllocationApiError('分账不支持非零 limitprice 或 stopprice 条件单参数')

            self._validate_write_rules(raw_ctx, op, std_code, qty)

            if self.mode == 'online' and self.observe_only:
                log_fn = getattr(raw_ctx, 'stra_log_text', None)
                if callable(log_fn):
                    log_fn(f'[observe_only] {self.name()} {op} {std_code} qty={qty} tag={user_tag}')
                return None

            if self._allocation is not None:
                cur = (
                    self._turn_target_shares
                    if self._turn_target_shares is not None
                    else int(round(self._current_pos(raw_ctx, std_code)))
                )
                delta = int(round(qty))
                if op == 'set_position':
                    target = delta
                elif op == 'enter_long':
                    target = cur + delta
                elif op == 'exit_long':
                    target = max(0, cur - delta)
                else:
                    raise UnsupportedAllocationApiError(f'不支持的分账写操作: {op}')
                self._turn_target_shares = target
                return None

            if self.mode == 'online' and self._allow_write is not None and not self._allow_write():
                return None

            method = getattr(raw_ctx, f'stra_{op}')
            return method(std_code, qty, user_tag, limit_price, stop_price)

        def _run_backtest_hook(self, method_name: str, raw_ctx, *args):
            if self.captured_error is not None:
                return
            fn = getattr(self.user_strategy, method_name, None)
            if not callable(fn):
                return
            try:
                # 维持 WT 回调上下文的对象身份，策略可能在 on_init 将其绑定到账户适配器。
                if self._backtest_context is None or self._backtest_context._raw is not raw_ctx:
                    self._backtest_context = self._wrap_ctx(raw_ctx)
                fn(self._backtest_context, *args)
            except BaseException as exc:
                self.captured_error = exc

        def _fail_online(self, exc: BaseException, phase: str) -> None:
            self.captured_error = exc
            if self.heartbeat is not None and hasattr(self.heartbeat, 'fail_fast'):
                self.heartbeat.fail_fast(exc, phase)
            else:
                raise exc

        def on_init(self, raw_ctx):
            if self.mode == 'backtest':
                self._ind_raw_ctx = raw_ctx
                self._run_backtest_hook('on_init', raw_ctx)
                if self.captured_error is None and self._indicators is not None:
                    try:
                        self._indicators.freeze()
                    except BaseException as exc:
                        self.captured_error = exc
                return

            def _do_init():
                self._ind_raw_ctx = raw_ctx
                fn = getattr(self.user_strategy, 'on_init', None)
                if callable(fn):
                    fn(self._wrap_ctx(raw_ctx))
                # 若策略未调用 stra_prepare_bars(..., isMain=True) 注册主周期预热器，则视为不依赖 MainBars 门控
                if self._main_bars is None:
                    self.main_bars_ready = True
                if self._indicators is not None:
                    self._indicators.freeze()
                    if self.main_bars_ready:
                        self._warmup_indicators_if_ready(raw_ctx)
                if self.heartbeat is not None and self.main_bars_ready:
                    if self._allocation is None or self._allocation.all_members_ready():
                        self.heartbeat.update(initialization='ready')

            self._invoke_online(_do_init, phase='on_init')

        def on_session_begin(self, raw_ctx, curTDate: int):
            if self.mode == 'backtest':
                if self.captured_error is not None:
                    return
                self._run_backtest_hook('on_session_begin', raw_ctx, curTDate)
                return

            def _do_session_begin():
                if self._indicators is not None:
                    self._indicators.mark_session_begin()
                fn = getattr(self.user_strategy, 'on_session_begin', None)
                if callable(fn):
                    fn(self._wrap_ctx(raw_ctx), curTDate)

            if self._indicators is not None or callable(getattr(self.user_strategy, 'on_session_begin', None)):
                self._invoke_online(_do_session_begin, phase='on_session_begin')

        def on_session_end(self, raw_ctx, curTDate: int):
            if self.mode == 'backtest':
                self._run_backtest_hook('on_session_end', raw_ctx, curTDate)
                return
            fn = getattr(self.user_strategy, 'on_session_end', None)
            if callable(fn):
                self._invoke_online(fn, self._wrap_ctx(raw_ctx), curTDate, phase='on_session_end')

        def on_tick(self, raw_ctx, stdCode: str, newTick: dict):
            if self.mode == 'backtest':
                self._run_backtest_hook('on_tick', raw_ctx, stdCode, newTick)
                return
            if self.heartbeat is not None and self.heartbeat.stop.is_set():
                return
            user_subbed = self._is_user_tick_subscribed(stdCode)
            if self.heartbeat is not None and (user_subbed or not self.main_bars_ready):
                self.heartbeat.market()
            if self._main_bars is not None and not self.main_bars_ready:
                def _retry_main_bars():
                    if not self.main_bars_ready:
                        self._clear_bar_cache(
                            raw_ctx, self._main_bars.code, self._main_bars.period, self._main_bars.count
                        )
                        if self._main_bars.prepare(raw_ctx):
                            self.main_bars_ready = True
                            if self._indicators is not None:
                                self._warmup_indicators_if_ready(raw_ctx, from_tick=True)
                            if self.heartbeat is not None and (
                                self._allocation is None or self._allocation.all_members_ready()
                            ):
                                self.heartbeat.update(initialization='ready')

                self._invoke_online(_retry_main_bars, phase='main_bars_prepare')
            # 仅当用户策略显式订阅了该标的 Tick 时才透传，杜绝泄漏宿主内部预热重试 Tick
            if not user_subbed:
                return
            fn = getattr(self.user_strategy, 'on_tick', None)
            if callable(fn):
                self._invoke_online(fn, self._wrap_ctx(raw_ctx), stdCode, newTick, phase='on_tick')

        def on_bar(self, raw_ctx, stdCode: str, period: str, newBar: dict):
            if self.mode == 'backtest':
                if self.captured_error is not None:
                    return
                if self._indicators is not None:
                    try:
                        self._on_bar_indicators(raw_ctx, stdCode, period, newBar)
                    except BaseException as exc:
                        self.captured_error = exc
                        return
                self._run_backtest_hook('on_bar', raw_ctx, stdCode, period, newBar)
                return

            def _do_bar():
                if self._indicators is not None:
                    self._on_bar_indicators(raw_ctx, stdCode, period, newBar)
                fn = getattr(self.user_strategy, 'on_bar', None)
                if callable(fn):
                    fn(self._wrap_ctx(raw_ctx), stdCode, period, newBar)

            if self._indicators is not None or callable(getattr(self.user_strategy, 'on_bar', None)):
                self._invoke_online(_do_bar, phase='on_bar')

        def on_condition_triggered(self, raw_ctx, stdCode: str, target: float, price: float, usertag: str):
            if self.mode == 'backtest':
                self._run_backtest_hook('on_condition_triggered', raw_ctx, stdCode, target, price, usertag)
                return
            fn = getattr(self.user_strategy, 'on_condition_triggered', None)
            if callable(fn):
                self._invoke_online(
                    fn, self._wrap_ctx(raw_ctx), stdCode, target, price, usertag, phase='on_condition_triggered'
                )

        def on_calculate(self, raw_ctx):
            if self.mode == 'backtest':
                if self.captured_error is not None:
                    return
                if self._indicators is not None:
                    self._turn_bar_label = None
                    try:
                        cur_date = int(raw_ctx.stra_get_date())
                        cur_time = int(raw_ctx.stra_get_time())
                        aligned, view = self._indicators.sync_before_calculate(
                            cur_date,
                            cur_time,
                            lambda code, period, count, is_main: self._internal_get_bars(
                                raw_ctx, code, period, count, is_main
                            ),
                        )
                    except BaseException as exc:
                        self._indicators.clear_turn_view()
                        self.captured_error = exc
                        return
                    if not aligned:
                        self._indicators.clear_turn_view()
                        return
                    main_key = self._indicators.main_key
                    if main_key is not None and main_key in view:
                        self._turn_bar_label = int(view[main_key].close_time)
                    try:
                        self._run_backtest_hook('on_calculate', raw_ctx)
                    finally:
                        self._indicators.clear_turn_view()
                else:
                    self._run_backtest_hook('on_calculate', raw_ctx)
                if self.captured_error is None and self._replay is not None and hasattr(self._replay, 'sample_progress'):
                    self._replay.sample_progress(raw_ctx)
                return

            if self.heartbeat is not None and self.heartbeat.stop.is_set():
                return

            def _do_calc():
                if not self.main_bars_ready and self._main_bars is not None:
                    self._clear_bar_cache(
                        raw_ctx, self._main_bars.code, self._main_bars.period, self._main_bars.count
                    )
                    self.main_bars_ready = bool(self._main_bars.prepare(raw_ctx))
                    if not self.main_bars_ready:
                        if self.heartbeat is not None:
                            self.heartbeat.decision('skipped')
                        if self._allocation is not None:
                            self._allocation.report_skipped(
                                self.member_id, raw_ctx.stra_get_date(), raw_ctx.stra_get_time(), None
                            )
                        return
                    if self.heartbeat is not None and (
                        self._allocation is None or self._allocation.all_members_ready()
                    ):
                        self.heartbeat.update(initialization='ready')

                self._turn_bar_label = None
                self._turn_target_shares = None
                self._turn_window_failed = False

                if self._indicators is not None:
                    cur_date = int(raw_ctx.stra_get_date())
                    cur_time = int(raw_ctx.stra_get_time())
                    lifted = getattr(self, '_forced_close_lift', None)
                    if lifted is not None and lifted[0] == cur_date and cur_time < lifted[1]:
                        cur_time = lifted[1]
                    self._forced_close_lift = None
                    try:
                        aligned, view = self._indicators.sync_before_calculate(
                            cur_date,
                            cur_time,
                            lambda code, period, count, is_main: self._internal_get_bars(
                                raw_ctx, code, period, count, is_main
                            ),
                        )
                    except BaseException:
                        self._indicators.clear_turn_view()
                        raise
                    if self._turn_window_failed or not aligned:
                        self._indicators.clear_turn_view()
                        if self.heartbeat is not None:
                            self.heartbeat.decision('skipped')
                        if self._allocation is not None:
                            self._allocation.report_skipped(
                                self.member_id, cur_date, cur_time, self._turn_bar_label
                            )
                        return
                    main_key = self._indicators.main_key
                    if main_key is not None and main_key in view:
                        self._turn_bar_label = int(view[main_key].close_time)

                fn = getattr(self.user_strategy, 'on_calculate', None)
                if not callable(fn):
                    if self._indicators is not None:
                        self._indicators.clear_turn_view()
                    return
                self._in_calculate = True
                try:
                    fn(self._wrap_ctx(raw_ctx))
                except BaseException:
                    if self._allocation is not None:
                        self._allocation.report_skipped(
                            self.member_id,
                            raw_ctx.stra_get_date(),
                            raw_ctx.stra_get_time(),
                            self._turn_bar_label,
                        )
                    raise
                finally:
                    self._in_calculate = False
                    if self._indicators is not None:
                        self._indicators.clear_turn_view()

                if self._turn_window_failed:
                    if self.heartbeat is not None:
                        self.heartbeat.decision('skipped')
                    if self._allocation is not None:
                        self._allocation.report_skipped(
                            self.member_id,
                            raw_ctx.stra_get_date(),
                            raw_ctx.stra_get_time(),
                            self._turn_bar_label,
                        )
                    return

                if self.heartbeat is not None:
                    self.heartbeat.decision('evaluated')

                if self._allocation is not None and not self.observe_only:
                    get_px = getattr(raw_ctx, 'stra_get_price', None)
                    ref_price = float(get_px(self._allocation.std_code)) if callable(get_px) else None
                    self._allocation.report_turn(
                        member_id=self.member_id,
                        trading_day=int(raw_ctx.stra_get_date()),
                        wt_time=int(raw_ctx.stra_get_time()),
                        bar_label=self._turn_bar_label,
                        price=ref_price,
                        target_shares=self._turn_target_shares,
                    )

            self._invoke_online(_do_calc, phase='on_calculate')

        def on_calculate_done(self, raw_ctx):
            if self.mode == 'backtest':
                self._run_backtest_hook('on_calculate_done', raw_ctx)
                return
            fn = getattr(self.user_strategy, 'on_calculate_done', None)
            if callable(fn):
                self._invoke_online(fn, self._wrap_ctx(raw_ctx), phase='on_calculate_done')

        def on_backtest_end(self, raw_ctx):
            if self.mode == 'backtest':
                try:
                    self._run_backtest_hook('on_backtest_end', raw_ctx)
                finally:
                    self.close_indicators()

        def on_idle(self):
            poll = getattr(self.user_strategy, "on_idle", None)
            if callable(poll) and self.mode == "online" and not (self.observe_only and self._order_port):
                self._invoke_online(poll, phase="on_idle")

        def _invoke_online(self, fn, *args, phase: str = 'callback'):
            if self.heartbeat is not None:
                if self.heartbeat.stop.is_set():
                    return
                with self._turn_lock:
                    if self.heartbeat.enter_callback():
                        try:
                            fn(*args)
                        except BaseException as exc:
                            self._fail_online(exc, phase)
                        finally:
                            self.heartbeat.leave_callback()
                return
            with self._turn_lock:
                fn(*args)

    return _ManagedCtaAdapter()


class GuardedHftContext:
    """包装原生 HftContext，透传 K 线复权、Level-2 逐笔接口并执行只读/写门控。"""

    def __init__(self, adapter, raw_context):
        self._adapter = adapter
        self._raw = raw_context

    def __getattr__(self, name: str):
        return getattr(self._raw, name)

    def stra_get_position(self, stdCode: str, bonlyvalid: bool = False) -> float:
        return self._raw.stra_get_position(stdCode, bonlyvalid)

    def stra_buy(self, stdCode: str, price: float, qty: float, userTag: str = '', flag: int = 0):
        return self._adapter._handle_hft_order(self._raw, 'stra_buy', stdCode, price, qty, userTag, flag)

    def stra_sell(self, stdCode: str, price: float, qty: float, userTag: str = '', flag: int = 0):
        return self._adapter._handle_hft_order(self._raw, 'stra_sell', stdCode, price, qty, userTag, flag)

    def stra_cancel(self, localid: int) -> bool:
        if self._adapter.mode == 'online':
            if self._adapter.observe_only:
                return False
            if self._adapter._allow_write is not None and not self._adapter._allow_write():
                return False
        return self._raw.stra_cancel(localid)

    def stra_cancel_all(self, stdCode: str, isBuy: bool = True):
        if self._adapter.mode == 'online':
            if self._adapter.observe_only:
                return []
            # 在线模式禁止盲目全撤共享账户同标的挂单，请按本实例 localid 逐笔撤单
            log_fn = getattr(self._raw, 'stra_log_text', None)
            if callable(log_fn):
                log_fn(f'[guarded] {self._adapter.name()} 在线模式禁止 stra_cancel_all({stdCode})，请按 localid 撤单')
            return []
        return self._raw.stra_cancel_all(stdCode, isBuy)


def build_managed_hft_adapter(
    user_strategy,
    *,
    mode: str,
    observe_only: bool = False,
    heartbeat=None,
    allow_write_fn: Callable[[], bool] | None = None,
    replay_trace=None,
    comm_rules: dict[str, dict] | None = None,
):
    """创建透明 HFT 宿主适配器：通过 `in_turn + pending_events` 非阻塞信箱消除死锁、丢事件与回报乱序。"""
    from wtpy import BaseHftStrategy

    class _ManagedHftAdapter(BaseHftStrategy):
        def __init__(self):
            super().__init__(user_strategy.name())
            self.user_strategy = user_strategy
            self.mode = mode
            self.observe_only = bool(observe_only)
            self.heartbeat = heartbeat
            self._allow_write = allow_write_fn
            self._replay = replay_trace
            self._comm_rules = comm_rules or {}
            self.captured_error: BaseException | None = None

            self._mailbox_lock = Lock()
            self._in_turn = False
            self._pending_events: deque[tuple[tuple[str, ...], object, tuple, bool]] = deque()

        def raise_if_failed(self) -> None:
            if self.captured_error is not None:
                raise self.captured_error

        def _wrap_ctx(self, raw_ctx) -> GuardedHftContext:
            return GuardedHftContext(self, raw_ctx)

        def _fail_online(self, exc: BaseException, phase: str) -> None:
            self.captured_error = exc
            if self.heartbeat is not None and hasattr(self.heartbeat, 'fail_fast'):
                self.heartbeat.fail_fast(exc, phase)
            else:
                raise exc

        def _validate_hft_order_rules(self, raw_ctx, method_name: str, std_code: str, qty: float) -> None:
            if not isfinite(qty) or qty <= 0:
                raise ValueError(f'{std_code} HFT 委托数量须为有限正数，收到 {qty}')
            parts = strip_exright_suffix(std_code).split('.')
            comm_key = f'{parts[0]}.{parts[1]}' if len(parts) >= 2 else ''
            rule = self._comm_rules.get(comm_key) or {}
            if rule.get('trade_disabled'):
                raise ValueError(f'{std_code} 品种交易规则禁止交易 (trademode=TM_None)')
            minlots = int(rule.get('minlots') or 0)
            if minlots <= 0:
                get_comm = getattr(raw_ctx, 'stra_get_comminfo', None)
                comm = get_comm(std_code) if callable(get_comm) else None
                minlots = int(getattr(comm, 'minlots', 1) or 1)
            rounded = round(qty)
            if minlots >= 1 and abs(qty - rounded) > 1e-6:
                raise ValueError(f'{std_code} HFT 委托数量 {qty} 须为整数')
            # 买入/开仓严卡 minlots 整数倍；卖出/平仓允许 A 股零股清仓（仅要求有限正整数，最终由柜台/撮合核验）
            if method_name == 'stra_buy' and minlots > 1 and rounded % minlots != 0:
                raise ValueError(f'{std_code} HFT 买入数量 {rounded} 不符合最小交易单位 {minlots}')

        def _handle_hft_order(self, raw_ctx, method_name: str, std_code: str, price: float, qty: float, user_tag: str, flag: int):
            self._validate_hft_order_rules(raw_ctx, method_name, std_code, qty)
            if self.mode == 'online':
                if self.observe_only:
                    log_fn = getattr(raw_ctx, 'stra_log_text', None)
                    if callable(log_fn):
                        log_fn(f'[observe_only] {self.name()} {method_name} {std_code} px={price} qty={qty}')
                    return []
                if self._allow_write is not None and not self._allow_write():
                    return []
            ids = getattr(raw_ctx, method_name)(std_code, price, qty, user_tag, flag)
            # 原生 WT 在报单返回后才登记 userTag。只修正这次调用期间入队的早到回报。
            if self.mode == 'online' and ids and user_tag:
                with self._mailbox_lock:
                    for index, (names, ctx, args, market) in enumerate(self._pending_events):
                        if (not market and names[0] in ('on_entrust', 'on_order', 'on_trade')
                                and args[0] in ids and args[1] == std_code and not args[-1]):
                            self._pending_events[index] = (names, ctx, (*args[:-1], user_tag), market)
            return ids

        def _resolve_user_method(self, names: tuple[str, ...]):
            for candidate in names:
                fn = getattr(self.user_strategy, candidate, None)
                if callable(fn):
                    return candidate, fn
            return names[0], None

        @staticmethod
        def _snapshot_args(args: tuple) -> tuple:
            # 深拷贝瞬态行情/逐笔字典，防止入队后 C++ 栈上结构失效
            return tuple(dict(a) if isinstance(a, dict) else a for a in args)

        def _dispatch_online_turn(self, method_names: tuple[str, ...], raw_ctx, args: tuple, *, is_market: bool) -> None:
            if self.heartbeat is not None and self.heartbeat.stop.is_set():
                return
            with self._mailbox_lock:
                if self._in_turn:
                    # 无论行情线程还是 TradeOwner 线程，绝不阻塞也不丢弃，统一按 FIFO 入队
                    self._pending_events.append((method_names, raw_ctx, self._snapshot_args(args), is_market))
                    return
                if self.heartbeat is not None and not self.heartbeat.enter_callback():
                    return
                self._in_turn = True

            owns_turn = True
            current = (method_names, raw_ctx, args, is_market)
            try:
                while current is not None:
                    names, ctx_obj, call_args, market_evt = current
                    if self.heartbeat is not None and self.heartbeat.stop.is_set():
                        break
                    if market_evt and names[0] == 'on_tick' and self.heartbeat is not None:
                        self.heartbeat.market()
                    chosen_name, fn = self._resolve_user_method(names)
                    if fn is not None:
                        try:
                            fn(self._wrap_ctx(ctx_obj), *call_args)
                        except BaseException as exc:
                            self._fail_online(exc, chosen_name)
                            break
                    with self._mailbox_lock:
                        if self._pending_events and not (self.heartbeat is not None and self.heartbeat.stop.is_set()):
                            current = self._pending_events.popleft()
                        else:
                            if self.heartbeat is not None and self.heartbeat.stop.is_set():
                                self._pending_events.clear()
                            self._in_turn = False
                            owns_turn = False
                            current = None
            finally:
                if owns_turn:
                    with self._mailbox_lock:
                        self._pending_events.clear()
                        self._in_turn = False
                        owns_turn = False
                if self.heartbeat is not None:
                    self.heartbeat.leave_callback()

        def _run_market_turn(self, method_names: str | tuple[str, ...], raw_ctx, *args) -> None:
            names = (method_names,) if isinstance(method_names, str) else method_names
            if self.mode == 'backtest':
                if self.captured_error is not None:
                    return
                try:
                    if names[0] == 'on_tick' and self._replay is not None and len(args) >= 2:
                        self._replay.tick(raw_ctx, args[0], args[1])
                    _, fn = self._resolve_user_method(names)
                    if fn is not None:
                        fn(self._wrap_ctx(raw_ctx), *args)
                except BaseException as exc:
                    self.captured_error = exc
                return
            self._dispatch_online_turn(names, raw_ctx, args, is_market=True)

        def _enqueue_or_run_trade_event(self, method_names: str | tuple[str, ...], raw_ctx, *args) -> None:
            names = (method_names,) if isinstance(method_names, str) else method_names
            if self.mode == 'backtest':
                if self.captured_error is not None:
                    return
                _, fn = self._resolve_user_method(names)
                if fn is not None:
                    try:
                        fn(self._wrap_ctx(raw_ctx), *args)
                    except BaseException as exc:
                        self.captured_error = exc
                return
            self._dispatch_online_turn(names, raw_ctx, args, is_market=False)

        def on_init(self, raw_ctx):
            if self.mode == 'backtest':
                self._run_market_turn('on_init', raw_ctx)
                return
            self._dispatch_online_turn(('on_init',), raw_ctx, (), is_market=True)
            if self.captured_error is None and self.heartbeat is not None and not self.heartbeat.stop.is_set():
                self.heartbeat.update(initialization='ready')

        def on_session_begin(self, raw_ctx, curTDate: int):
            self._run_market_turn('on_session_begin', raw_ctx, curTDate)

        def on_session_end(self, raw_ctx, curTDate: int):
            self._run_market_turn('on_session_end', raw_ctx, curTDate)

        def on_tick(self, raw_ctx, stdCode: str, newTick: dict):
            self._run_market_turn('on_tick', raw_ctx, stdCode, newTick)

        def on_bar(self, raw_ctx, stdCode: str, period: str, newBar: dict):
            self._run_market_turn('on_bar', raw_ctx, stdCode, period, newBar)

        def on_order_queue(self, raw_ctx, stdCode: str, newOrdQue: dict):
            self._run_market_turn(('on_order_queue', 'on_ordque'), raw_ctx, stdCode, newOrdQue)

        def on_order_detail(self, raw_ctx, stdCode: str, newOrdDtl: dict):
            self._run_market_turn(('on_order_detail', 'on_orddtl'), raw_ctx, stdCode, newOrdDtl)

        def on_transaction(self, raw_ctx, stdCode: str, newTrans: dict):
            self._run_market_turn(('on_transaction', 'on_trans'), raw_ctx, stdCode, newTrans)

        # 保留短名转发以兼容自定义/测试调用方
        on_ordque = on_order_queue
        on_orddtl = on_order_detail
        on_trans = on_transaction

        def on_position(
            self,
            raw_ctx,
            stdCode: str,
            isLong: bool,
            prevol: float,
            preavail: float,
            newvol: float,
            newavail: float,
        ):
            self._enqueue_or_run_trade_event(
                'on_position', raw_ctx, stdCode, isLong, prevol, preavail, newvol, newavail
            )

        def on_channel_ready(self, raw_ctx):
            if self.mode == 'online' and self.heartbeat is not None:
                self.heartbeat.update(trade_channel='ready')
            self._enqueue_or_run_trade_event('on_channel_ready', raw_ctx)

        def on_channel_lost(self, raw_ctx):
            if self.mode == 'online' and self.heartbeat is not None:
                self.heartbeat.update(trade_channel='lost')
            self._enqueue_or_run_trade_event('on_channel_lost', raw_ctx)

        def on_entrust(self, raw_ctx, localid: int, stdCode: str, bSucc: bool, msg: str, userTag: str):
            self._enqueue_or_run_trade_event('on_entrust', raw_ctx, localid, stdCode, bSucc, msg, userTag)

        def on_order(
            self,
            raw_ctx,
            localid: int,
            stdCode: str,
            isBuy: bool,
            totalQty: float,
            leftQty: float,
            price: float,
            isCanceled: bool,
            userTag: str,
        ):
            self._enqueue_or_run_trade_event(
                'on_order', raw_ctx, localid, stdCode, isBuy, totalQty, leftQty, price, isCanceled, userTag
            )

        def on_trade(self, raw_ctx, localid: int, stdCode: str, isBuy: bool, qty: float, price: float, userTag: str):
            self._enqueue_or_run_trade_event('on_trade', raw_ctx, localid, stdCode, isBuy, qty, price, userTag)

        def on_backtest_end(self, raw_ctx):
            if self.mode == 'backtest':
                self._run_market_turn('on_backtest_end', raw_ctx)

    return _ManagedHftAdapter()
