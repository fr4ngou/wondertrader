"""通过同一配对的 SDK 读取日线和账户，并用交易插件的命令日志核对原委托归属。"""
from contextlib import closing
from datetime import datetime, time as day_time, timedelta, timezone
from math import isfinite
import sqlite3
import time


SHANGHAI = timezone(timedelta(hours=8))


class Broker:
    def __init__(self, client, binding, source, state_db, freshness):
        import grpc
        from qmt.proxy.v1 import accounts_pb2, accounts_pb2_grpc, history_pb2, history_pb2_grpc
        from qmt.proxy.v1 import reference_pb2, reference_pb2_grpc
        from pathlib import Path
        credentials = grpc.ssl_channel_credentials(
            Path(client['ca_file']).read_bytes(), Path(client['key_file']).read_bytes(),
            Path(client['cert_file']).read_bytes())
        self.channel = grpc.secure_channel(client['endpoint'], credentials)
        self.api = accounts_pb2_grpc.AccountQueryServiceStub(self.channel)
        self.messages = accounts_pb2
        self.history = history_pb2_grpc.HistoryServiceStub(self.channel)
        self.history_messages = history_pb2
        self.reference = reference_pb2_grpc.ReferenceDataServiceStub(self.channel)
        self.reference_messages = reference_pb2
        self.timeout = client['timeout_ms']/1000
        self.binding = binding
        self.source = source
        self.state_db = state_db
        self.freshness = freshness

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

    def daily_bars(self, symbol, start, end, adjustment):
        """只读查询上海日期 [start, end) 的日线，返回不变来源版本和按日升序的 Bar 元组。"""
        pb = self.history_messages
        adjustments = {'raw': pb.ADJUSTMENT_RAW, 'front_ratio': pb.ADJUSTMENT_FORWARD_RATIO}
        if start >= end or adjustment not in adjustments:
            raise ValueError('日线查询日期或复权口径无效')
        first_ms, end_ms = (int(datetime.combine(d, day_time.min, SHANGHAI).timestamp()) * 1000
                            for d in (start, end))
        request = pb.QueryBarsRequest(period=pb.BAR_PERIOD_DAY, adjustment=adjustments[adjustment],
                                      allow_download_if_missing=False)
        request.query.instrument.stock_code = symbol
        request.query.range.start_ms, request.query.range.end_ms = first_ms, end_ms
        deadline = time.monotonic() + self.timeout
        through, version, tokens, bars = first_ms, None, set(), []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f'{symbol} 日线查询超时')
            page = self.history.QueryBars(request, timeout=remaining)
            info = page.info
            if not info.source_version or (version is not None and version != info.source_version):
                raise ValueError(f'{symbol} 日线分页来源版本不一致')
            if info.gaps or info.scanned.start_ms != through or not through < info.scanned.end_ms <= end_ms:
                raise ValueError(f'{symbol} 日线查询覆盖不完整')
            version = info.source_version
            for bar in page.bars:
                stamp = bar.start_ms
                if (not through <= stamp < info.scanned.end_ms or (stamp - first_ms) % 86_400_000
                        or (bars and stamp <= bars[-1].start_ms)):
                    raise ValueError(f'{symbol} 日线时间戳或顺序异常')
                day = datetime.fromtimestamp(stamp // 1000, SHANGHAI).date()
                if day.year * 10000 + day.month * 100 + day.day != bar.trading_day:
                    raise ValueError(f'{symbol} 日线交易日与时间戳不一致')
                if (not all(isfinite(v) for v in (bar.open, bar.high, bar.low, bar.close, bar.amount))
                        or not 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high
                        or bar.amount < 0):
                    raise ValueError(f'{symbol} 日线价格或成交额无效')
                bars.append(bar)
            through = info.scanned.end_ms
            token = info.next_page_token
            if not token:
                if through != end_ms:
                    raise ValueError(f'{symbol} 日线查询提前结束')
                return version, tuple(bars)
            if token in tokens or through == end_ms:
                raise ValueError(f'{symbol} 日线分页游标无效')
            tokens.add(token)
            request.query.page_token = token

    def snapshot(self, day):
        observed = []

        def validate(obs):
            if (obs.binding_id, obs.source_id, obs.trading_day) != (self.binding, self.source, day):
                raise ValueError("账户观测来自其他配对、账户或交易日")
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
        now_ms = time.time_ns()//1_000_000
        if any(not 0 <= now_ms-stamp <= self.freshness*1000 for stamp in observed):
            raise ValueError("账户观测过期或时钟不同步")
        uri = self.state_db.as_uri()+'?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as native:
            boundary = native.execute('SELECT coalesce(max(rowid),0) FROM commands').fetchone()[0]

        def lookup(after, trading_day, symbol):
            with closing(sqlite3.connect(uri, uri=True)) as native:
                rows = native.execute('SELECT b.broker FROM commands c LEFT JOIN broker_links b '
                                      'ON b.command=c.id AND b.day=? AND b.symbol=? '
                                      'WHERE c.rowid>? AND c.kind=?',
                                      (str(trading_day).encode(),symbol.encode(),after,b'place')).fetchall()
            if len(rows) != 1 or not rows[0][0]:
                return None
            broker = rows[0][0].decode()
            matches = [o for o in orders if o.broker_order_id == broker and o.instrument.stock_code == symbol]
            return (broker, matches[0]) if len(matches) == 1 else None

        return dict(positions=positions, assets=balance.total_assets, cash=balance.available_cash,
                    day=day, working=any(o.status not in (4,6,7) for o in orders), fills=fills,
                    lookup=lookup, boundary=boundary, oldest_ms=min(observed), newest_ms=max(observed))
