"""观察任务共享的日期、增量合并与公开行情。"""

from datetime import date, datetime, timedelta, timezone

import httpx

from ..calculations import closed_day_cutoff
from ..calendars import cn_open_days
from ..simple_http import DEFAULT_USER_AGENT, SimpleHttpClient
from ..task_runner import TaskResult, TaskSpec

TENCENT = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'
EASTMONEY_KLINE = 'https://push2his.eastmoney.com/api/qt/stock/kline/get'
SINA_KLINE = 'https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData'


def read_rows(store, identity):
    """读取已经发布的行，首次采集时返回空历史。"""
    try:
        rows = store.read_table(identity).to_pylist()
        for row in rows:
            if isinstance(row.get('date'), date):
                row['date'] = row['date'].isoformat()
        return rows
    except FileNotFoundError:
        return []


def merge_rows(old_rows, new_rows, *, key_fields=('date',)):
    """按业务主键合并，来源缺字段时保留同日旧值。"""
    merged = {}
    for row in (*old_rows, *new_rows):
        key = tuple(str(row[field]) for field in key_fields)
        value = dict(merged.get(key, {}))
        value.update((field, item) for field, item in row.items() if item is not None or field not in value)
        if 'date' in key_fields:
            value['date'] = key[key_fields.index('date')]
        merged[key] = value
    return [merged[key] for key in sorted(merged)]


def latest_date(rows):
    """返回 ISO 日期形式的最近观察日。"""
    return max((str(row['date']) for row in rows), default=None)


def trade_days(store, first, last):
    """官方日历覆盖的日期沿用原开休市记录，缺日使用内置工作日。"""
    return cn_open_days(read_rows(store, 'source.cn_official_calendar'), first, last)


def window(store, config, identities, *, warmup=0):
    """从最早的待重采日期向前取指标预热区间，返回交易日和输出起点。"""
    end = config.end_date or closed_day_cutoff(datetime.now(timezone.utc))
    latest = [latest_date(read_rows(store, identity)) for identity in identities]
    cursor = min(day or end for day in latest)
    first = config.start_date or (date.fromisoformat(cursor) - timedelta(days=config.overlap_days)).isoformat()
    first = min(first, end)
    days = trade_days(store, (date.fromisoformat(first) - timedelta(days=warmup * 3)).isoformat(), end)
    before = [day for day in days if day < first][-warmup:] if warmup else []
    return before + [day for day in days if day >= first], first


def number(value):
    """解析公开接口数值，空字段保留原缺失含义。"""
    import math

    if value in (None, '', '-', '--', 'null'):
        return None
    result = float(str(value).replace(',', ''))
    if not math.isfinite(result):
        raise ValueError('来源数值无效')
    return result


def quotes(http, symbol, first, last, *, adjusted=False):
    """读取腾讯日线。超过 730 自然日的区间分段拉取，避免单次 640 根上限截断历史。"""
    mode = 'qfq' if adjusted else ''
    by_day = {}
    start_d = date.fromisoformat(first)
    end_d = date.fromisoformat(last)
    cur = start_d
    while cur <= end_d:
        chunk_end = min(end_d, cur + timedelta(days=729))
        s_str, e_str = cur.isoformat(), chunk_end.isoformat()
        packet = http.get_json(TENCENT, params={'param': f'{symbol},day,{s_str},{e_str},640,{mode}'})
        series = packet.get('data', {}).get(symbol, {})
        bars = (series.get('qfqday') or series.get('day')) if adjusted else series.get('day')
        for row in bars or []:
            day, opened, closed, high, low, volume, *_ = row
            if s_str <= day <= e_str:
                by_day[day] = dict(date=day, open=number(opened), close=number(closed),
                                   high=number(high), low=number(low), provider_volume=number(volume))
        cur = chunk_end + timedelta(days=1)
    rows = [by_day[day] for day in sorted(by_day)]
    if not rows:
        raise ValueError(f'腾讯日线 {symbol} 缺少 {first} 至 {last} 数据')
    return rows


