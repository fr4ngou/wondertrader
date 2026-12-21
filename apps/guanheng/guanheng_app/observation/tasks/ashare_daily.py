"""全 A 日线支持本地日分区和独立公开采集。"""

from collections import defaultdict
from contextlib import suppress
from datetime import date, datetime, timezone
import json
from math import fsum
import os
from pathlib import Path
from statistics import median
from threading import Lock
from uuid import uuid4

from .. import breadth_models, breadth_trends, breaknet, market_breadth, market_structure, t2108_models
from ..calculations import closed_day_cutoff, equal_pb
from ..stock_universe import listed_codes, shsz_listings
from .common import merge_rows, number, read_rows, task, window
from .stock_pool import ant_bse_history, bse_daily, bse_pool, bse_sina_history, bs_batch

STOCK_TABLE = market_structure.STOCK_TABLE
DAY_FIELDS = ('date', 'code', 'close', 'preclose', 'volume', 'turn', 'tradestatus', 'pbMRQ', 'peTTM', 'amount')
_CACHE_GUARD = Lock()
_POOLS_LOCK = Lock()
_DAY_LOCKS = {}


def _day_lock(day):
    """同一交易日的缓存读写共用一把锁，避免多个任务重复抓同一天全市场日线。"""
    with _CACHE_GUARD:
        lock = _DAY_LOCKS.get(day)
        if lock is None:
            lock = Lock()
            _DAY_LOCKS[day] = lock
        return lock


def _cache_dir(store):
    """返回可写的日线共享缓存目录；只读上下文不创建。"""
    if store is None or getattr(store, '_read_only', False):
        return None
    directory = Path(store.root) / 'daily_cache'
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _read_cached_day(store, day):
    """读取已缓存的跨任务全市场日线 Parquet。"""
    if store is None:
        return []
    candidate = Path(store.root) / 'daily_cache' / f'{day}.parquet'
    if not candidate.is_file():
        return []
    import pyarrow.parquet as pq

    with candidate.open('rb') as stream:
        rows = pq.read_table(stream).to_pylist()
    for row in rows:
        if isinstance(row.get('date'), date):
            row['date'] = row['date'].isoformat()
    return rows


def _write_cached_day(store, day, rows):
    """原子替换单日全市场日线缓存文件，确保不会留下半截 Parquet。"""
    directory = _cache_dir(store)
    if directory is None or not rows:
        return
    import pyarrow as pa
    import pyarrow.parquet as pq

    target = directory / f'{day}.parquet'
    tmp = directory / f'.{day}.{uuid4().hex}.tmp'
    fields = dict.fromkeys(key for row in rows for key in row)
    table = pa.Table.from_pylist(
        [{key: ('' if row.get(key) is None else str(row.get(key))) for key in fields} for row in rows]
    )
    try:
        pq.write_table(table, tmp)
        os.replace(tmp, target)
    finally:
        with suppress(OSError):
            tmp.unlink()


def _load_pools(http, config, store, ref_day, *, require_bse=True, errors=None):
    """加载沪深与北交所股票池并按最近截止日缓存在 daily_cache/pools.json。"""
    with _POOLS_LOCK:
        directory = _cache_dir(store)
        pools_file = directory / 'pools.json' if directory else None
        today_tag = max(ref_day, closed_day_cutoff(datetime.now(timezone.utc)))
        cached = {}
        if pools_file and pools_file.is_file():
            with suppress(Exception):
                cached = json.loads(pools_file.read_text(encoding='utf-8'))
        if cached.get('tag') == today_tag and cached.get('shsz'):
            shsz = {k: tuple(v) for k, v in cached['shsz'].items()}
            bse = {k: tuple(v) for k, v in cached.get('bse', {}).items()} if require_bse else {}
            if not require_bse or bse:
                return shsz, bse, cached.get('float_shares', {})

        shsz = {}
        if cached.get('tag') == today_tag and cached.get('shsz'):
            shsz = {k: tuple(v) for k, v in cached['shsz'].items()}
        else:
            batch, failures = bs_batch([('pool', 'listed', [])], max(120, config.request_timeout_sec * 4))
            if 'pool' in failures:
                raise ValueError(failures['pool'])
            shsz = shsz_listings(*batch['pool'])

        bse = None
        float_shares = {}
        if require_bse:
            try:
                bse = bse_pool(http, float_shares=float_shares)
            except Exception as error:
                bse = None
                if errors is not None:
                    errors.append(f'北交所上市股票池 {error}')

        if pools_file and shsz:
            payload = {
                'tag': today_tag,
                'shsz': {k: list(v) for k, v in shsz.items()},
                'bse': {k: list(v) for k, v in (bse or {}).items()},
                'float_shares': {k: [v[0], float(v[1])] for k, v in float_shares.items()},
            }
            tmp = pools_file.with_name(f'.pools.{uuid4().hex}.tmp')
            try:
                tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
                os.replace(tmp, pools_file)
            finally:
                with suppress(OSError):
                    tmp.unlink()
        return shsz, bse, float_shares


