"""观衡管理器使用的归档时间和 WT 合约资料解析函数。"""
import json
import re

from proxy.collection_profile import STOCK_OR_ETF

EXCHANGE = {'SH': 'SSE', 'SZ': 'SZSE'}
DEFAULT_ARCHIVE_TIME = '16:00'


def parse_archive_time(value=DEFAULT_ARCHIVE_TIME, *, label='盘后归档时间'):
    text = (value or DEFAULT_ARCHIVE_TIME).strip()
    match = re.fullmatch(r'([01][0-9]|2[0-3]):([0-5][0-9])', text)
    if not match:
        raise ValueError(f'{label}格式必须为 HH:MM（例如 16:00）')
    hour, minute = int(match.group(1)), int(match.group(2))
    hhmm = hour * 100 + minute
    if not (1530 <= hhmm <= 2359):
        raise ValueError(f'{label}必须设在 15:30–23:59 之间（避开交易时段及收盘刷盘窗口）')
    return f'{hour:02d}:{minute:02d}', hour, minute, hhmm


def read_contracts(path):
    data = path.read_bytes()
    try:
        return json.loads(data)
    except UnicodeDecodeError:
        return json.loads(data.decode('gb18030'))


def stock_scope(contracts):
    return sorted(f'{code}.{suffix}' for suffix, market in EXCHANGE.items()
                  for code, row in contracts[market].items()
                  if row.get('product') in {'STK', 'ETF'} and STOCK_OR_ETF.fullmatch(f'{code}.{suffix}'))
