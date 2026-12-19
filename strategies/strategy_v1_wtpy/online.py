"""八 ETF 原生 CTA。WT 分钟回调推进模型，券商快照确认实际持仓。"""
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_FLOOR
from threading import Lock

from wtpy import BaseCtaStrategy
from guanheng_strategy_v1 import CycleExit, PositionCycle, RetainedConfig, RetainedInput, SYMBOLS, evaluate_current_view
from market import build_daily_market
from strategy import daily_bars, SHANGHAI, wt_symbol, _digest


class Online(BaseCtaStrategy):
    def __init__(self, params, guard=None, journal=None, clock=lambda: datetime.now(SHANGHAI)):
        super().__init__('resonance_v1')
        self.params, self.guard, self.journal = params, guard, journal
        self.clock = clock
        self.market = self.market_day = self.minute = self.last_error = self.pending_flushed_minute = None
        self.execution_enabled = False
        self.allocation = None
        self.member_id = None
        self.heartbeat = None
        self.factor_check = None
        self.warmup_count = 0
        self.config = RetainedConfig('wtpy-online-v1', params['budget_fraction'])
        self.ticks = {}
        self.callback_lock = Lock()

    def bind_host(self, host) -> None:
        """通过显式 HostAwareStrategy 协议绑定宿主提供的账户观测与持久化服务端口。"""
        if getattr(host, 'guard', None) is not None:
            self.guard = host.guard
        if getattr(host, 'journal', None) is not None:
            self.journal = host.journal
        if getattr(host, 'clock', None) is not None:
            self.clock = host.clock
        self.warmup_count = int(getattr(host, 'warmup_count', 0) or 0)
        self.factor_check = getattr(host, 'factor_check', None)
        exec_fn = getattr(host, 'execution_enabled', False)
        self.execution_enabled = bool(exec_fn() if callable(exec_fn) else exec_fn)
        self.heartbeat = getattr(host, 'heartbeat', None)
        if getattr(host, 'allocation', None) is not None:
            self.allocation = host.allocation
            self.member_id = getattr(host, 'member_id', None)

    def on_init(self, ctx):
        for symbol in SYMBOLS:
            code = wt_symbol(symbol)
            if self.warmup_count and ctx.stra_get_bars(code, 'd1', self.warmup_count) is not None:
                ctx.stra_prepare_bars(code + '-', 'd1', self.warmup_count)
            # WT 取复权线会修改同一证券的 Tick 订阅，交易价格始终使用原码。
            ctx.stra_sub_ticks(code)
        ctx.stra_prepare_bars(wt_symbol('510300.SH'), 'm1', 2, isMain=True)
        if self.heartbeat:
            self.heartbeat.update(initialization='ready')

    def on_session_begin(self, ctx, curTDate):
        self.ticks.clear()
        self.market = self.market_day = self.minute = self.last_error = self.pending_flushed_minute = None

    def on_tick(self, ctx, code, tick):
        stamp = datetime.strptime(f"{tick['action_date']:08d}{tick['action_time']:09d}", '%Y%m%d%H%M%S%f').replace(tzinfo=SHANGHAI)
        price = Decimal(str(tick['price']))
        if price.is_finite() and price > 0:
            if self.heartbeat:
                self.heartbeat.market()
            self.ticks[code] = price, stamp
            if len(self.ticks) == len(SYMBOLS):
                self.on_calculate(ctx)

    def daily(self, ctx, today):
        if self.factor_check and self.factor_check(ctx, today):
            self.market_day = None
        if self.market_day == today:
            return self.market
        days = self.guard.closed_days(today)

        def read_pair(symbol, dates, labels):
            code = wt_symbol(symbol)
            pair = []
            for suffix, adjustment in (('', 'none'), ('-', 'front_ratio')):
                try:
                    rows = daily_bars(ctx, code + suffix, len(labels))
                finally:
                    if suffix:
                        ctx.stra_sub_ticks(code)
                if tuple(r.trading_day for r in rows) != labels:
                    raise ValueError(f'{code}{suffix} 缺少共同交易日或闭合日线')
                pair.extend((_digest((adjustment, rows)), rows))
            return pair

        self.market = build_daily_market(days, self.clock, read_pair, 'wt-live-front-ratio')
        self.market_day = today
        return self.market

    def on_calculate(self, ctx):
        lock = getattr(self.heartbeat, 'callback_lock', None) or self.callback_lock
        if not lock.acquire(blocking=False):
            return
        try:
            if self.heartbeat and self.heartbeat.stop.is_set():
                return
            self.calculate(ctx)
            self.last_error = None
        except Exception as exc:
            if self.heartbeat:
                self.heartbeat.decision('skipped')
            if str(exc) != self.last_error:
                print('暂停八 ETF 本轮计算', exc, flush=True)
                self.last_error = str(exc)
        finally:
            lock.release()

    def allocated_proof(self, day, minute=None):
        from online_guard import ExecutionProof
        from account_allocation import mills
        channel = self.allocation
        with channel.lock:
            if minute is not None and self.pending_flushed_minute != minute and channel.group.pending():
                self.pending_flushed_minute = minute
                if hasattr(channel, 'flush_pending'):
                    channel.flush_pending()
            if channel.state() != day or channel.group.pending():
                return None
            marks = {s: mills(self.ticks[wt_symbol(s)][0]) for s in SYMBOLS}
            view = channel.group.view(self.member_id, day, marks)
            positions = {s: p['quantity'] for s,p in view['positions'].items()}
            sellable = {s: p['sellable_quantity'] for s,p in view['positions'].items()}
            opened = {s: datetime.fromtimestamp(stamp/1000, SHANGHAI).isoformat()
                      for s, stamp in channel.group.db.execute(
                          "SELECT symbol,stamp FROM opened WHERE member=?", (self.member_id,))}
            if opened.keys() != positions.keys():
                raise ValueError('缺少分账持仓的开仓时间')
            captured = self.clock()
            return ExecutionProof(self.journal.read(), positions, opened, captured,
                                  captured + timedelta(seconds=self.guard.freshness),
                                  Decimal(view['equity'])/1000, Decimal(view['available'])/1000, sellable)

    def calculate(self, ctx):
        now = self.clock()
        minute = now.replace(second=0, microsecond=0)
        hhmm = now.hour*100 + now.minute
        if (self.minute == minute or ctx.stra_get_date() != int(now.strftime('%Y%m%d'))
                or not (930 <= hhmm < 1130 or 1300 <= hhmm < (1457 if self.allocation else 1500))):
            return
        if any(s not in self.ticks or not 0 <= (now-self.ticks[s][1]).total_seconds() <= self.guard.freshness
               for s in map(wt_symbol, SYMBOLS)):
            return
        try:
            market = self.daily(ctx, now.date())
        except Exception:
            # 未完成的首读在下一分钟重试，避免每个 Tick 都触发整段历史查询。
            self.minute = minute
            raise
        proof = (self.allocated_proof(ctx.stra_get_date(), minute) if self.allocation
                 else self.guard.reconcile(ctx, self.journal, self.heartbeat))
        if proof is None:
            return
        self.minute = minute
        state, positions, opened, captured, valid = proof.state, proof.positions, proof.opened, proof.captured, proof.valid
        cutoff = self.clock()
        cycles = []
        for s in SYMBOLS:
            source = _digest((s, positions.get(s, 0), captured.isoformat()))
            if s in positions:
                cycles.append(PositionCycle(s, 'held', positions[s], source, _digest((s, opened[s])),
                                            datetime.fromisoformat(opened[s])))
            else:
                cycles.append(PositionCycle(s, 'flat', 0, source))
        active = {(c.symbol,c.cycle_id) for c in cycles if c.quantity}
        exits = tuple(CycleExit(e['symbol'], e['cycle_id'], datetime.fromisoformat(e['trade_date']).date(), e['path'])
                      for e in state.get('exits', []) if (e['symbol'], e['cycle_id']) in active)
        result = evaluate_current_view(RetainedInput(self.config, market.history, market.analysis, market.view,
            tuple(cycles), captured, valid, cutoff, exits)).to_dict()
        if self.heartbeat:
            self.heartbeat.decision()
        if not self.execution_enabled or result.get('source_allocation_date') is None:
            return
        at = self.clock()
        if at >= valid or at.replace(second=0,microsecond=0) != minute:
            return
        prices = {}
        for s in SYMBOLS:
            price, stamp = self.ticks[wt_symbol(s)]
            if not 0 <= (at-stamp).total_seconds() <= self.guard.freshness:
                return
            prices[s] = price
        capital = Decimal(str(self.params['capital']))
        equity = proof.asset_limit if self.allocation else capital + Decimal(str(ctx.stra_get_fund_data(0)))
        if not equity.is_finite() or equity <= 0:
            raise ValueError('WT 策略权益无效')
        cap = equity if self.allocation else min(capital, equity, proof.asset_limit)
        invested = sum(prices[s] * q for s, q in positions.items())
        cash = max(Decimal(0), min(equity - invested, proof.cash_limit))
        targets = {}
        weights = result['targets']
        allocation_key = _digest((weights, result['configuration_sha256'], self.params))
        desired = dict(state.get('desired', {})) if state.get('allocation_key') == allocation_key else {
            s: int(cap*Decimal(str(w)) // (100*prices[s]))*100 for s,w in weights.items()}

        if self.allocation:
            from account_allocation import AccountLedger, affordable_buy, mills
            fee_fn = self.allocation.group.fee
            extra_reserve = mills(self.params['fee_reserve'])
            cash_mills = int((cash * 1000).to_integral_value(rounding=ROUND_FLOOR))
            for s, desired_qty in sorted(desired.items()):
                current, sellable = positions.get(s, 0), proof.sellable.get(s, 0)
                price_mills = mills(prices[s])
                if desired_qty < current:
                    reduction = min(current - desired_qty, sellable)
                    if reduction < sellable:
                        reduction = (reduction // 100) * 100
                    target = current - reduction
                elif desired_qty > current:
                    buy_qty = affordable_buy(
                        cash_mills, price_mills, desired_qty - current, s, fee_fn,
                        lot=100, extra_reserve=extra_reserve,
                    )
                    target = current + buy_qty
                    if buy_qty:
                        cash_mills -= (
                            AccountLedger.reserve(1, price_mills, buy_qty, fee_fn(price_mills * buy_qty, s, 1))
                            + extra_reserve
                        )
                else:
                    target = current
                if target:
                    targets[s] = target
        else:
            for s, desired_qty in sorted(desired.items()):
                current, sellable = positions.get(s, 0), proof.sellable.get(s, 0)
                target = max(desired_qty, current-sellable)
                if target > current:
                    fee = Decimal(str(self.params['fee_reserve']))
                    lots = max(0, int(cash // (100*prices[s]+fee)))
                    target = min(target, current+100*lots)
                    if target > current:
                        cash -= (target-current)*prices[s]+((target-current)//100)*fee
                if target:
                    targets[s] = target
        if self.heartbeat and not self.heartbeat.allow_write():
            self.heartbeat.decision('skipped')
            return
        if self.clock() >= valid or self.clock().replace(second=0, microsecond=0) != minute:
            return
        # 先登记绝对目标，掉电后只有持仓与 WT 缓存均已对齐才重新接管。
        self.journal.save(dict(targets=targets, desired=desired, allocation_key=allocation_key, submitted_at=at.isoformat(), opened={s: opened[s] for s in targets if s in opened},
                               exits=result['next_exits']))
        if self.allocation:
            from account_allocation import mills
            extra_reserve = mills(self.params['fee_reserve'])
            # 一个批次先调减再买入，前一笔终结后由下次决策重新核对剩余目标；无法执行的标的记录原因后继续检查后续标的。
            for s in sorted(SYMBOLS, key=lambda s: targets.get(s,0) - positions.get(s,0)):
                if targets.get(s,0) != positions.get(s,0):
                    outcome = self.allocation.submit(
                        _digest((self.member_id, minute.isoformat(), s)), s,
                        ctx.stra_get_date(), mills(prices[s]), {self.member_id: targets.get(s,0)},
                        extra_reserve=extra_reserve,
                    )
                    if outcome is not False:
                        break
            return
        for s in SYMBOLS:
            if targets.get(s,0) != positions.get(s,0):
                ctx.stra_set_position(wt_symbol(s), targets.get(s,0), 'resonance_v1')
