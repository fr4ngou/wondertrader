"""蚂蚁金融数据中港核心指数与结构指数日线备用源；只读无状态幂等补缺，不覆写主源。"""

import json
import math

from datetime import date

from .source_errors import SourceFailure

KIND = 'ant_indices'
SOURCE_ID = 'ant.indices'
TABLE = 'source.ant_indices'
ENDPOINT = '/api/v1/quote/kline-batch'
MAX_SYMBOLS_PER_REQUEST = 10

# 观衡逻辑标的到蚂蚁标准指数代码映射（2026-12-02 实盘接口核验）。
SYMBOLS = {
    'sh000001': '1A0001.SH',    # 上证指数，对应 market.sh000001。
    'sh000300': '1B0300.SH',    # 沪深300，对应 market.sh000300 与结构 000300。
    'sh000016': '1B0016.SH',    # 上证50，对应 market.sh000016。
    'sh000905': '1B0905.SH',    # 中证500，对应 market.sh000905。
    'sh000852': '399852.SZ',    # 中证1000，对应 market.sh000852。
    'sh000688': '1B0688.SH',    # 科创50，对应 market.sh000688 与结构 000688。
    'sz399006': '399006.SZ',    # 创业板指，对应 market.sz399006。
    'sh000985': '000985.CSI',   # 中证全指，对应 source.csi_all。
    'csi932000': '932000.CSI',  # 中证2000，对应 source.market_structure.932000。
    'hkHSI': 'HSI.HK',          # 恒生指数，对应 market.hkHSI。
    'hkHSCEI': 'HZ5014.HK',     # 恒生中国企业指数，对应 market.hkHSCEI。
    'hkHSTECH': 'HZ2083.HK',    # 恒生科技指数，对应 market.hkHSTECH。
}

ANT_TO_SYMBOL = {ant_code: symbol for symbol, ant_code in SYMBOLS.items()}
CN_MARKET_SYMBOLS = ('sh000001', 'sh000300', 'sh000016', 'sh000905', 'sh000852', 'sh000688', 'sz399006')
HK_MARKET_SYMBOLS = ('hkHSI', 'hkHSCEI', 'hkHSTECH')
STRUCTURE_INDEX_MAP = {
    'source.market_structure.000688': 'sh000688',
    'source.market_structure.000300': 'sh000300',
    'source.market_structure.932000': 'csi932000',
}
STRUCTURE_SYMBOLS = frozenset(STRUCTURE_INDEX_MAP.values())


def is_hk(symbol):
    """判断逻辑标的是否使用港交所交易日历。"""
    return symbol.startswith('hk')


def _finite_number(value, *, positive=False):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError('nonfinite')
    if positive and value <= 0:
        raise ValueError('nonpositive')
    if not positive and value < 0:
        raise ValueError('negative')
    return float(value)


def _parse_day(value, allowed_days):
    if type(value) is not str or len(value) < 10:
        raise ValueError('date')
    day = value[:10]
    if len(value) > 10 and value[10:] not in (' 00:00:00', 'T00:00:00'):
        raise ValueError('date suffix')
    if date.fromisoformat(day).isoformat() != day or day not in allowed_days:
        raise ValueError('date range')
    return day


def _valid_structure_amount(value):
    return value is not None and type(value) in (int, float) and math.isfinite(value) and value > 0


def _parse(body, expected_ant_symbols, allowed_days):
    """按相邻 meta.fields 严格解析蚂蚁日线；字段、日界、OHLC 或重复键值非法时整批拒绝。"""
    try:
        payload = json.loads(body)
        group, = payload['results']
        if payload['status'] != 'SUCCESS' or group['url'] != ENDPOINT:
            raise ValueError('envelope')
        fields = group['meta']['fields']
        if len(set(fields)) != len(fields) or not {'symbol', 'date', 'open', 'high', 'low', 'close'} <= set(fields):
            raise ValueError('fields')
        data_rows = group['data']
        if not isinstance(data_rows, list):
            raise ValueError('data')
        admitted = {}
        seen = set()
        for values in data_rows:
            if type(values) is not list or len(values) != len(fields):
                raise ValueError('row')
            row = dict(zip(fields, values))
            ant_symbol = row['symbol']
            if ant_symbol not in expected_ant_symbols:
                raise ValueError('unexpected symbol')
            day = _parse_day(row['date'], allowed_days)
            if (ant_symbol, day) in seen:
                raise ValueError('duplicate')
            seen.add((ant_symbol, day))
            opened = _finite_number(row['open'], positive=True)
            high = _finite_number(row['high'], positive=True)
            low = _finite_number(row['low'], positive=True)
            closed = _finite_number(row['close'], positive=True)
            if low > min(opened, closed) or max(opened, closed) > high:
                raise ValueError('ohlc')
            volume = None if row.get('volume') is None else _finite_number(row['volume'])
            amount = None if row.get('amount') is None else _finite_number(row['amount'])
            logical = ANT_TO_SYMBOL[ant_symbol]
            if logical in STRUCTURE_SYMBOLS and not _valid_structure_amount(amount):
                amount = None
            admitted[(day, logical)] = dict(
                symbol=logical,      # 观衡逻辑指数标识，如 sh000001 / hkHSI。
                open=opened,         # 不复权开盘点位，指数点。
                high=high,           # 不复权最高点位，指数点。
                low=low,             # 不复权最低点位，指数点。
                close=closed,        # 不复权收盘点位，指数点。
                volume=volume,       # 蚂蚁原始成交量（单位未核，缺省为 None）。
                amount=amount,       # 蚂蚁原始成交额（CNY/HKD 元，缺省为 None）。
            )
        return admitted
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
        raise SourceFailure('ant_indices_response_invalid') from None


