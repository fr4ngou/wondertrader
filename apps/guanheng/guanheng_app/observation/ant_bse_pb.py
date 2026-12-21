"""蚂蚁北交所逐股 PB 备用输入，保留供应商字段用于对账。"""

import json
import math

from .source_errors import SourceFailure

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
        groups = payload['results']
        if payload['status'] != 'SUCCESS' or type(groups) is not list or not groups:
            raise ValueError
        admitted = {}
        seen = set()
        for group in groups:
            if group['url'] != ENDPOINT:
                raise ValueError
            fields = group['meta']['fields']
            if len(set(fields)) != len(fields) or not set(FIELDS) <= set(fields):
                raise ValueError
            for values in group['data']:
                if type(values) is not list or len(values) != len(fields):
                    raise ValueError
                row = dict(zip(fields, values))
                symbol = row['symbol']
                if symbol not in symbols or symbol in seen or row['trading_day'] != day + ' 00:00:00':
                    raise ValueError
                seen.add(symbol)
                vals = {key: row[key] for key in ('pb_mrq', 'pb_lf')}
                if any(v is not None and (type(v) not in (int, float) or not math.isfinite(v)) for v in vals.values()):
                    raise ValueError
                if any(v is not None for v in vals.values()):
                    admitted[symbol] = dict(symbol=symbol, **vals)
        return admitted
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
        raise SourceFailure('ant_pb_response_invalid') from None