def eastmoney_quotes(http, symbol, first, last, *, adjusted=False):
    """读取东财日线，成交额以元计，fqt 指定复权口径。"""
    params = dict(secid=f'{1 if symbol.startswith("sh") else 0}.{symbol[2:]}',
                  klt=101, fqt=int(adjusted), beg=first.replace('-', ''), end=last.replace('-', ''),
                  fields1='f1,f2,f3,f4,f5,f6', fields2='f51,f52,f53,f54,f55,f56,f57')
    packet = http.get_json(EASTMONEY_KLINE, params=params, headers={'Referer': 'https://quote.eastmoney.com/'})
    result = []
    for line in (packet.get('data') or {}).get('klines', []):
        day, opened, closed, high, low, volume, amount = line.split(',')
        if first <= day <= last:
            result.append(dict(date=day, open=number(opened), close=number(closed),
                               high=number(high), low=number(low), provider_volume=number(volume),
                               amount=number(amount)))
    if not result:
        raise ValueError(f'东财日线 {symbol} 缺少 {first} 至 {last} 数据')
    return result


def sina_quotes(http, symbol, first, last):
    """读取新浪普通日线作为未复权行情的第三通道兜底。"""
    packet = http.get_json(SINA_KLINE, params=dict(symbol=symbol, scale='240', ma='no', datalen='320'))
    rows = []
    if isinstance(packet, list):
        for item in packet:
            day = str(item.get('day') or '')
            if first <= day <= last:
                rows.append(dict(
                    date=day,
                    open=number(item.get('open')),
                    close=number(item.get('close')),
                    high=number(item.get('high')),
                    low=number(item.get('low')),
                    provider_volume=number(item.get('volume')),
                ))
    if not rows:
        raise ValueError(f'新浪日线 {symbol} 缺少 {first} 至 {last} 数据')
    return rows


def baostock_qfq_quotes(symbol, first, last):
    """通过 BaoStock 读取单只沪深证券的前复权收盘价，作为第三通道兜底。"""
    from .stock_pool import bs_batch

    code = f'{symbol[:2]}.{symbol[2:]}'
    res, err = bs_batch([(code, 'qfq', [code, 'date,close', first, last, 'd', '2'])], 60)
    if code in err or code not in res:
        raise ValueError(err.get(code, f'BaoStock 前复权缺少 {code}'))
    _, bars = res[code]
    rows = [dict(date=day, close=number(close)) for day, close in bars if first <= day <= last and number(close)]
    if not rows:
        raise ValueError(f'BaoStock 前复权 {code} 缺少 {first} 至 {last} 数据')
    return rows


def closes(http, symbol, first, last, *, adjusted=False):
    """提取可用于估值或收益计算的公开收盘价；腾讯与东财均异常时回退新浪未复权或 BaoStock 前复权。"""
    try:
        rows = quotes(http, symbol, first, last, adjusted=adjusted)
    except (ValueError, KeyError, httpx.HTTPError) as primary:
        try:
            rows = eastmoney_quotes(http, symbol, first, last, adjusted=adjusted)
        except Exception as backup:
            try:
                if adjusted and symbol.startswith(('sh', 'sz')):
                    rows = baostock_qfq_quotes(symbol, first, last)
                elif not adjusted and symbol.startswith(('sh', 'sz', 'bj')):
                    rows = sina_quotes(http, symbol, first, last)
                else:
                    raise ValueError(f'{primary}；备用源 {backup}') from backup
            except Exception as third:
                if str(third) == f'{primary}；备用源 {backup}':
                    raise
                raise ValueError(f'{primary}；东财 {backup}；第三通道 {third}') from third
    return {row['date']: row['close'] for row in rows if row['close'] and row['close'] > 0}


def task(store, config, identity, description, outputs, collect, *, timeout=180):
    """给单个来源添加客户端生命周期，并将成功日期并入原表。"""
    def run():
        """只读取历史；由调度器决定是否提交本次结果。"""
        with SimpleHttpClient(config.request_timeout_sec, user_agent=DEFAULT_USER_AGENT) as client:
            fresh, errors = collect(client)
        if set(fresh) - set(outputs):
            raise ValueError(f'{identity} 返回未登记的数据集')
        result = {}
        for key in outputs:
            rows = fresh.get(key)
            if rows:
                keys = ('date', 'tenor') if 'tenor' in rows[0] else ('date',)
                result[key] = merge_rows(read_rows(store, key), rows, key_fields=keys)
            else:
                errors.append(f'{key} 无可发布观察')
        return TaskResult(result, '；'.join(errors) if errors else None)

    return TaskSpec(identity, description, tuple(outputs), 86400, timeout, run)


def reference_close(http, symbol, cutoff):
    """披露的交易截止日可能是休市日，采用此前 30 天内最近的真实收盘。"""
    first = (date.fromisoformat(cutoff) - timedelta(days=30)).isoformat()
    prices = closes(http, symbol, first, cutoff)
    day = max(prices, default=None)
    return prices.get(day)
