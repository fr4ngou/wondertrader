"""标准 wtpy CTA 只读观察入口。账户周期、历史可见性和退出记录取自输入事实的发布方。"""
from datetime import date, datetime, timedelta, timezone

from wtpy import BaseCtaStrategy
from guanheng_strategy_v1 import CycleExit, RetainedInput, RetainedValidationError, SYMBOLS, evaluate_current_view

SHANGHAI = timezone(timedelta(hours=8))


def wt_symbol(stock_code):
    exchange = {"SH": "SSE", "SZ": "SZSE"}[stock_code[-2:]]
    return exchange + ".ETF." + stock_code[:6]


class ResonanceObserver(BaseCtaStrategy):
    """由调用方交付当前可见输入并接收完整结果，不持有交易或数量执行器。"""

    def __init__(self, read_input, on_decision, on_issue, *, volume_unit, clock=None):
        super().__init__("resonance_v1_observer")
        self.read_input = read_input       # 每次返回当前原子发布的 RetainedInput JSON，未就绪返回 None。
        self.on_decision = on_decision     # 完整求值成功后由观察结果接收方保存。
        self.on_issue = on_issue           # 仅交付稳定的失败原因，不打印输入及账户事实。
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.volume_divisor = {"share": 1, "lot": 100}[volume_unit]
        self.context = None
        self.last_cutoff = None
        self.last_digest = None
        self.previous_exits = ()

    def on_init(self, context):
        if self.context is context:
            return
        if self.context is not None or context.is_backtest:
            self.on_issue("invalid_observer_context")
            return
        # 使用当时的分钟时钟触发观察；输入可以在当日日线收盘之后到达。
        try:
            context.stra_prepare_bars(wt_symbol("510300.SH"), "m1", 1, isMain=True)
        except Exception:
            self.on_issue("observer_initialization_failed")
            return
        self.context = context

    def _market_matches(self, context, request):
        series = {s: [] for s in SYMBOLS}
        basis = int(request.analysis.basis_date.strftime("%Y%m%d"))
        for row in request.history.observations:
            series[row.symbol].append((int(row.trade_date.strftime("%Y%m%d")), row.open, row.high,
                                       row.low, row.close, row.volume, row.amount))
        for symbol, expected in series.items():
            # WT 可能多一根当前尚未闭合的日线。只核验已准入基准日及以前的真实前缀。
            history = context.stra_get_bars(wt_symbol(symbol), "d1", len(expected) + 1)
            if history is None or not expected:
                return False
            actual = [(int(r["date"]), float(r["open"]), float(r["high"]), float(r["low"]),
                       float(r["close"]), float(r["volume"]) / self.volume_divisor, float(r["turnover"]))
                      for r in history.ndarray if int(r["date"]) <= basis]
            if actual[-len(expected):] != sorted(expected):
                return False
        return True

    def on_calculate(self, context):
        self.evaluate(context)

    def evaluate(self, context, *, recheck=False):
        """执行端可要求重新核验同一决策的行情、有效期与持仓。成功交付返回 True。"""
        if context is not self.context:
            self.on_issue("invalid_observer_context")
            return
        try:
            data = self.read_input()
            if data is None:
                return
            request = RetainedInput.from_dict(data)
            now = self.clock()
            cutoff = request.decision_cutoff
            # 截止时刻由外部事实拥有者提供。号称未来可知、持仓已过期或回拨的输入不能推进观察。
            if not cutoff <= now < request.cycles_valid_until or (self.last_cutoff and cutoff < self.last_cutoff):
                self.on_issue("input_outside_validity")
                return
            stamp = cutoff.astimezone(SHANGHAI)
            tick = context.stra_get_date() * 10000 + context.stra_get_time()
            if int(stamp.strftime("%Y%m%d%H%M")) > tick:
                self.on_issue("input_after_wt_clock")
                return
            # 新一轮仍持有同一周期时，事实发布方必须带回已确认的退出记忆。
            if self.last_cutoff and cutoff > self.last_cutoff:
                held = {(c.symbol, c.cycle_id) for c in request.cycles if c.quantity}
                retained = {e for e in self.previous_exits if (e.symbol, e.cycle_id) in held}
                if not retained.issubset(request.previous_exits):
                    self.on_issue("exit_checkpoint_missing")
                    return
            result = evaluate_current_view(request)
            payload = result.to_dict()
            digest = payload["input_sha256"]
            if cutoff == self.last_cutoff:
                if digest != self.last_digest:
                    self.on_issue("conflicting_input_at_cutoff")
                    return
                if not recheck:
                    return
            if not self._market_matches(context, request):
                self.on_issue("wt_history_mismatch")
                return
            if self.clock() >= request.cycles_valid_until:
                self.on_issue("input_outside_validity")
                return
            exits = tuple(CycleExit(e["symbol"], e["cycle_id"], date.fromisoformat(e["trade_date"]), e["path"])
                         for e in payload["next_exits"])
            self.on_decision(payload)
            self.previous_exits = exits
            self.last_cutoff, self.last_digest = cutoff, digest
            return True
        except RetainedValidationError as exc:
            self.on_issue(exc.code)
        except Exception:
            # ctypes 回调异常不会回到宿主的 run()；交付失败后不确认这个决策。
            self.on_issue("observer_callback_failed")
