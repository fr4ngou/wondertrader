"""在独立的模拟终端线程加载实际 Agent，只有券商入口和内核传输被替换。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import time
from uuid import uuid4

from guanheng_qmt_shm_agent.protocol import canonical, decode, wire_bytes, wire_message
from shm.channel import SourceError

CODE = '510300.SH'
DAY = 20240104
MIDNIGHT = 1704297600000  # 上海 2024-01-04 00:00
OPEN = MIDNIGHT + 570 * 60000
BINDING = 'offline'


class Frame:
    """get_market_data_ex 返回对象中 Agent 实际读取的列与行。"""

    def __init__(self, rows):
        self.rows = rows
        self.columns = list(rows[0]) if rows else []

    def __len__(self):
        return len(self.rows)

    def itertuples(self, *, index, name):
        return (tuple(row[k] for k in self.columns) for row in self.rows)


class Terminal:
    def __init__(self):
        self.tick = dict(time=OPEN, volume=2, amount=420, lastPrice=2.1,
                         open=2, high=3, low=1, lastClose=2, bidPrice=[2], bidVol=[3])
        self.account = 'simulated'
        self.handles = {}
        self.reads = []
        self.downloads = []
        self.missing = False
        self.placed = []
        self.cancelled = []
        self.orders = []
        self.fills = []
        self.sectors = {'沪深A股': ['000001.SZ'], '沪深ETF': [CODE]}
        self.instruments = {}

    def set_account(self, account):
        assert account == self.account

    def run_time(self, callback, interval, start):
        assert callback == 'agent_tick'

    def get_market_data_ex(self, **args):
        codes = args['stock_code']
        assert not args['subscribe']
        if 'suspendFlag' in args['fields']:
            assert args['fill_data']
            return {code: Frame([]) for code in codes}
        assert not args['fill_data']
        period = args['period']
        self.reads.extend((code, period, args['dividend_type']) for code in codes)
        if self.missing:
            return {code: Frame([]) for code in codes}
        if period == 'tick':
            return {code: Frame([dict(self.tick, time=OPEN+i) for i in (0, 1)]) for code in codes}
        size = {'1d': 86400000, '1m': 60000, '5m': 300000}[period]
        start = MIDNIGHT if period == '1d' else OPEN + size
        return {code: Frame([dict(time=start+i*size, open=2, high=3, low=1, close=2.1,
                                  volume=i+1, amount=210) for i in (0, 1)]) for code in codes}

    def download(self, *args):
        self.downloads.append(args)
        self.missing = False

    def get_divid_factors(self, code):
        return {day: [0]*6+[factor] for day, factor in ((MIDNIGHT, 1.5), (MIDNIGHT+86400000, 2))}

    def get_trading_calendar(self, market, start, end):
        return [day for day in (DAY, DAY+1) if int(start) <= day <= int(end)]

    def get_instrument_detail(self, code):
        return self.instruments.get(code, dict(InstrumentID=code[:6], ExchangeID=code[-2:], PriceTick=0.001))

    def get_stock_list_in_sector(self, sector):
        return list(self.sectors[sector])

    def get_full_tick(self, stock_code):
        return {code: self.tick for code in stock_code}

    def subscribe_whole_quote(self, codes, callback):
        code, = codes
        handle = max(self.handles, default=0)+1
        self.handles[handle] = code, callback
        return handle

    def unsubscribe_quote(self, handle):
        del self.handles[handle]

    def push_tick(self):
        self.tick = dict(self.tick, time=self.tick['time']+1, volume=self.tick['volume']+1)
        for code, callback in self.handles.values():
            callback({code: [self.tick]})

    def details(self, account, account_type, kind):
        assert (account, account_type) == (self.account, 'stock')
        if kind == 'account':
            return [dict(m_strAccountID=account, m_strMoneyType='CNY', m_strTradingDate=str(DAY),
                         m_dBalance=1000, m_dAvailable=0)]
        if kind == 'position':
            return [dict(m_strAccountID=account, m_strInstrumentID=code, m_strExchangeID='SH',
                         m_nVolume=100) for code in ('510300', '510500')]
        return {'order': self.orders, 'deal': self.fills}[kind]

    def place(self, side, order_type, account, code, price_type, price, qty, strategy, quick, remark, context):
        assert context is self and (order_type, account, price_type) == (1101, self.account, 11)
        self.placed.append((side, code, price, qty, remark))
        base = dict(m_strAccountID=account, m_strInstrumentID=code[:6], m_strExchangeID=code[-2:],
                    m_nOffsetFlag={23:48, 24:49}[side], m_strRemark=remark,
                    m_strOrderSysID='broker-'+str(len(self.placed)))
        self.orders.append(dict(base, m_nOrderPriceType=50, m_dLimitPrice=price, m_nVolumeTotalOriginal=qty,
                                m_nVolumeTraded=0, m_nVolumeTotal=qty, m_nOrderStatus=50,
                                m_strInsertDate=str(DAY), m_strInsertTime='09:31:00'))

    def cancel(self, broker, account, account_type, context):
        assert (account, account_type, context) == (self.account, 'STOCK', self)
        self.cancelled.append(broker)
        return True

    def report_fill(self, namespace):
        order = self.orders[-1]
        namespace['order_callback'](self, dict(order))
        order['m_nVolumeTraded'] += 100
        order['m_nVolumeTotal'] -= 100
        order['m_nOrderStatus'] = 55 if order['m_nVolumeTotal'] else 56
        row = dict(order, m_strTradeID='fill-'+str(len(self.fills)+1), m_nVolume=100,
                   m_dPrice=2.1, m_strTradeDate=str(DAY), m_strTradeTime='09:32:00')
        self.fills.append(row)
        namespace['order_callback'](self, order)
        namespace['deal_callback'](self, row)


class Envelope:
    """进程内传递生产请求与二进制或 JSON 回复，避开平台专用的 Windows 命名映射。"""

    def poll(self, credit):
        pass

    def receive(self, credit):
        return self.request

    def send(self, reply, credit):
        self.reply = wire_message(wire_bytes(reply))

    def close(self):
        pass


class AgentChannel:
    generation = 1
    history_wire = True

    def __init__(self, profile, adapter):
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.terminal = Terminal()
        self.link = Envelope()
        self.namespace = dict(_settings=dict(profile=profile, max_frame=2097152),
                              get_trade_detail_data=self.terminal.details, passorder=self.terminal.place,
                              cancel=self.terminal.cancel, download_history_data=self.terminal.download)
        for name in ('market', 'account_currency', 'trade', 'entry'):
            path = Path(adapter)/'agent'/(name+'.py')
            exec(compile(path.read_bytes(), str(path), 'exec'), self.namespace)
    def start(self):
        self.worker.submit(self.namespace['init'], self.terminal).result()
        self.namespace['_link'] = self.link
        from guanheng_qmt_shm_agent.builtin_shm import HISTORY_WIRE, QUOTE_WIRE
        caps = {'history_wire': HISTORY_WIRE}
        if 'collection' in self.namespace['_settings']['profile']:
            caps['quote_wire'] = QUOTE_WIRE
        assert self.call('Ping', caps, time.monotonic()+2) == caps

    def call(self, operation, args, deadline):
        timeout = max(0, deadline-time.monotonic())
        request = dict(v=1, id=uuid4().hex, op=operation, args=args, expires_ms=int((time.time()+timeout)*1000))
        return self.worker.submit(self.exchange, request).result(timeout)

    def exchange(self, request):
        self.link.request = decode(canonical(request))
        self.link.reply = None
        self.namespace['agent_tick'](self.terminal)
        reply = self.link.reply
        assert reply['v'] == 1 and reply['id'] == request['id']
        if 'error' in reply:
            raise SourceError(reply['error'])
        return reply['result']

    def close(self):
        self.worker.submit(self.namespace['stop'], self.terminal).result()
        self.worker.shutdown()