def reconstruct_qfq(series_by_code):
    """根据每日收盘与次日开盘前收的比值，从最近一日倒推前复权收盘价。"""
    adjusted = {}
    for code, bars in series_by_code.items():
        factor = 1.0
        result = {}
        prev_preclose = None
        for day in sorted(bars, reverse=True):
            close, preclose = bars[day]
            if not close or close <= 0:
                continue
            if prev_preclose is not None and prev_preclose > 0:
                factor *= prev_preclose / close
            result[day] = close * factor
            prev_preclose = preclose
        if result:
            adjusted[code] = result
    return adjusted


def _fetch_one_day(day, timeout):
    """独立拉取单个交易日全沪深日线，避免多天串在同一连接上触发整体超时。"""
    batch, failures = bs_batch([(day, 'daily', [day])], timeout)
    if day in failures:
        raise ValueError(failures[day])
    fields, bars = batch[day]
    rows = [dict(zip(fields, row)) for row in bars]
    if not rows:
        raise ValueError('BaoStock 日批无观察')
    return rows


def _ensure_cached_days(http, config, store, days, *, require_bse=True, errors=None):
    """确保待读日期进入共享日线缓存并返回 listings 及逐日行数据。"""
    local_errors = [] if errors is None else errors
    shsz, bse, float_shares = _load_pools(http, config, store, days[-1], require_bse=require_bse, errors=local_errors)

    need_shsz = []
    need_bse = []
    ready = {}
    for day in days:
        with _day_lock(day):
            cached = _read_cached_day(store, day)
        if cached:
            ready[day] = cached
            if require_bse and bse:
                bj_rows = [row for row in cached if row['code'].startswith('bj.')]
                if not bj_rows or any(
                    str(row.get('tradestatus')) == '1' and (
                        row.get('turn') in ('', None) or row.get('amount') in ('', None)
                    )
                    for row in bj_rows
                ):
                    need_bse.append(day)
        else:
            need_shsz.append(day)
            if require_bse and bse:
                need_bse.append(day)

    bse_quotes = {}
    if need_bse and bse:
        bse_err = None
        try:
            bse_quotes = bse_daily(http, {k: (v[0], v[1]) for k, v in float_shares.items()})
        except Exception as error:
            bse_err = error
        hist_days = sorted(day for day in need_bse if not bse_quotes.get(day))
        if hist_days:
            try:
                ant_quotes = ant_bse_history(http, bse.keys(), hist_days[0], hist_days[-1])
                for day in hist_days:
                    if ant_quotes.get(day):
                        bse_quotes[day] = ant_quotes[day]
            except Exception as error:
                local_errors.append(f'蚂蚁北交所历史日线 {error}')
            still_missing = [day for day in hist_days if not bse_quotes.get(day)]
            if still_missing:
                try:
                    sina_quotes = bse_sina_history(http, bse.keys(), still_missing[0], still_missing[-1])
                    for day in still_missing:
                        if sina_quotes.get(day):
                            bse_quotes[day] = sina_quotes[day]
                except Exception as error:
                    local_errors.append(f'北交所历史日线 {error}')
        if bse_err is not None and any(not bse_quotes.get(day) for day in need_bse):
            local_errors.append(f'北交所公开日线 {bse_err}')

    timeout = max(180, config.request_timeout_sec * 6)
    for day in need_shsz:
        with _day_lock(day):
            cached = _read_cached_day(store, day)
            if cached:
                extra = bse_quotes.get(day, {}) if (require_bse and bse) else {}
                if extra:
                    cached = [*(r for r in cached if r['code'] not in extra), *extra.values()]
                    _write_cached_day(store, day, cached)
                ready[day] = cached
                continue
            try:
                rows = _fetch_one_day(day, timeout)
            except Exception as error:
                local_errors.append(f'{day} BaoStock {error}')
                continue
            if require_bse and bse:
                present = {row['code'] for row in rows}
                extra = bse_quotes.get(day, {})
                if extra:
                    rows = [*rows, *(row for code, row in extra.items() if code not in present)]
            ready[day] = rows
            _write_cached_day(store, day, rows)

    for day in sorted(set(need_bse) - set(need_shsz)):
        rows = ready.get(day)
        if not rows:
            continue
        with _day_lock(day):
            extra = bse_quotes.get(day, {})
            if extra:
                rows = [*(row for row in rows if row['code'] not in extra), *extra.values()]
                ready[day] = rows
            _write_cached_day(store, day, rows)

    return shsz, bse, ready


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


