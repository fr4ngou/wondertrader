"""QMT 除权事件、完整性水位和 WT 原生累计因子文件。"""
from bisect import bisect_right
from dataclasses import replace
from datetime import date, datetime, time, timedelta
import json
from math import isfinite

from .bars import HistoryDeadline, SHANGHAI, day_number, from_day, milliseconds, qmt_code


FIRST_DAY = date(1990, 1, 1)
OVERLAP = timedelta(days=14)
SNAPSHOT = 'qmt-factor-events.json'
WT_FILE = 'adjfactors.json'


def query_events(sdk, code, first, through):
    from qmt.proxy.v1.history_pb2 import HistoryQuery

    start, end = (milliseconds(datetime.combine(d, time.min, SHANGHAI))
                  for d in (first, through + timedelta(days=1)))
    if start >= end or first < FIRST_DAY:
        raise ValueError('复权事件查询窗口无效')
    request = HistoryQuery()
    request.instrument.stock_code = qmt_code(code)
    request.range.start_ms, request.range.end_ms = start, end
    covered, tokens, version, rows = start, set(), None, []
    while True:
        page = sdk.history.QueryAdjustmentFactors(request, timeout=sdk.timeout)
        info = page.info
        left, right = info.scanned.start_ms, info.scanned.end_ms
        if (not info.source_version or version not in (None, info.source_version) or info.gaps
                or not start <= left <= covered < right <= end):
            raise ValueError(f'{code} 复权事件分页不完整或来源版本变化')
        covered, version = right, info.source_version
        for row in page.factors:
            day, factor = row.effective_day, row.source_factor
            if (not first <= from_day(day) <= through or (rows and day <= rows[-1][0])
                    or not isfinite(factor) or factor <= 0):
                raise ValueError(f'{code} 复权事件日期或系数无效')
            rows.append([day, factor])
        token = info.next_page_token
        if not token:
            if covered != end:
                raise ValueError(f'{code} 复权事件缺少末页')
            return rows, version
        if token in tokens:
            raise ValueError(f'{code} 复权事件续页令牌重复')
        tokens.add(token)
        request.page_token = token


def revisions(sdk, codes, previous, through, stop=lambda: False):
    """首次按证券读取全量，随后重读最近两周并替换该窗口，保留已成功的水位。"""
    import grpc

    result, errors = dict(previous), {}
    cutoff = day_number(through)
    for code in codes:
        if stop():
            break
        old = previous.get(code)
        if old and old['through'] >= cutoff:
            continue
        first = max(FIRST_DAY, from_day(old['through']) - OVERLAP) if old else FIRST_DAY
        try:
            events, version = query_events(sdk, code, first, through)
            prefix = [row for row in old['events'] if row[0] < day_number(first)] if old else []
            record = {'through': cutoff, 'source_version': version, 'events': prefix + events}
            wt_rows(record, cutoff)  # 核验累计结果，失败时保留上次记录。
            result[code] = record
        except HistoryDeadline:
            errors[code] = 'DEADLINE_EXCEEDED'
            break
        except (grpc.RpcError, ValueError, OverflowError) as error:
            errors[code] = error.code().name if isinstance(error, grpc.RpcError) else type(error).__name__
            if errors[code] in {'UNAVAILABLE', 'DEADLINE_EXCEEDED', 'RESOURCE_EXHAUSTED', 'PERMISSION_DENIED'}:
                break
    return result, errors


def wt_rows(record, cutoff):
    if type(record['through']) is not int or record['through'] < cutoff:
        raise ValueError('复权事件尚未同步到所需交易日')
    previous, cumulative, rows = day_number(FIRST_DAY) - 1, 1., []
    for day, ratio in record['events']:
        if (type(day) is not int or not previous < day <= record['through']
                or type(ratio) not in (int, float) or not isfinite(ratio) or ratio <= 0):
            raise ValueError('复权事件文件日期或系数无效')
        from_day(day)
        previous = day
        if day <= cutoff:
            cumulative *= ratio
            if not isfinite(cumulative) or cumulative <= 0:
                raise ValueError('累计复权因子超出范围')
            rows.append({'date': day, 'factor': cumulative})
    return rows


def wt_document(records, cutoff=None):
    result = {}
    for code, record in sorted(records.items()):
        qmt_code(code)
        exchange, product, symbol = code.split('.')
        rows = wt_rows(record, record['through'] if cutoff is None else cutoff)
        result.setdefault(exchange, {})[f'{product}.{symbol}'] = rows
    return result


def adjust_prices(rows, *, forward):
    """按 WT 累计因子定义调整 OHLC，成交量、成交额维持原价序列口径。"""
    days = [row['date'] for row in rows]
    factors = [1., *(row['factor'] for row in rows)]
    basis = factors[-1] if forward else 1.

    def adjust(bar):
        ratio = factors[bisect_right(days, day_number(bar.time.date()))] / basis
        return replace(bar, open=bar.open*ratio, high=bar.high*ratio, low=bar.low*ratio, close=bar.close*ratio)

    return adjust


def read_snapshot(root):
    value = json.loads((root / SNAPSHOT).read_bytes())
    if value['schema'] != 1 or not value['source_id'] or not isinstance(value['records'], dict):
        raise ValueError('复权事件文件版本或来源无效')
    return value
