"""在线 CTA 的券商资金、实际持仓和未结委托。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import time


class Account:
    def __init__(self, sdk, launch, freshness):
        from qmt.proxy.v1 import accounts_pb2, reference_pb2
        self.api, self.reference, self.timeout = sdk.accounts, sdk.reference, sdk.timeout
        self.messages, self.reference_messages = accounts_pb2, reference_pb2
        self.sdk, self.launch = sdk, launch
        self.binding, self.freshness = launch.expected['binding_id'], freshness

    def trading_days(self, start, end):
        """查询八 ETF 共用的沪深日历；参数为上海日期 [start, end)，结果为升序 date 元组。"""
        if end <= start:
            raise ValueError('交易日历区间为空')
        first = int(start.strftime('%Y%m%d'))
        last = int((end - timedelta(days=1)).strftime('%Y%m%d'))
        common = None
        for exchange in ('SH', 'SZ'):
            req = self.reference_messages.TradingDaysRequest(exchange=exchange, first_day=first, last_day=last)
            days = self.reference.GetTradingDays(req, timeout=self.timeout).days
            result = []
            for value in days:
                if not first <= value <= last:
                    raise ValueError('交易日超出查询区间')
                day = datetime.strptime(str(value), '%Y%m%d').date()
                if result and result[-1] >= day:
                    raise ValueError('交易日重复或失序')
                result.append(day)
            if common is not None and result != common:
                raise ValueError('沪深交易日历不同，无法对齐八 ETF')
            common = result
        return tuple(common)

    def snapshot(self, day):
        generation = self.launch.check(self.sdk)
        observed = []

        def validate(obs):
            if (obs.process_generation != generation
                    or any(getattr(obs, key) != value for key, value in self.launch.expected.items())):
                self.launch.invalidate('账户观测来自其他进程、配对或账户')
            if obs.trading_day != day:
                raise ValueError('账户观测交易日不符')
            observed.append(obs.observed_at_ms)

        balance = self.api.GetAccount(self.messages.AccountRequest(binding_id=self.binding), timeout=self.timeout)
        validate(balance.observation)
        if not all(balance.HasField(k) for k in ('available_cash','total_assets')):
            raise ValueError("缺少券商资金观测")

        def items(method, attr):
            token, seen, stamp = b'', set(), None
            while True:
                page = method(self.messages.AccountListRequest(binding_id=self.binding, page_token=token),
                              timeout=self.timeout)
                validate(page.info.observation)
                if stamp is not None and stamp != observed[-1]:
                    raise ValueError("分页观测发生变化")
                stamp = observed[-1]
                yield from getattr(page, attr)
                token = page.info.next_page_token
                if not token:
                    return
                if token in seen:
                    raise ValueError("重复的分页游标")
                seen.add(token)

        positions = {}
        for row in items(self.api.ListPositions, 'positions'):
            symbol = row.instrument.stock_code
            if symbol in positions or not row.HasField('sellable_quantity') or row.sellable_quantity > row.quantity:
                raise ValueError("持仓数量或可卖份额不完整")
            positions[symbol] = (row.quantity, row.sellable_quantity)
        orders = list(items(self.api.ListOrders, 'orders'))
        fills = list(items(self.api.ListFills, 'fills'))
        opening_fills = {}
        for fill in fills:
            if fill.side == 1 and fill.HasField('executed_at_ms'):
                symbol = fill.instrument.stock_code
                stamp = datetime.fromtimestamp(fill.executed_at_ms/1000, timezone.utc)
                opening_fills.setdefault(symbol, []).append(stamp)
        if self.launch.check(self.sdk) != generation:
            raise ValueError('账户观测期间 Proxy 进程已变化，须重查完整基线')
        now_ms = time.time_ns()//1_000_000
        if any(not 0 <= now_ms-stamp <= self.freshness*1000 for stamp in observed):
            raise ValueError("账户观测过期或时钟不同步")
        assets, cash = Decimal(balance.total_assets), Decimal(balance.available_cash)
        if not all(x.is_finite() and x >= 0 for x in (assets, cash)):
            raise ValueError("券商资金无效")
        return dict(positions=positions, cash=cash, assets=assets,
                    fills=opening_fills, working=any(o.status not in (4, 6, 7) for o in orders),
                    oldest_ms=min(observed), newest_ms=max(observed))
