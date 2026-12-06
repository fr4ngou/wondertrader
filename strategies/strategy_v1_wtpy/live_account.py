"""读取 SDK 账户快照并用交易插件的命令日志核对原委托归属。"""
from contextlib import closing
import sqlite3
import time


class Broker:
    def __init__(self, client, binding, source, state_db, freshness):
        import grpc
        from qmt.proxy.v1 import accounts_pb2, accounts_pb2_grpc
        from pathlib import Path
        credentials = grpc.ssl_channel_credentials(
            Path(client['ca_file']).read_bytes(), Path(client['key_file']).read_bytes(),
            Path(client['cert_file']).read_bytes())
        self.channel = grpc.secure_channel(client['endpoint'], credentials)
        self.api = accounts_pb2_grpc.AccountQueryServiceStub(self.channel)
        self.messages = accounts_pb2
        self.timeout = client['timeout_ms']/1000
        self.binding = binding
        self.source = source
        self.state_db = state_db
        self.freshness = freshness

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
                    lookup=lookup, boundary=boundary, oldest_ms=min(observed))
