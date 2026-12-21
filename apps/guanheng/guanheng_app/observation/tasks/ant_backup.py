"""独立采集蚂蚁指数、北交所估值与宏观备用输入。"""

from collections import defaultdict
from datetime import date, timedelta
import os

from .. import ant_bse_pb, ant_indices, ant_macro
from .common import read_rows, task, window
from .stock_pool import bse_pool


def ant_request(http, mode, requests):
    """凭据沿已配置环境变量传入，回执不保存请求头或响应原文。"""
    key = os.environ.get('FINANCIAL_DATA_API_KEY', '').strip()
    if not key:
        raise ValueError('蚂蚁备用源缺少 FINANCIAL_DATA_API_KEY')
    return http.post_text(ant_bse_pb.URL, json=dict(mode=mode, requests=requests),
                          headers={'X-API-Key': key, 'X-API-Version': '1.7.0'})


def pb_backup_spec(store, config):
    """采集北交所独立的 PB(MRQ) 和 PB(LF) 备用值。"""
    identity = ant_bse_pb.TABLE

    def collect(http):
        """按实际北交所上市证券及交易日请求缺失 PB。"""
        days, _ = window(store, config, (identity,))
        if not days:
            return {}, ['请求区间内无交易日']
        if not os.environ.get('FINANCIAL_DATA_API_KEY', '').strip():
            return {}, ['蚂蚁备用源缺少 FINANCIAL_DATA_API_KEY']
        pool = bse_pool(http)
        symbols = {code.split('.')[1] + '.BJ': first for code, (first, _) in pool.items()}
        saved = {str(row['date']): {r['symbol']: r for r in row['securities']}
                 for row in read_rows(store, identity)}
        rows, errors = [], []
        for day in days:
            existing = saved.get(day, {})
            pending = {symbol for symbol, first in symbols.items() if first <= day and (
                symbol not in existing or any(existing[symbol].get(key) is None for key in ('pb_mrq', 'pb_lf')))}
            if not pending:
                continue
            ordered = sorted(pending)
            requests = [
                dict(url=ant_bse_pb.ENDPOINT, params=dict(
                    symbols=ordered[offset:offset + 50],
                    start_date=day + ' 00:00:00',
                    end_date=day + ' 23:59:59',
                    fields=list(ant_bse_pb.FIELDS),
                ))
                for offset in range(0, len(ordered), 50)
            ]
            try:
                body = ant_request(http, 'data', requests)
                observed = ant_bse_pb._parse(body, day, pending)
                for symbol, item in observed.items():
                    existing[symbol] = dict(item, **{key: value for key, value in existing.get(symbol, {}).items()
                                                     if value is not None})
                if observed:
                    rows.append(dict(date=day, securities=[existing[key] for key in sorted(existing)]))
                missing = pending - observed.keys()
                if missing:
                    errors.append(f'{day} 北交所 PB 缺 {len(missing)} 家')
            except Exception as error:
                errors.append(f'{day} {error}')
        if not rows:
            rows = [
                dict(date=day, securities=[saved[day][key] for key in sorted(saved[day])])
                for day in days if saved.get(day)
            ]
        return {identity: rows}, errors

    return task(store, config, 'ant.bse.pb', '蚂蚁北交所 PB 备用输入', (identity,), collect)


def index_backup_spec(store, config):
    """按沪深和香港各自交易日期保存蚂蚁公开指数备用行。"""
    identity = ant_indices.TABLE

    def collect(http):
        """分别拉取沪深和香港请求，任何一组失败保留另一组。"""
        days, first = window(store, config, (identity,))
        if not days:
            return {}, ['请求区间内无交易日']
        raw = read_rows(store, identity)
        all_rows = {str(row['date']): {item['symbol']: item for item in row['items']} for row in raw}
        updated, errors = set(), []
        stop = date.fromisoformat(days[-1])
        initial = date.fromisoformat(first)
        hk_days = {str(initial+timedelta(days=step)) for step in range((stop-initial).days+1)}
        for hk, permitted in ((False, set(days)), (True, hk_days)):
            symbols = [mapped for symbol, mapped in ant_indices.SYMBOLS.items() if ant_indices.is_hk(symbol) == hk]
            params = dict(symbols=symbols, period='P_Day1', split='S_Unsplit',
                          start_date=first+' 00:00:00', end_date=days[-1]+' 23:59:59')
            try:
                raw = ant_request(http, 'data', [dict(url=ant_indices.ENDPOINT, params=params)])
                for (day, symbol), row in ant_indices._parse(raw, set(symbols), permitted).items():
                    bucket = all_rows.setdefault(day, {})
                    bucket[symbol] = dict(bucket.get(symbol, {}), **{k: v for k, v in row.items() if v is not None})
                    updated.add(day)
            except Exception as error:
                errors.append(f'{"港股" if hk else "沪深"}指数备用源 {error}')
        return {identity: [dict(date=day, items=list(all_rows[day].values())) for day in sorted(updated)]}, errors

    return task(store, config, 'ant.indices', '蚂蚁中港指数备用输入', (identity,), collect)


def macro_backup_spec(store, config):
    """各组宏观报表共享一个独立回执，按代码及报告日期保存原值。"""
    identity = ant_macro.TABLE

    def collect(http):
        """日频按交易日，低频按实际已公布日期保存。"""
        days, first = window(store, config, (identity,))
        if not days:
            return {}, ['请求区间内无交易日']
        previous = {str(row['date']): {item['code']: item['value'] for item in row['items']}
                    for row in read_rows(store, identity)}
        observed, errors = defaultdict(dict), []
        for group, codes in ant_macro.GROUPS.items():
            daily = group in ant_macro.DAILY_GROUPS
            start = first if daily else f'{int(first[:4])-1}-01-01'
            stop = days[-1]
            params = dict(indicator_codes=list(codes), raw_question='观衡市场观察宏观备用源',
                          start_date=start+' 00:00:00', end_date=stop+' 23:59:59')
            specs = dict(codes=set(codes), start=start, end=stop)
            if daily:
                specs['allowed_days'] = set(days)
            try:
                raw = ant_request(http, 'macro_query', [dict(params=params)])
                for (code, day), value in ant_macro._parse(raw, [specs]).items():
                    if ant_macro._valid_macro_value(code, value):
                        observed[day][code] = value
            except Exception as error:
                errors.append(f'{group} {error}')
        output = [dict(date=day, items=[dict(code=code, value=value)
                   for code, value in sorted((previous.get(day, {}) | values).items())])
                  for day, values in sorted(observed.items())]
        return {identity: output}, errors

    return task(store, config, 'ant.macro', '蚂蚁宏观与利率备用输入', (identity,), collect)

