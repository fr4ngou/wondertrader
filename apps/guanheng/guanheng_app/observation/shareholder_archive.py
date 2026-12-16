"""重要股东交易事件的金额及参考价计算。"""

from bisect import bisect_right
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
import re
from .contracts import ObservationError

MARKETS = frozenset(('二级市场', '大宗交易', '二级市场以及大宗交易'))
REPORT_KEY = ('NOTICE_DATE', 'SECURITY_CODE', 'HOLDER_NAME', 'END_DATE', 'START_DATE', 'CHANGE_NUM_SYMBOL', 'MARKET', 'EITIME')


METRIC = 'shareholder.net.ashare'


INDEXES = {'000985.SH': 'csi_close', '000001.SH': 'sse_close', '399006.SZ': 'chinext_close', '000688.SH': 'star_close'}


DAY = timedelta(days=1)


FIRST = date(2018, 1, 1)


def _check_event(condition, detail):
    if not condition:
        raise ObservationError('shareholder_capture_invalid', detail, 422)


def _date(value):
    return date.fromisoformat(value[:10])


def positive_price(value):
    if value is None:
        return None
    number = Decimal(str(value))
    return number if number.is_finite() and number > 0 else None


def report_price(event):
    """返回公告成交均价和来源历史参考价，均以人民币元/股计。"""
    average = positive_price(event['TRADE_AVERAGE_PRICE'])
    return average, positive_price(event['CLOSE_PRICE']) if average is None else None


def _reference_close(stocks, code, trade_day):
    dates, closes = stocks.get(code, ((), {}))
    index = bisect_right(dates, trade_day.isoformat()) - 1
    if index >= 0 and trade_day - date.fromisoformat(dates[index]) <= timedelta(days=30):
        return closes[dates[index]]
    return None


def aggregate(rows, start, end, indexes, stocks, check=lambda: None, *, excluded=()):
    """每公告日累计人民币元，估值、缺价及时间冲突按笔单列。"""
    daily = defaultdict(lambda: dict(net_amount_cny=Decimal(0), priced_trade_count=0,
        estimated_count=0, unpriced_count=0, timing_conflict_count=0, issuer_excluded_count=0))
    unmatched = set(excluded)
    seen = set()
    for event in rows:
        check()
        identity = tuple(event[key] for key in REPORT_KEY)
        _check_event(identity not in seen, '股东公告原始分页身份重复')
        seen.add(identity)
        code = event['SECURITY_CODE']
        _check_event(re.fullmatch(r'(?:00|30|60|68|83|92)\d{4}', code) is not None and event['MARKET'] in MARKETS,
              '股东公告出现未登记的A股代码或成交方式')
        day, trade_day = _date(event['NOTICE_DATE']), _date(event['TRADE_DATE'])
        quantity = Decimal(str(event['CHANGE_NUM_SYMBOL']))
        _check_event(quantity.is_finite() and quantity != 0 and abs(quantity) == Decimal(str(event['CHANGE_NUM']))
              and event['DIRECTION'] == ('减持' if quantity < 0 else '增持'), '股东公告股份数量和方向不一致')
        values = daily[day]
        correction = day.isoformat(), code, event['HOLDER_NAME'], quantity
        if correction in unmatched:
            unmatched.remove(correction)
            values['issuer_excluded_count'] += 1
            continue
        if trade_day > day:
            values['timing_conflict_count'] += 1
            continue
        price, reference = report_price(event)
        if price is not None:
            values['priced_trade_count'] += 1
        else:
            price = reference or _reference_close(stocks, code, trade_day)
            values['estimated_count' if price is not None else 'unpriced_count'] += 1
        if price is not None:
            values['net_amount_cny'] += quantity * price * 10_000
    _check_event(not unmatched, '证券公告校正与来源数据身份不匹配')
    result = []
    for offset in range((end - start).days + 1):
        day = start + offset * DAY
        key = day.isoformat()
        values = daily[day]
        values['net_amount_cny'] = float(values['net_amount_cny'])
        for symbol, field in INDEXES.items():
            value = indexes[symbol].get(key)
            values[field] = float(value) if value is not None else None
        result.append(dict(date=key, **values))
    return result


def definition():
    labels = {
        'date': ('公告日', '日期'), 'net_amount_cny': ('可计价净增持额', '元'),
        'priced_trade_count': ('成交均价计价', '笔'), 'estimated_count': ('历史收盘价估算', '笔'),
        'unpriced_count': ('缺少合格历史价格', '笔'), 'timing_conflict_count': ('变动日期晚于公告日待核', '笔'),
        'issuer_excluded_count': ('据公司公告核除的非交易变动', '笔'),
        'csi_close': ('中证全指', '指数点'), 'sse_close': ('上证指数', '指数点'),
        'chinext_close': ('创业板指', '指数点'), 'star_close': ('科创50', '指数点'),
    }
    formula = '有成交均价按均价乘变动股数；缺失时用历史收盘价估算。周度净减持为日净增持求和后取反。'
    reading = '按东方财富 Choice 股东增减持明细公告日汇总二级市场及大宗交易，保留估算和缺价计数。'
    return dict(id=METRIC, board='executive', label='重要股东净减持 · 沪深北', default_preset='all',
        frequency='自然日公告 · 按周汇总', source='东方财富 Choice 股东增减持明细及指数行情',
        source_url='https://data.eastmoney.com/executive/gdzjc.html', unit='元', parameters=False,
        definition_version=METRIC+'/1', primary_field='net_amount_cny',
        field_schema={key: dict(label=label, unit=unit) for key, (label, unit) in labels.items()},
        lines=[dict(key='net_amount_cny', name='可计价净增持额', unit='元', color='#80a5cf',
                    panel='main', shown=True, formula=formula, reading=reading)],
        formula=formula, reading=reading, limitations=[
            '成交均价缺失时使用来源历史参考价，或交易截止日及其之前30日内最后未复权收盘价估算。',
            '缺少合格历史价格时金额不计入小计；日期冲突、据公司公告核除的非交易变动单列。历史当时可得性未知。',
        ])
