"""全 A 日线支持本地日分区和独立公开采集。"""

from collections import defaultdict
from math import fsum
from statistics import median

from .. import breadth_models, breadth_trends, breaknet, market_breadth, market_structure, t2108_models
from ..calculations import equal_pb
from ..stock_universe import listed_codes, shsz_listings
from .common import merge_rows, number, read_rows, task, window
from .stock_pool import bse_daily, bse_pool, bs_batch, shsz_pool

STOCK_TABLE = market_structure.STOCK_TABLE
DAY_FIELDS = ('date', 'code', 'close', 'preclose', 'volume', 'turn', 'tradestatus', 'pbMRQ', 'peTTM', 'amount')


def local_daily(config, day):
    """尝试读取配置根的单日 Parquet；按表中交易日和证券字段核对。"""
    if config.wt_daily_root is None:
        return []
    import pyarrow.parquet as pq

    candidate = config.wt_daily_root / (day + '.parquet')
    try:
        with candidate.open('rb') as stream:
            rows = pq.read_table(stream).to_pylist()
    except FileNotFoundError:
        return []
    if any(str(row.get('date')) != day or not row.get('code') for row in rows):
        raise ValueError(f'{day} 本地日线交易日或证券字段不符')
    return rows


def ao_day(http, config, days, callback, *, require_bse=True):
    """按交易日读取日线并独立交给指标计算，单日异常保留其他日。"""
    local, gaps, errors = {}, [], []
    for day in days:
        try:
            rows = local_daily(config, day)
        except Exception as error:
            rows = []
            errors.append(f'{day} 本地日线 {error}')
        if rows:
            local[day] = rows
        else:
            gaps.append(day)
    for day, rows in local.items():
        try:
            callback(day, rows, {row['code'] for row in rows}, 'WT Parquet')
        except Exception as error:
            errors.append(f'{day} 本地日线 {error}')
    if gaps:
        bse = {}
        bse_quotes = {}
        if require_bse:
            float_shares = {}
            try:
                bse = bse_pool(http, float_shares=float_shares)
            except Exception as error:
                bse = None
                errors.append(f'北交所上市股票池 {error}')
            if bse:
                try:
                    bse_quotes = bse_daily(http, float_shares)
                except Exception as error:
                    errors.append(f'北交所公开日线 {error}')
        try:
            plan = [('pool', 'listed', []), *((day, 'daily', [day]) for day in gaps)]
            batch, failures = bs_batch(plan, config.request_timeout_sec * (len(plan)+1))
            listings = shsz_listings(*batch['pool'])
        except Exception as error:
            return [*errors, f'BaoStock 日线 {error}']
        for day in gaps:
            try:
                if day in failures:
                    raise ValueError(failures[day])
                fields, bars = batch[day]
                rows = [dict(zip(fields, row)) for row in bars]
                if not rows:
                    raise ValueError('BaoStock 日批无观察')
                members = listed_codes(listings, day)
                if bse:
                    bse_members = listed_codes(bse, day)
                    members.update(bse_members)
                    local_bse = bse_quotes.get(day, {})
                    present = {row['code'] for row in rows}
                    rows.extend(row for code, row in local_bse.items() if code not in present)
                    missing = bse_members - (present | local_bse.keys())
                    if missing:
                        errors.append(f'{day} 北交所日线缺 {len(missing)} 只股票')
                provider = 'BaoStock' if bse is not None else 'BaoStock SHSZ'
                callback(day, rows, members, provider)
            except Exception as error:
                errors.append(f'{day} BaoStock {error}')
    return errors


def as_strings(rows, fields):
    """复用原广度计算的字符串表输入，保留各字段的缺失。"""
    return [[str(row[key]) if row.get(key) is not None else '' for key in fields] for row in rows]