def ao_day(http, config, days, callback, *, require_bse=True, store=None):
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
        try:
            listings, bse, ready = _ensure_cached_days(http, config, store, gaps, require_bse=require_bse, errors=errors)
        except Exception as error:
            return [*errors, f'BaoStock 日线 {error}']
        for day in gaps:
            rows = ready.get(day)
            if not rows:
                continue
            try:
                members = listed_codes(listings, day)
                present = {row['code'] for row in rows}
                if require_bse and bse:
                    bse_members = listed_codes(bse, day)
                    members.update(bse_members)
                    missing = bse_members - present
                    if missing and any(row['code'].startswith('bj.') for row in rows):
                        errors.append(f'{day} 北交所日线缺 {len(missing)} 只股票')
                    elif missing:
                        errors.append(f'{day} 缺北交所日线')
                provider = 'BaoStock' if (require_bse and bse is not None and any(r['code'].startswith('bj.') for r in rows)) else 'BaoStock SHSZ'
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

        errors = ao_day(http, config, days, calculate, store=store) if days else ['请求区间内无交易日']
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

        errors = ao_day(http, config, days, calculate, require_bse=False, store=store) if days else ['请求区间内无交易日']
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

        errors = ao_day(http, config, days, calculate, store=store) if days else ['请求区间内无交易日']
        return {STOCK_TABLE: collected}, errors

    return task(store, config, 'structure_stock', '全 A 市场结构横截面', (STOCK_TABLE,), collect, timeout=600)


def t2108_spec(store, config):
    """独立统计 40 期前复权收盘与均线的关系。"""
    def collect(http):
        """可读前复权本地分区优先，缺失时从共享日线缓存按前收比值倒推前复权价。"""
        days, first = window(store, config, (t2108_models.METRIC,), warmup=45)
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
        gap_days = [day for day in days if not local[day] or not any(number(r.get('qfq_close')) for r in local[day])]
        if gap_days:
            try:
                listings, bse, ready = _ensure_cached_days(http, config, store, days, require_bse=True, errors=errors)
                all_listings = listings | (bse or {})
                for day in days:
                    if day >= first:
                        members_by_day[day] = listed_codes(all_listings, day)
                bars_by_code = defaultdict(dict)
                for day in days:
                    day_rows = local[day] or ready.get(day, [])
                    for row in day_rows:
                        close = number(row.get('close'))
                        preclose = number(row.get('preclose'))
                        if close and close > 0:
                            bars_by_code[row['code']][day] = (close, preclose)
                for code, adjusted in reconstruct_qfq(bars_by_code).items():
                    series[code].update(adjusted)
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
