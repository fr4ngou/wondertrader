"""按披露日期聚合沪深 IPO、重要股东减持与已回购金额。"""

from bisect import bisect_left
from datetime import date, timedelta
from uuid import uuid4

from .. import buyback_announced
from .common import number, read_rows, reference_close
from .eastmoney_disclosures import report_rows


def ipo_amounts(http, days):
    """以 IPO 上市日汇总沪深实际募资，东财金额由亿元转元。"""
    rows = report_rows(http, 'RPTA_APP_IPOAPPLY', days[0], days[-1], date_field='LISTING_DATE',
                       columns='SECUCODE,LISTING_DATE,TOTAL_RAISE_FUNDS,SECURITY_TYPE_CODE',
                       sort_fields=('SECUCODE',))
    amounts = dict.fromkeys(days, 0.0)
    missing = set()
    seen = set()
    for row in rows:
        day, symbol = row['LISTING_DATE'][:10], row['SECUCODE']
        if (day, symbol) in seen or day not in amounts or not symbol.endswith(('.SH', '.SZ')):
            continue
        seen.add((day, symbol))
        value = number(row['TOTAL_RAISE_FUNDS'])
        if value is None or value <= 0:
            missing.add(day)
        else:
            amounts[day] += value * 1e8
    return {day: amount for day, amount in amounts.items() if day not in missing}


def reduction_amounts(http, days, previous):
    """使用公告均价或交易日参考收盘估算沪深减持，非交易日归入下一交易日。"""
    first = (date.fromisoformat(previous) + timedelta(days=1)).isoformat()
    rows = report_rows(http, 'RPT_SHARE_HOLDER_INCREASE', first, days[-1], date_field='NOTICE_DATE',
                       sort_fields=('SECURITY_CODE', 'HOLDER_NAME', 'TRADE_DATE'))
    amounts = dict.fromkeys(days, 0.0)
    missing = set()
    seen = set()
    for row in rows:
        notice = row['NOTICE_DATE'][:10]
        symbol = row.get('SECUCODE') or ''
        code = row.get('SECURITY_CODE') or ''
        if row.get('DIRECTION') != '减持' or not code.startswith(('00', '30', '60', '68')):
            continue
        trade = str(row.get('TRADE_DATE') or '')[:10]
        identity = (notice, trade, code, row.get('HOLDER_NAME'), row.get('CHANGE_NUM'))
        if identity in seen or (trade and trade > notice):
            continue
        seen.add(identity)
        day = days[bisect_left(days, notice)]
        price = number(row.get('TRADE_AVERAGE_PRICE')) or number(row.get('CLOSE_PRICE'))
        shares = number(row.get('CHANGE_NUM'))
        if not price and trade:
            try:
                market = 'sh' if symbol.endswith('.SH') or code.startswith(('60', '68')) else 'sz'
                price = reference_close(http, market + code, trade)
            except Exception:
                missing.add(day)
        if price is None or price <= 0 or shares is None or shares <= 0:
            missing.add(day)
        else:
            amounts[day] += shares * price * 10000
    return {day: amount for day, amount in amounts.items() if day not in missing}


def buyback_query(http, days):
    """读取 Choice 查询全部返回页，按原单位和实际公告日计算。"""
    page = 1
    client_id = uuid4().hex
    rows = {}
    while True:
        body = buyback_announced.public_query(days[0], days[-1], page, client_id)
        packet = http.post_json(buyback_announced.URL, json=body,
                                headers={'Referer': 'https://www.eastmoney.com/'})
        if str(packet.get('code')) not in ('100', '201'):
            raise ValueError(f'Choice 公告回购响应 {packet.get("code")}')
        result = packet['data']['result']
        batch = result['dataList']
        rows.update((row['SECURITY_CODE'], row) for row in batch)
        if len(rows) >= result['total']:
            return buyback_announced.parse_public(result['columns'], list(rows.values()), len(rows), days)
        if not batch or len(batch) < body['pageSize']:
            raise ValueError('Choice 公告回购分页未返回其余记录')
        page += 1


def buyback_amounts(http, store, days, errors):
    """复用已有日汇总；来源未返回的日期按单日查询确认。"""
    prior = {str(row['date']): row for row in read_rows(store, buyback_announced.TABLE)
             if row.get('amount_cny') is not None and row.get('date_verified') is True}
    absent = [day for day in days if day not in prior]
    fresh = {}
    if absent:
        rows = buyback_query(http, absent)
        fresh = {row['date']: dict(row, date_verified=True) for row in rows}
        for day in absent:
            if day in fresh:
                continue
            try:
                for row in buyback_query(http, [day]):
                    fresh[day] = dict(row, date_verified=True)
            except Exception as error:
                errors.append(f'公告回购 {day} {error}')
    return {day: row['amount_cny'] for day, row in (prior | fresh).items()}, list(fresh.values())