def breadth_spec(store, config):
    """同一日线同时计算两个股票池的宽度、换手和趋势。"""
    raw = tuple(breadth_models.METRICS)
    trends = tuple(f'{name}.{scope}' for scope in ('shsz', 'ashare') for name in ('msi', 'breadth.thrust'))
    outputs = (*raw, *trends, 'pb_shsz_daily')

    def collect(http):
        """实际到达的日线才生成指标，按完整历史预热派生序列。"""
        days, _ = window(store, config, (*raw, 'pb_shsz_daily'))
        found = defaultdict(list)

        def calculate(day, rows, all_members, provider):
            """同一份股票池检查广度和换手的分母。"""
            source_codes = {row['code'] for row in rows}
            for scope in ('shsz', 'ashare'):
                if scope == 'ashare' and provider == 'BaoStock SHSZ':
                    continue
                members = {code for code in all_members if scope == 'ashare' or code.startswith(('sh.', 'sz.'))}
                if not members:
                    continue
                metrics = breadth_models.SHSZ_METRICS if scope == 'shsz' else breadth_models.ASHARE_METRICS
                picked = [r for r in rows if r['code'] in members]
                value = market_breadth.stock_day(DAY_FIELDS, as_strings(picked, DAY_FIELDS),
                                                 sorted(members), day, scope=scope)
                if scope == 'ashare':
                    value.update(known_market_count=len(members), missing_quote_count=len(members-source_codes))
                for key, definition in metrics.items():
                    if value.get(definition['primary']) is not None:
                        found[key].append(dict(date=day, **{field: value.get(field) for field in definition['keys']}))
                if scope == 'shsz' and members <= source_codes and all('pbMRQ' in r for r in picked):
                    pb = equal_pb(list(DAY_FIELDS), as_strings(picked, DAY_FIELDS), members)
                    if pb['equal_pb'] is not None:
                        found['pb_shsz_daily'].append(dict(date=day, **pb))

        errors = ao_day(http, config, days, calculate) if days else ['请求区间内无交易日']
        for scope in ('shsz', 'ashare'):
            broad, rana = ('breadth.' + scope, 'rana.' + scope)
            wide = merge_rows(read_rows(store, broad), found[broad])
            ratios = merge_rows(read_rows(store, rana), found[rana])
            if wide and ratios:
                outputs_by_day = breadth_trends.trend_rows(wide, ratios)
                for name, field in (('msi', 'msi'), ('breadth.thrust', 'breadth_thrust')):
                    found[f'{name}.{scope}'] = [row for row in outputs_by_day if row[field] is not None]
        return dict(found), errors

    return task(store, config, 'ashare_breadth', '沪深与全 A 股票涨跌广度和估值', outputs, collect, timeout=600)


def breaknet_spec(store, config):
    """按独立日线批次统计沪深三个板块的破净家数。"""
    def collect(http):
        """PB 缺失由计算口径计入缺失数，未取得日线则保留历史。"""
        days, _ = window(store, config, (breaknet.METRIC,))
        collected = []

        def calculate(day, rows, members, provider):
            """仅使用明确有 PB 字段的沪深日线。"""
            fields = ('date', 'code', 'pbMRQ')
            usable = [row for row in rows if row['code'] in members and row['code'].startswith(('sh.', 'sz.'))]
            if not any(row.get('pbMRQ') not in ('', None) for row in usable):
                raise ValueError('日线缺 PB 字段')
            collected.append(breaknet.stock_day(fields, as_strings(usable, fields), day, eligible=members))

        errors = ao_day(http, config, days, calculate, require_bse=False) if days else ['请求区间内无交易日']
        return {breaknet.METRIC: collected}, errors

    return task(store, config, 'valuation.breaknet', '沪深股票按板块破净统计', (breaknet.METRIC,), collect, timeout=600)


