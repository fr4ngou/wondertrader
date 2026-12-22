# -*- coding: utf-8 -*-
"""QMT 内置 Python 3.6 的行情与资料边界。生成器将此正文放在策略私有命名空间。"""
import math
import struct
import re
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

_PRODUCT_CODES = {'STOCK': re.compile(r'6[08][0-9]{4}\.SH|[03]0[0-9]{4}\.SZ'),
                  'ETF': re.compile(r'5[123568][0-9]{4}\.SH|15[0-9]{4}\.SZ')}
_SH = timezone(timedelta(hours=8))
_BAR = ('time', 'open', 'high', 'low', 'close', 'volume', 'amount')
_SUSPENSION_FIELDS = ('time', 'suspendFlag')
_PERIOD = {'1d': 86400000, '1m': 60000, '5m': 300000}
_BATCH_DAYS = {'1d': 731, '1m': 90, '5m': 366}
_BATCH_ROWS = {'1d': 1, '1m': 240, '5m': 48}


class SourceFault(Exception):
    pass


def require(value, code='INVALID_ARGUMENT'):
    if not value:
        raise SourceFault(code)


def symbol(code):
    require(isinstance(code, str) and re.fullmatch(r'[0-9]{6}\.(SH|SZ)', code))
    return code


def local_time(ms):
    return datetime.fromtimestamp(ms / 1000., _SH)


def day_number(dt):
    return dt.year * 10000 + dt.month * 100 + dt.day


def day_start(dt):
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


def qty(raw, scale):
    value = float(raw) * scale
    require(math.isfinite(value) and value.is_integer() and 0 <= value < 2**53, 'DATA_LOSS')
    return int(value)


def num(raw):
    value = float(raw)
    require(math.isfinite(value) and value >= 0, 'DATA_LOSS')
    return value


def source_day(value):
    stamp = str(value)
    require(len(stamp) == 8 and stamp.isdigit(), 'DATA_LOSS')
    return datetime(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:]), tzinfo=_SH)


def instrument_day(value):
    """终端的上市、退市日期可能带哨兵，无有效日期时保留证券。"""
    stamp = str(value)
    if len(stamp) != 8 or not re.fullmatch('[0-9]{8}', stamp) or not '19901201' <= stamp < '20990101':
        return None
    try:
        return day_number(source_day(stamp))
    except ValueError:
        return None


def calendar_date(value):
    """归一化行情终端的 YYYYMMDD、日期时间文本及 Unix 毫秒交易日。"""
    if type(value) is datetime:
        return day_number(value.astimezone(_SH) if value.tzinfo else value)
    stamp = str(value)
    if re.fullmatch(r'[0-9]{8}', stamp):
        return day_number(source_day(stamp))
    if re.fullmatch(r'[0-9]{13}', stamp):
        return day_number(local_time(int(stamp)))
    if re.fullmatch(r'[0-9]{14}', stamp):
        # 内置 Python 的冻结环境无法懒加载日期解析模块，同时校验时分秒。
        day = source_day(stamp[:8])
        return day_number(day.replace(hour=int(stamp[8:10]), minute=int(stamp[10:12]), second=int(stamp[12:])))
    if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', stamp):
        return day_number(source_day(stamp.replace('-', '')))
    raise SourceFault('DATA_LOSS')


def calendar_rows(values, first, last):
    require(isinstance(values, (list, tuple)), 'DATA_LOSS')
    days = frozenset(calendar_date(d) for d in values)
    require(all(first <= d <= last for d in days), 'DATA_LOSS')
    return days


# 内置 Python 3.6 无需安装 protobuf。字段号与 history.proto 的 Bar、
# InstrumentBars 和 common.proto 的 Instrument 对齐，测试使用生成桩交叉解码。
_PRICES = struct.Struct('<BdBdBdBdB')
_AMOUNT = struct.Struct('<Bd')


def _varint(value):
    require(0 <= value < 2**64, 'DATA_LOSS')
    result = bytearray()
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def _field(tag, data):
    return tag + _varint(len(data)) + data


