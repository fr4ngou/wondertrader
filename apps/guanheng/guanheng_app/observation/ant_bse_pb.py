"""蚂蚁北交所逐股 PB 备用输入，保留供应商字段用于对账。"""

import json
import math
import os

from .source_fetch import SourceFailure

KIND = 'ant_bse_pb'
SOURCE_ID = 'ant.bse.pb'
URL = 'https://dfdatamcpnexus-prod.antgroup-inc.cn/api/v1/common_query'
TABLE = 'source.bse_pb_backup'
ENDPOINT = '/api/v1/stock/daily-valuation-indicators'
FIELDS = ('symbol', 'trading_day', 'pb_mrq', 'pb_lf')


def _parse(body, day, symbols):
    """身份、列顺序和业务状态以相邻响应为准，空字段保留缺口。"""
    try:
        payload = json.loads(body)
        group, = payload['results']
        if payload['status'] != 'SUCCESS' or group['url'] != ENDPOINT:
            raise ValueError
        fields = group['meta']['fields']
        if len(set(fields)) != len(fields) or not set(FIELDS) <= set(fields):
            raise ValueError
        admitted = {}
        seen = set()
        for values in group['data']:
            if type(values) is not list or len(values) != len(fields):
                raise ValueError
            row = dict(zip(fields, values))
            symbol = row['symbol']
            if symbol not in symbols or symbol in seen or row['trading_day'] != day + ' 00:00:00':
                raise ValueError
            seen.add(symbol)
            values = {key: row[key] for key in ('pb_mrq', 'pb_lf')}
            if any(v is not None and (type(v) not in (int, float) or not math.isfinite(v)) for v in values.values()):
                raise ValueError
            if any(v is not None for v in values.values()):
                admitted[symbol] = dict(symbol=symbol, **values)
        return admitted
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
        raise SourceFailure('ant_pb_response_invalid') from None


def collect(fetch, source, days, previous):
    """只请求每个正式交易日缺失的证券，已存字段保持原值。"""
    symbols = set(source['symbols'])
    prior = {row['date']: row['securities'] for row in previous}
    rows = []
    missing_count = 0
    for day in days:
        fetch.budget.remaining()
        existing = {row['symbol']: row for row in prior.get(day, [])}
        missing = {s for s in symbols if s not in existing or any(
            existing[s][field] is None for field in ('pb_mrq', 'pb_lf'))}
        if not missing:
            continue
        key = os.environ.get('FINANCIAL_DATA_API_KEY', '').strip()
        if not key:
            raise SourceFailure('ant_pb_credentials_missing')
        params = dict(symbols=sorted(missing), start_date=day + ' 00:00:00',
                      end_date=day + ' 23:59:59', fields=list(FIELDS))
        body = fetch.post_private_query(source['url'], dict(mode='data',
            requests=[dict(url=ENDPOINT, params=params)]), observation_date=day, ant_api_key=key)
        data = _parse(body, day, missing)
        for symbol, row in data.items():
            old = existing.get(symbol, {})
            existing[symbol] = dict(symbol=symbol, **{
                field: old[field] if old.get(field) is not None else row[field]
                for field in ('pb_mrq', 'pb_lf')})
        missing_count += sum(s not in existing or any(existing[s][field] is None
            for field in ('pb_mrq', 'pb_lf')) for s in missing)
        if data:
            rows.append(dict(date=day, securities=[existing[s] for s in sorted(existing)]))
    return rows, missing_count