def structure_stock_spec(store, config):
    """独立发布全 A 个股涨跌中位数和成交额前 5% 集中度。"""
    def collect(http):
        """逐日计算，成交金额使用原人民币元字段。"""
        days, _ = window(store, config, (STOCK_TABLE,))
        collected = []

        def calculate(day, rows, members, provider):
            """收盘、前收和成交额均有效的股票进入当天横截面。"""
            pairs = []
            for row in rows:
                if row['code'] not in members:
                    continue
                amount = number(row.get('amount'))
                close, prior = number(row.get('close')), number(row.get('preclose'))
                if amount and amount > 0 and close and close > 0 and prior and prior > 0:
                    pairs.append((amount, 100*(close/prior-1)))
            if not pairs:
                raise ValueError('市场横截面缺收盘、前收或成交额')
            if provider == 'BaoStock SHSZ' or (any(code.startswith('bj.') for code in members) and not any(
                    row['code'].startswith('bj.') for row in rows)):
                raise ValueError('日线缺北交所横截面')
            amounts = sorted((amount for amount, _ in pairs), reverse=True)
            size = (len(pairs)+19)//20
            collected.append(dict(date=day, provider=provider, sample_count=len(pairs),
                                  top5_pct=100*fsum(amounts[:size])/fsum(amounts),
                                  median_return_pct=median(change for _, change in pairs)))

        errors = ao_day(http, config, days, calculate) if days else ['请求区间内无交易日']
        return {STOCK_TABLE: collected}, errors

    return task(store, config, 'structure_stock', '全 A 市场结构横截面', (STOCK_TABLE,), collect, timeout=600)


def t2108_spec(store, config):
    """独立统计 40 期前复权收盘与均线的关系。"""
    def collect(http):
        """可读前复权本地分区优先，缺失时独立请求 BaoStock 日线。"""
        days, first = window(store, config, (t2108_models.METRIC,), warmup=60)
        if not days:
            return {}, ['请求区间内无交易日']
        local = {day: local_daily(config, day) for day in days}
        series = defaultdict(dict)
        members_by_day = {}
        for day, rows in local.items():
            if rows:
                members_by_day[day] = {row['code'] for row in rows}
            for row in rows:
                price = number(row.get('qfq_close'))
                if price and price > 0:
                    series[row['code']][day] = price
        errors = []
        if any(not local[day] for day in days) or not series:
            try:
                bse = bse_pool(http)
            except Exception as error:
                return {}, [f'北交所上市股票池 {error}']
            try:
                listings = shsz_pool()
                all_listings = listings | bse
                for day in days:
                    if day >= first:
                        members_by_day[day] = listed_codes(all_listings, day)
                active = set().union(*members_by_day.values())
                plan = [(code, 'qfq', [code, 'date,close', days[0], days[-1], 'd', '2'])
                        for code in sorted(active & listings.keys())]
                settings = config.tasks.get('t2108')
                timeout = (settings.timeout_sec if settings and settings.timeout_sec else 3600)
                data, failures = bs_batch(plan, timeout - min(1, timeout / 10))
                errors.extend(f'{code} {error}' for code, error in failures.items())
                for code, (_, prices) in data.items():
                    series[code].update((day, price) for day, raw in prices if (price := number(raw)) and price > 0)
            except Exception as error:
                errors.append(f'BaoStock 前复权日线 {error}')
        rows = []
        for day in days:
            if day < first or not members_by_day.get(day):
                continue
            members = members_by_day[day]
            above = below = equal = missing = insufficient = 0
            for code in members:
                prices = series.get(code, {})
                if day not in prices:
                    missing += 1
                    continue
                recent = [prices[date] for date in sorted(prices) if date <= day][-40:]
                if len(recent) < 40:
                    insufficient += 1
                    continue
                comparison = prices[day]*40 - fsum(recent)
                above += comparison > 0
                below += comparison < 0
                equal += comparison == 0
            count = above + below + equal
            if count:
                rows.append(dict(date=day, above_sma40_pct=100*above/count,
                    market_above_sma40_pct=100*above/count if count == len(members) else None,
                    above_count=above, below_count=below, equal_count=equal,
                    market_count=len(members), eligible_count=count, missing_count=missing,
                    insufficient_count=insufficient, coverage_pct=100*count/len(members),
                    confirmed_market_lower_bound_pct=100*above/len(members),
                    method_version='t2108.ashare/2', source_kind='public_or_local_qfq'))
                if missing:
                    errors.append(f'{day} {missing} 只股票缺前复权交易日线')
        return {t2108_models.METRIC: rows}, errors

    return task(store, config, 't2108', '全 A 收盘在 40 期均线上方的比例', (t2108_models.METRIC,), collect, timeout=3600)