def _encode_bars(code, rows, period, tag):
    skip_open = period in ('1m', '5m') and any(p.fullmatch(code) for p in _PRODUCT_CODES.values())
    parts = []
    for stamp, opening, high, low, close, volume, amount_value in rows:
        # 上海 09:30 等于 UTC 01:30，开盘占位行可以为零价格。
        if skip_open and stamp % 86400000 == 5400000:
            continue
        require(0 < low <= min(opening, close) <= max(opening, close) <= high, 'DATA_LOSS')
        bar = (b'\x08' + _varint(stamp // 1000)
               + _PRICES.pack(17, opening, 25, high, 33, low, 41, close, 48)
               + _varint(volume) + _AMOUNT.pack(57, amount_value))
        parts.append(_field(tag, bar))
    return b''.join(parts)


def encode_bar_response(codes, groups, period, shape):
    if shape == 'single':
        require(len(codes) == 1)
        return _encode_bars(codes[0], groups[codes[0]], period, b'\x0a')
    require(shape == 'batch')
    parts = []
    for code in codes:
        instrument = _field(b'\x0a', _field(b'\x1a', code.encode('ascii')))
        parts.append(_field(b'\x0a', instrument + _encode_bars(code, groups[code], period, b'\x12')))
    return b''.join(parts)


class Source:
    def __init__(self, context, profile, injected):
        self.context, self.cfg, self.api = context, profile, injected
        self.owner = threading.get_ident()
        self.handles = {}  # 终端线程独占的原生句柄，退订失败时保留以便重试。
        self.quote_tokens = {}  # 锁内按证券发布的本次注册身份，拒收已退出注册的延迟回调。
        self.collection = profile.get('collection')
        self.collection_symbols = frozenset()  # 锁内发布当前全推回调实际允许入队的证券。
        self.collection_markets = frozenset()
        self.explicit_symbols = frozenset()
        self.catalog_scan = None
        self.catalog_day = None
        self.catalog_codes = frozenset()
        self.collection_token = None  # 全推回调身份；锁内读写。
        self.collection_handle = None  # 原 QMT owner 线程独占。
        self.events = deque()
        self.lock = threading.Lock()
        self.lost = False
        self.index_calendar = {}
        self.calendar_attempts = set()
        self.calendar_logs = set()
        self.collection_gap = None

    def call(self, operation, args):
        require(threading.get_ident() == self.owner, 'FAILED_PRECONDITION')
        if operation == 'Ping':
            return {}
        if operation == 'QueryDailySuspensions':
            # 与批量 K 线一样继承配对已有的历史行情权限。
            require('QueryBars' in self.cfg['operations'], 'PERMISSION_DENIED')
            return self.daily_suspensions(args)
        require(operation in self.cfg['operations'], 'PERMISSION_DENIED')
        if self.collection is not None and operation == 'QueryAdjustmentFactors':
            self._authorize_collection({symbol(args['code'])})
        return self.handlers()[operation](args)

    def handlers(self):
        return {'QueryBars': self.bars, 'QueryTicks': self.ticks, 'QueryAdjustmentFactors': self.factors,
                'GetInstrument': self.instrument, 'ListInstruments': self.list_instruments,
                'GetTradingDays': self.calendar, 'GetSnapshot': self.snapshot,
                'SetSymbols': self.subscribe, 'PollQuotes': self.poll}

    def calendar_log(self, method, market, rows, bounds):
        if (method, market) not in self.calendar_logs:
            self.calendar_logs.add((method, market))
            print('QMT Proxy calendar {} {} rows={} range={}-{}'.format(
                method, market, len(rows), bounds[0], bounds[1]))

    def prepare_index_calendar(self, context, phase):
        """券商内置接口只在 after_init、handlebar 有效，定时器读取已取得的日期快照。"""
        if 'GetTradingDays' not in self.cfg['operations'] or phase in self.calendar_attempts:
            return
        self.calendar_attempts.add(phase)
        getter = getattr(context, 'get_trading_dates', None)
        if not callable(getter):
            return
        for market, bounds in self.cfg['calendar_coverage'].items():
            if market in self.index_calendar:
                continue
            index = {'SH': '000001.SH', 'SZ': '399001.SZ'}[market]
            first, last = bounds
            count = (source_day(last) - source_day(first)).days + 1
            try:
                dates = calendar_rows(getter(index, str(first), str(last), count, '1d'), first, last)
            except Exception:
                self.calendar_log('get_trading_dates/unavailable', market, (), bounds)
                continue
            if dates:
                self.index_calendar[market] = dates
            self.calendar_log('get_trading_dates', market, dates, bounds)

    def calendar(self, args):
        market, first, last = args['exchange'], args['first_day'], args['last_day']
        require(market in ('SH', 'SZ') and source_day(first) <= source_day(last))
        packet = args.get('calendar')
        if packet is not None:
            require(re.fullmatch('[0-9a-f]{64}', packet['version']), 'FAILED_PRECONDITION')
            bounds = packet['bounds']
            require(bounds[0] <= first <= last <= bounds[1], 'FAILED_PRECONDITION')
            closures = set(packet['holidays'])
            current, end = source_day(first), source_day(last)
            expected = []
            while current <= end:
                if current.weekday() < 5 and day_number(current) not in closures:
                    expected.append(day_number(current))
                current += timedelta(days=1)
            return {'days': expected}
        bounds = self.cfg['calendar_coverage'][market]
        require(bounds[0] <= first <= last <= bounds[1], 'FAILED_PRECONDITION')
        getter = self.api.get('get_trading_calendar') or getattr(self.context, 'get_trading_calendar', None)
        if callable(getter):
            try:
                supplied = getter(market, str(first), str(last))
            except (AttributeError, NotImplementedError, RuntimeError):
                supplied = None
            if supplied is not None:
                days = calendar_rows(supplied, first, last)
                self.calendar_log('get_trading_calendar', market, days, (first, last))
                if days:
                    return {'days': sorted(days)}
        # 基准指数的缺 K 线不能证明休市；周末及已核准的交易所工作日休市可为空。
        holidays = set(self.cfg.get('calendar_weekday_closures', {}).get(market, ()))
        expected = set()
        current, end = source_day(first), source_day(last)
        while current <= end:
            if current.weekday() < 5 and day_number(current) not in holidays:
                expected.add(day_number(current))
            current += timedelta(days=1)
        snapshot = self.index_calendar.get(market)
        if snapshot is None and not callable(getter):
            self.calendar_log('unavailable', market, (), (first, last))
        found = {d for d in (snapshot or ()) if first <= d <= last}
        require(found == expected, 'FAILED_PRECONDITION')
        return {'days': sorted(found)}

    def instrument(self, args):
        code = symbol(args['stock_code'])
        getter = getattr(self.context, 'get_instrument_detail', None) or self.context.get_instrumentdetail
        src = getter(code)
        require(isinstance(src, dict) and src, 'NOT_FOUND')
        require(src.get('InstrumentID') == code[:6] and src.get('ExchangeID') == code[-2:], 'DATA_LOSS')
        item = {'instrument': {'stock_code': code}}
        if src.get('InstrumentName'):
            item['name'] = src['InstrumentName']
        if src.get('PriceTick') and num(src['PriceTick']) > 0:
            item['price_tick'] = str(src['PriceTick'])
        listing = instrument_day(src.get('OpenDate'))
        expiry = instrument_day(src.get('ExpireDate'))
        if listing is not None:
            item['listing_day'] = listing
        if expiry is not None and (listing is None or expiry >= listing):
            item['delisting_day'] = expiry
        if src.get('IsTrading') in (0, 1):
            item['is_trading'] = bool(src['IsTrading'])
        if src.get('IsSuspended') in (0, 1):
            item['is_suspended'] = bool(src['IsSuspended'])
        if src.get('ProductType') not in (None, -1):
            item['source_product_type'] = int(src['ProductType'])
        return item

    def _members(self):
        # 境内股票的 ProductType 可能缺失或为 -1。只采信终端的专属品种板块，
        # 再逐只核对 InstrumentID 和 ExchangeID，禁止把“沪深基金”整体当成 ETF。
        getter = getattr(self.context, 'get_stock_list_in_sector', None)
        require(callable(getter), 'FAILED_PRECONDITION')
        members = {}
        for product, sector in (('STOCK', '沪深A股'), ('ETF', '沪深ETF')):
            rows = getter(sector)
            require(isinstance(rows, (list, tuple)) and rows, 'FAILED_PRECONDITION')
            for code in rows:
                require(isinstance(code, str) and re.fullmatch(r'[0-9]{6}\.[A-Z]{2}', code), 'DATA_LOSS')
                if not _PRODUCT_CODES[product].fullmatch(code):
                    # 明确的非目标品种（如北交所、B 股、非目标基金）跳过；跨股票/ETF 板块冲突仍报 DATA_LOSS。
                    require(not any(pattern.fullmatch(code) for pattern in _PRODUCT_CODES.values()), 'DATA_LOSS')
                    continue
                require(members.setdefault(symbol(code), product) == product, 'DATA_LOSS')
        require(len(members) <= 20000, 'RESOURCE_EXHAUSTED')
        return members

    def _listed(self, code, product):
        row = self.instrument({'stock_code': code})
        # 内置接口的非缺省 ProductType 用于期权、期货等合约，不能按外盘枚举推断沪深品种。
        if 'source_product_type' in row:
            return None
        row['product_type'] = product
        suspension = getattr(self.context, 'is_suspended_stock', None)
        if callable(suspension) and 'is_suspended' not in row:
            try:
                # 模式 1 查询当前交易日，默认模式读取当前 bar，盘前可能仍是昨日。
                status = suspension(code, 1)
            except (AttributeError, NotImplementedError, RuntimeError, TypeError):
                status = None
            if type(status) is bool:
                row['is_suspended'] = status
        return row

    def list_instruments(self, args):
        """一个 SHM 回包只读取有限份详情，留出行情轮询和其他请求的调度机会。"""
        offset = args['offset']
        require(type(offset) is int and offset >= 0)
        today = day_number(datetime.now(_SH))
        if not offset:
            self.catalog_day = None
            self.catalog_scan = None
            self.catalog_scan = (today, sorted(self._members().items()), 0, set())
        require(self.catalog_scan is not None, 'OUT_OF_RANGE')
        day, members, expected, accepted = self.catalog_scan
        require(day == today and offset == expected, 'OUT_OF_RANGE')
        end = min(offset + 256, len(members))
        rows = []
        for code, product in members[offset:end]:
            row = self._listed(code, product)
            if row is not None:
                accepted.add(code)
                rows.append(row)
        if end == len(members):
            self.catalog_day = day
            self.catalog_codes = frozenset(accepted)
            with self.lock:
                if self.collection_markets:
                    self._update_filter(self.explicit_symbols, self.collection_markets, self.catalog_codes)
            self.catalog_scan = None
        else:
            self.catalog_scan = (day, members, end, accepted)
        return {'instruments': rows, 'total': len(members), 'next_offset': end}

    def _authorize_collection(self, wanted):
        if 'symbols' in self.collection:
            require(wanted.issubset(self.collection['symbols']), 'PERMISSION_DENIED')
            return
        today = day_number(datetime.now(_SH))
        if self.catalog_day == today and wanted <= self.catalog_codes:
            return
        members = self._members()
        require(wanted <= members.keys(), 'PERMISSION_DENIED')
        for code in wanted:
            require(self._listed(code, members[code]) is not None, 'PERMISSION_DENIED')

    def market_data(self, codes, period, adjustment, fields, start, end, *, fill_data=False):
        require(end > start >= 0)
        values = self.context.get_market_data_ex(fields=list(fields), stock_code=codes, period=period,
            start_time=local_time(start).strftime('%Y%m%d%H%M%S'),
            end_time=local_time(end).strftime('%Y%m%d%H%M%S'), count=-1,
            dividend_type=adjustment, fill_data=fill_data, subscribe=False)
        require(isinstance(values, dict), 'DATA_LOSS')
        return values

    def market_rows(self, code, period, adjustment, fields, start, end):
        values = self.market_data([code], period, adjustment, fields, start, end)
        require(code in values, 'DATA_LOSS')
        return self.frame_rows(values[code], fields)

    @staticmethod
    def frame_rows(frame, fields):
        columns = list(frame.columns)
        require(len(set(columns)) == len(columns), 'DATA_LOSS')
        if len(frame):
            require(set(fields).issubset(columns), 'DATA_LOSS')
        return (dict(zip(columns, row)) for row in frame.itertuples(index=False, name=None))

    def daily_suspensions(self, args):
        code = symbol(args['code'])
        first, last = args['first_day'], args['last_day']
        require(type(first) is int and type(last) is int and 19900101 <= first <= last <= 21991231)
        lower, upper = source_day(first), source_day(last)
        require((upper - lower).days < _BATCH_DAYS['1d'])
        if self.collection is not None:
            self._authorize_collection({code})
        frames = self.market_data([code], '1d', 'none', _SUSPENSION_FIELDS, int(lower.timestamp() * 1000),
                                  int((upper + timedelta(days=1)).timestamp() * 1000) - 1000, fill_data=True)
        frame = frames.get(code)
        rows = {}
        if frame is not None:
            for row in self.frame_rows(frame, _SUSPENSION_FIELDS):
                day = calendar_date(row['time'])
                flag = row['suspendFlag']
                if first <= day <= last and not isinstance(flag, bool) and flag in (0, 1):
                    require(day not in rows, 'DATA_LOSS')
                    rows[day] = int(flag)
        return sorted(rows.items())

    def bars(self, args):
        period, adj = args['period'], args['adjustment']
        start, end = args['start_ms'], args['end_ms']
        require(0 < start < end and period in _PERIOD and adj in ('none', 'front', 'back', 'front_ratio', 'back_ratio'))
        now = int(time.time() * 1000)
        codes, cutoff, shape = args['codes'], args['as_of_ms'], args['bar_shape']
        require(isinstance(codes, list) and 1 <= len(codes) <= 16 and type(cutoff) is int and cutoff > 0)
        require(cutoff <= now, 'FAILED_PRECONDITION')
        require(shape == 'batch' or (shape == 'single' and len(codes) == 1))
        wanted = {symbol(item) for item in codes}
        require(len(wanted) == len(codes))
        if self.collection is not None:
            require(adj == 'none')
            self._authorize_collection(wanted)
        earliest, latest = local_time(start), local_time(end - 1)
        first_day, last_day = day_number(earliest), day_number(latest)
        calendars = args.get('calendars', {})
        require((latest.date() - earliest.date()).days < _BATCH_DAYS[period])
        dates = {market: self.calendar(dict(exchange=market, first_day=first_day, last_day=last_day,
                                            calendar=calendars.get(market)))['days']
                 for market in {item[-2:] for item in codes}}
        require(sum(len(dates[item[-2:]]) for item in codes) * _BATCH_ROWS[period] <= 10000, 'BAR_LIMIT')
        query_start = int(day_start(earliest).timestamp() * 1000) if period == '1d' else start
        download_end = min(end, cutoff + 1)
        if period == '1d':
            closed = local_time(cutoff)
            boundary = day_start(closed) + timedelta(days=closed.hour >= 15)
            download_end = min(end, int(boundary.timestamp() * 1000))
        if download_end > query_start:
            first = local_time(query_start).strftime('%Y%m%d%H%M%S')
            last = local_time(download_end - 1).strftime('%Y%m%d%H%M%S')
            for item in codes:
                self.check_history_deadline(args)
                self.api['download_history_data'](item, period, first, last)
        self.check_history_deadline(args)
        frames = self.market_data(codes, period, adj, _BAR, query_start, end)
        result = {}
        for item in codes:
            frame = frames.get(item)
            result[item] = self.bar_rows(frame, period, start, end, cutoff) if frame is not None else []
        return dict(shape=shape, protobuf=encode_bar_response(codes, result, period, shape))

    @staticmethod
    def check_history_deadline(args):
        expires = args.get('expires_ms')
        require(expires is None or int(time.time() * 1000) < expires, 'DEADLINE_EXCEEDED')

    def bar_rows(self, frame, period, start, end, now):
        columns = list(frame.columns)
        require(len(set(columns)) == len(columns), 'DATA_LOSS')
        if not len(frame):
            return
        require(set(_BAR).issubset(columns), 'DATA_LOSS')
        i_time, i_open, i_high, i_low, i_close, i_volume, i_amount = (columns.index(field) for field in _BAR)
        scale = self.cfg['bar_volume_scale']
        previous = 0
        for row in frame.itertuples(index=False, name=None):
            stamp = int(row[i_time])
            require(stamp > 0 and stamp % 1000 == 0, 'DATA_LOSS')
            closed_at = int(day_start(local_time(stamp)).timestamp()*1000) + 15 * 3600000 if period == '1d' else stamp
            if not start <= stamp < end or closed_at > now:
                continue
            opening, high, low, close = num(row[i_open]), num(row[i_high]), num(row[i_low]), num(row[i_close])
            require(stamp > previous, 'DATA_LOSS')
            previous = stamp
            yield stamp, opening, high, low, close, qty(row[i_volume], scale), num(row[i_amount])

    def factors(self, args):
        src = self.context.get_divid_factors(symbol(args['code']))
        require(isinstance(src, dict), 'DATA_LOSS')
        rows = []
        for key, values in src.items():
            dt = day_start(local_time(int(key)))
            stamp = int(dt.timestamp()*1000)
            if args['start_ms'] <= stamp < args['end_ms']:
                require(len(values) == 7 and num(values[6]) > 0, 'DATA_LOSS')
                rows.append({'effective_day': day_number(dt), 'source_factor': float(values[6])})
        rows.sort(key=lambda row: row['effective_day'])
        require(len({v['effective_day'] for v in rows}) == len(rows), 'DATA_LOSS')
        return rows

    def tick(self, code, row, scale):
        require(isinstance(row, dict), 'DATA_LOSS')
        stamp = int(row['time'])
        item = dict(instrument={'stock_code': code}, time_ms=stamp, trading_day=day_number(local_time(stamp)),
                    volume=qty(row['volume'], scale), amount=num(row['amount']))
        for key, field in (('last', 'lastPrice'), ('open','open'), ('low','low'), ('high','high'), ('previous_close','lastClose')):
            item[key] = num(row[field])
        for side, prefix in (('asks', 'ask'), ('bids', 'bid')):
            prices, sizes = row.get(prefix+'Price'), row.get(prefix+'Vol')
            require((prices is None) == (sizes is None), 'DATA_LOSS')
            if prices is not None:
                require(len(prices) == len(sizes), 'DATA_LOSS')
                levels = []
                for price, quantity in zip(prices, sizes):
                    price = float(price)
                    if price <= 0:
                        break
                    levels.append({'price': num(price), 'quantity': qty(quantity, scale)})
                item[side] = {'levels': levels}
        return item

    def ticks(self, args):
        code, start, end = symbol(args['code']), args['start_ms'], args['end_ms']
        rows = self.market_rows(code, 'tick', 'none', (), start, end)
        return [self.tick(code, r, self.cfg['tick_volume_scale']) for r in rows if start <= int(r['time']) < end]

    def snapshot(self, args):
        codes = [symbol(c) for c in args['codes']]
        require(codes and len(set(codes)) == len(codes))
        data = self.context.get_full_tick(stock_code=codes)
        require(isinstance(data, dict), 'DATA_LOSS')
        return {'ticks': [self.tick(c, data[c], self.cfg['tick_volume_scale']) for c in codes if data.get(c)],
                'unavailable': [{'stock_code': c} for c in codes if not data.get(c)]}

    def on_quote(self, code, token, data):
        with self.lock:
            if self.quote_tokens.get(code) is not token:
                return
            if isinstance(data, dict):
                self._queue_quotes(code, data.get(code, ()))

    def _mark_collection_gap(self):
        if self.collection is not None and self.collection_gap != 'raise_next':
            self.collection_gap = 'deliver_then_gap'

    def _queue_quotes(self, code, rows):
        for row in rows if isinstance(rows, (list, tuple)) else [rows]:
            try:
                tick = self.tick(code, row, self.cfg['tick_volume_scale'])
            except (SourceFault, KeyError, TypeError, ValueError, OverflowError, OSError):
                self._mark_collection_gap()
                continue
            if len(self.events) >= self.cfg['max_quote_events']:
                self.events.clear()
                self.lost = True
            self.events.append(tick)

    def _update_filter(self, explicit, markets, members):
        # 调用方持锁。按市场的订阅随终端目录刷新，自选仍限于明确请求的代码。
        allowed = explicit.union(code for code in members if code[-2:] in markets)
        if not self.collection_symbols <= allowed:
            self.events = deque(t for t in self.events if t['instrument']['stock_code'] in allowed)
        self.collection_symbols = frozenset(allowed)
        self.collection_markets = markets
        self.explicit_symbols = frozenset(explicit)

    def _collection_subscription(self, wanted, markets):
        members = ()
        if markets:
            require('symbols' not in self.collection and markets <= set(self.collection['markets']),
                    'PERMISSION_DENIED')
            members = self.catalog_codes if self.catalog_day == day_number(datetime.now(_SH)) else self._members()
        active = bool(wanted or markets)
        if wanted:
            if 'symbols' in self.collection:
                require(wanted == set(self.collection['symbols']), 'PERMISSION_DENIED')
            self._authorize_collection(wanted)
        if self.collection_handle is not None and self.collection_token is None:
            self.context.unsubscribe_quote(self.collection_handle)
            self.collection_handle = None
        with self.lock:
            self._update_filter(wanted, markets, members)
            if not active:
                self.collection_token = None
                self.events.clear()
                self.lost = False
                self.collection_gap = None
        if active and self.collection_handle is None:
            token = object()
            with self.lock:
                self.collection_token = token

            def collect(data):
                with self.lock:
                    if self.collection_token is not token:
                        return
                    if not isinstance(data, dict):
                        self._mark_collection_gap()
                        return
                    for code, rows in data.items():
                        if code in self.collection_symbols:
                            self._queue_quotes(code, rows)

            try:
                handle = self.context.subscribe_whole_quote(['SH', 'SZ'], collect)
                require(type(handle) is int and handle >= 0, 'UNAVAILABLE')
            except Exception:
                with self.lock:
                    self.collection_token = None
                    self._update_filter(set(), frozenset(), ())
                    self.events.clear()
                    self.lost = False
                    self.collection_gap = None
                raise
            self.collection_handle = handle
        if not active and self.collection_handle is not None:
            self.context.unsubscribe_quote(self.collection_handle)
            self.collection_handle = None
        return {'markets': sorted(markets)} if markets else {}

    def _retire_quotes(self, removed):
        """原子撤销回调身份及尚未交付的旧报价；保留其他证券的排队顺序。"""
        with self.lock:
            for code in removed:
                self.quote_tokens.pop(code, None)
            if not self.quote_tokens:
                self.events.clear()
                self.lost = False
            else:
                self.events = deque(t for t in self.events if t['instrument']['stock_code'] not in removed)

    def _unsubscribe(self, removed):
        if not removed:
            return
        self._retire_quotes(removed)
        failure = None
        for code in sorted(removed):
            try:
                self.context.unsubscribe_quote(self.handles[code])
            except Exception as exc:
                if failure is None:
                    failure = exc
            else:
                del self.handles[code]
        if failure is not None:
            raise failure

    def _subscribe_one(self, code):
        token = object()
        with self.lock:
            self.quote_tokens[code] = token

        # QMT 可以在返回句柄之前同步调用 callback，回调签名沿用单个行情参数。
        def callback(data):
            self.on_quote(code, token, data)

        try:
            handle = self.context.subscribe_whole_quote([code], callback)
            require(type(handle) is int and handle > 0, 'UNAVAILABLE')
        except Exception:
            self._retire_quotes({code})
            raise
        self.handles[code] = handle

    def subscribe(self, args):
        wanted = set(symbol(c) for c in args['codes'])
        requested = args.get('markets', [])
        require(isinstance(requested, list) and all(m in ('SH', 'SZ') for m in requested))
        markets = frozenset(requested)
        require(len(markets) == len(requested))
        if self.collection is not None:
            return self._collection_subscription(wanted, markets)
        require(not markets, 'PERMISSION_DENIED')
        # 同证券重新加入前先回收上次退订失败的句柄。普通替换仍先添加，再退掉旧证券。
        self._unsubscribe((wanted & self.handles.keys()) - self.quote_tokens.keys())
        for code in sorted(wanted.difference(self.handles)):
            self._subscribe_one(code)
        self._unsubscribe(self.handles.keys() - wanted)
        return {}

    def poll(self, args):
        with self.lock:
            if self.lost:
                self.events.clear()
                self.lost = False
                self.collection_gap = None
                raise SourceFault('OUT_OF_RANGE')
            if self.collection_gap == 'raise_next':
                self.collection_gap = None
                raise SourceFault('CAPTURE_ROW_GAP')
            items = [self.events.popleft() for _ in range(min(len(self.events), args['count']))]
            if self.collection_gap == 'deliver_then_gap':
                if items:
                    self.collection_gap = 'raise_next'
                else:
                    self.collection_gap = None
                    raise SourceFault('CAPTURE_ROW_GAP')
            if 'reply_slots' in args:
                # 与出队原子观测；首帧以此确定本次轮询最多还能消费多少积压。
                return {'ticks': items, 'queued_after': len(self.events)}
        return {'ticks': items}

    def reset_quotes(self):
        self.subscribe({'codes': []})
        with self.lock:
            self.events.clear()
            self.lost = False
            self.collection_gap = None

    def close(self):
        self.reset_quotes()