def overlay_tables(tables, *, changed=None, added_dates=None):
    """生成主源优先的只读叠加视图，不改写持久化原源表以兼容 replace_tables。"""
    backup_rows = tables.get(TABLE, ())
    if not backup_rows:
        return dict(tables)
    by_symbol = {}
    for row in backup_rows:
        day = row['date']
        for item in row.get('items', ()):
            by_symbol.setdefault(item['symbol'], {})[day] = item
    effective = dict(tables)

    for sym in CN_MARKET_SYMBOLS:
        ant_days = by_symbol.get(sym)
        if not ant_days:
            continue
        key = 'market.' + sym
        existing = list(effective.get(key, ()))
        seen = {row['date'] for row in existing}
        additions = [
            dict(
                date=day,
                open=item['open'],
                close=item['close'],
                high=item['high'],
                low=item['low'],
                provider_volume=item.get('volume'),
                provider_volume_unit='unknown',
                available_at=None,
            )
            for day, item in ant_days.items()
            if day not in seen
        ]
        if additions:
            effective[key] = sorted([*existing, *additions], key=lambda row: row['date'])
            if changed is not None:
                changed.add(key)
            if added_dates is not None:
                added_dates.setdefault(key, set()).update(row['date'] for row in additions)

    csi_days = by_symbol.get('sh000985')
    if csi_days:
        existing = list(effective.get('source.csi_all', ()))
        seen = {row['date'] for row in existing}
        additions = [
            dict(date=day, close=item['close'], available_at=None)
            for day, item in csi_days.items()
            if day not in seen
        ]
        if additions:
            effective['source.csi_all'] = sorted([*existing, *additions], key=lambda row: row['date'])
            if changed is not None:
                changed.add('source.csi_all')
            if added_dates is not None:
                added_dates.setdefault('source.csi_all', set()).update(row['date'] for row in additions)

    for sym in HK_MARKET_SYMBOLS:
        ant_days = by_symbol.get(sym)
        if not ant_days:
            continue
        key = 'market.' + sym
        existing = list(effective.get(key, ()))
        seen = {row['date'] for row in existing}
        additions = [
            dict(
                date=day,
                open=item['open'],
                close=item['close'],
                high=item['high'],
                low=item['low'],
                provider_volume=item['amount'] if _valid_structure_amount(item.get('amount')) else None,
                provider_volume_unit='unknown',
                available_at=None,
            )
            for day, item in ant_days.items()
            if day not in seen
        ]
        if additions:
            effective[key] = sorted([*existing, *additions], key=lambda row: row['date'])
            if changed is not None:
                changed.add(key)
            if added_dates is not None:
                added_dates.setdefault(key, set()).update(row['date'] for row in additions)

    for table_name, sym in STRUCTURE_INDEX_MAP.items():
        ant_days = by_symbol.get(sym)
        if not ant_days:
            continue
        existing = {row['date']: dict(row) for row in effective.get(table_name, ())}
        touched_days = set()
        for day, item in ant_days.items():
            amount = item.get('amount')
            amount_billion = amount / 100_000_000 if _valid_structure_amount(amount) else None
            if day not in existing:
                row = dict(date=day, close=item['close'])
                if amount_billion is not None:
                    row['amount_billion'] = amount_billion
                existing[day] = row
                touched_days.add(day)
            elif table_name == 'source.market_structure.932000' and existing[day].get('amount_billion') is None and amount_billion is not None:
                existing[day]['amount_billion'] = amount_billion
                touched_days.add(day)
        if touched_days:
            effective[table_name] = [existing[day] for day in sorted(existing)]
            if changed is not None:
                changed.add(table_name)
            if added_dates is not None:
                added_dates.setdefault(table_name, set()).update(touched_days)

    return effective
