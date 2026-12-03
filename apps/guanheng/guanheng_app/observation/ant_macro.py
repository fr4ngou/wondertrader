"""蚂蚁金融数据宏观、利率、北向、期指、机构与市值备用源；只读无状态幂等补缺，不覆写主源。"""

from datetime import date, timedelta
import json
import math
import os

from .ant_bse_pb import URL
from .source_fetch import SourceFailure

KIND = 'ant_macro'
SOURCE_ID = 'ant.macro'
TABLE = 'source.ant_macro'
MAX_CODES_PER_SUBREQUEST = 20

_BUDGET_CODES = frozenset({
    'collection_budget_exhausted',
    'request_budget_exceeded',
    'capture_budget_exceeded',
    'decode_budget_exceeded',
})

# 分组到蚂蚁宏观指标代码清单（2026-12-02 实盘接口核验）。
# leverage_margin 因缺上交所/全市场融资余额，暂不纳入备用映射。
GROUPS = {
    'repo_fixing': ('601220002', '601250002'),  # FR007、FDR007 银行间回购定盘利率（%）。
    'northbound': ('110264661', '110264681'),   # 沪股通、深股通每日成交金额（百万元）。
    'swap_irs': (
        '600930001', '600930002', '600930003', '600930004', '600930005',
        '600930006', '600930007', '600930008', '600930009',
    ),  # 3M SHIBOR 利率互换收盘曲线均值 9 期限（%）。
    'gov10y': ('110417890',),                   # 银行间国债 10 年期收益率均值（%）。
    'bond_custody': ('110112517',),             # 债券市场月度托管余额（亿元）。
    'nfra_insurance': ('1530156960', '1530156965', '1530156979', '110418331'),  # 寿险/财险总余额与债券余额（亿元）。
    'marketcap_gdp': ('120013414', '110112379', '176676650'),  # 年度现价 GDP、月度总市值及深交所市值（亿元）。
    'cffex': (
        '1530101611', '1530101615', '1530101616', '1530161092',
        '1530101572', '1530101558', '1530101559', '1530161082',
    ),  # IF/IH/IC/IM 总持仓量（手）与当月连续合约结算价（点）。
}

DAILY_GROUPS = frozenset({'repo_fixing', 'northbound', 'swap_irs', 'gov10y', 'cffex'})
LOW_FREQ_GROUPS = frozenset({'bond_custody', 'nfra_insurance', 'marketcap_gdp'})

IRS_TENORS = (
    ('600930001', '6M', 0.5, 'mid_6m'),
    ('600930002', '9M', 0.75, 'mid_9m'),
    ('600930003', '1Y', 1.0, 'mid_1y'),
    ('600930004', '2Y', 2.0, 'mid_2y'),
    ('600930005', '3Y', 3.0, 'mid_3y'),
    ('600930006', '4Y', 4.0, 'mid_4y'),
    ('600930007', '5Y', 5.0, 'mid_5y'),
    ('600930008', '7Y', 7.0, 'mid_7y'),
    ('600930009', '10Y', 10.0, 'mid_10y'),
)

CFFEX_MAP = (
    ('cffex_if', '1530101611', '1530101572'),
    ('cffex_ih', '1530101615', '1530101558'),
    ('cffex_ic', '1530101616', '1530101559'),
    ('cffex_im', '1530161092', '1530161082'),
)

INSURANCE_MAP = (
    ('holdings_life', '1530156960', '1530156965'),
    ('holdings_property', '1530156979', '110418331'),
)

LOW_FREQ_DATASETS = frozenset({
    'bond.custody',
    'holdings_life',
    'holdings_property',
    'valuation_marketcap_gdp_monthly',
    'valuation_marketcap_gdp_observed',
})

_POSITIVE_CODES = frozenset({
    '120013414',
    '1530156960', '1530156979',
    '1530101572', '1530101558', '1530101559', '1530161082',
})
_NONNEGATIVE_CODES = frozenset({
    '601220002', '601250002',
    '110264661', '110264681',
    '110112517',
    '1530156965', '110418331',
    '110112379', '176676650',
})
_INT_NONNEG_CODES = frozenset({'1530101611', '1530101615', '1530101616', '1530161092'})
_PAIR_CONSTRAINTS = (
    ('1530156960', '1530156965'),  # 寿险总资产 >= 寿险债券投资。
    ('1530156979', '110418331'),   # 财险总资产 >= 财险债券投资。
    ('110112379', '176676650'),    # 全市场总市值 >= 深交所市值。
)


def overlay_reapplicable(dataset_id, day, cutoff_end):
    """判断上次叠加行在本轮截止日下是否会进入重算范围（低频按所属报告月末判断，早于收盘的真实报告日不误删）。"""
    if dataset_id in LOW_FREQ_DATASETS:
        return _month_end(int(day[:4]), int(day[5:7])) <= cutoff_end
    return day <= cutoff_end


def _month_end(year, month):
    if month == 12:
        return f'{year:04d}-12-31'
    return (date(year, month + 1, 1) - timedelta(days=1)).isoformat()


def _quarter_key(day):
    return (day[:4], (int(day[5:7]) - 1) // 3 + 1)


def _closed_months(window_start, end, *, history_from, strict_floor=False):
    """返回 [window_start, end] 范围内已闭合月末；非严格模式下并包含紧邻 end 前最近闭合月。"""
    as_of = date.fromisoformat(end)
    current_month_end = _month_end(as_of.year, as_of.month)
    latest_closed_iso = end if end == current_month_end else (as_of.replace(day=1) - timedelta(days=1)).isoformat()
    floor = max(window_start, history_from)
    start_d = date.fromisoformat(floor)
    cur_y, cur_m = start_d.year, start_d.month
    months = []
    while True:
        me = _month_end(cur_y, cur_m)
        if me > end or me > latest_closed_iso:
            break
        if me >= floor:
            months.append(me)
        cur_y, cur_m = (cur_y + 1, 1) if cur_m == 12 else (cur_y, cur_m + 1)
    min_allowed = floor if strict_floor else history_from
    if min_allowed <= latest_closed_iso <= end and latest_closed_iso not in months:
        months.append(latest_closed_iso)
    return sorted(months)


def _valid_macro_value(code, value):
    """采集、完整性与发布共用单指标数值域校验，防止无用异常值占位缓存。"""
    if value is None or type(value) not in (int, float) or not math.isfinite(value):
        return False
    if code == '110417890':
        return 0 <= value < 20
    if code in _POSITIVE_CODES:
        return value > 0
    if code in _NONNEGATIVE_CODES:
        return value >= 0
    if code in _INT_NONNEG_CODES:
        return value >= 0 and float(value).is_integer()
    return True


def _valid_low_freq_bucket(bucket, codes):
    if not all(code in bucket and _valid_macro_value(code, bucket[code]) for code in codes):
        return False
    code_set = set(codes)
    for upper_code, lower_code in _PAIR_CONSTRAINTS:
        if upper_code in code_set and lower_code in code_set and bucket[lower_code] > bucket[upper_code]:
            return False
    return True


def _is_eligible_low_freq_day(code, day, lf_end):
    """按指标周期验证报告日所属月/季/年度已在 lf_end 前闭合，兼容机构真实月末习惯。"""
    if code in GROUPS['nfra_insurance'] and day[5:7] not in ('03', '06', '09', '12'):
        return False
    if code == '120013414' and not day.endswith('-12-31'):
        return False
    if lf_end is None:
        return True
    if day > lf_end:
        return False
    period_end = _month_end(int(day[:4]), int(day[5:7]))
    if period_end > lf_end:
        return False
    if code == '120013414':
        return int(day[:4]) < int(lf_end[:4])
    return True


def _needs_macro_code(prior, day, code):
    bucket = prior.get(day)
    return not bucket or code not in bucket or not _valid_macro_value(code, bucket[code])


def _same_day_period_complete(prior, ym, codes):
    """同月低频分组必须存在同一报告日期同时具备全部所需且通过配对约束的指标。"""
    return any(
        day[:7] == ym and _valid_low_freq_bucket(bucket, codes)
        for day, bucket in prior.items()
    )


def _expected_low_freq_periods(groups, prior, start, end, history_from, *, strict_floor=False):
    """计算低频分组当前窗口内缺失的明确报告期；不以更晚报告抑制历史修复，也不跨日拼月。"""
    floor = max(start, history_from)
    months = _closed_months(start, end, history_from=history_from, strict_floor=strict_floor)
    quarters = [me for me in months if me[5:7] in ('03', '06', '09', '12')]
    if not quarters:
        as_of = date.fromisoformat(end)
        qm = ((as_of.month - 1) // 3) * 3
        q_end = f'{as_of.year - 1:04d}-12-31' if qm == 0 else _month_end(as_of.year, qm)
        min_allowed = floor if strict_floor else history_from
        if min_allowed <= q_end <= end:
            quarters = [q_end]

    missing_period_codes = []
    write_floors = []
    if 'bond_custody' in groups:
        codes = GROUPS['bond_custody']
        missing = [me for me in months if not _same_day_period_complete(prior, me[:7], codes)]
        if missing:
            missing_period_codes.extend((codes, me) for me in missing)
            cand_floor = missing[0][:7] + '-01'
            write_floors.append(max(floor, cand_floor) if strict_floor else cand_floor)
    if 'nfra_insurance' in groups:
        for _, total_code, bonds_code in INSURANCE_MAP:
            pair_codes = (total_code, bonds_code)
            missing = [qe for qe in quarters if not _same_day_period_complete(prior, qe[:7], pair_codes)]
            if missing:
                missing_period_codes.extend((pair_codes, qe) for qe in missing)
                cand_floor = missing[0][:7] + '-01'
                write_floors.append(max(floor, cand_floor) if strict_floor else cand_floor)
    gdp_years = []
    if 'marketcap_gdp' in groups:
        cap_codes = ('110112379', '176676650')
        missing_cap = [me for me in months if not _same_day_period_complete(prior, me[:7], cap_codes)]
        if missing_cap:
            missing_period_codes.extend((cap_codes, me) for me in missing_cap)
            cand_floor = missing_cap[0][:7] + '-01'
            write_floors.append(max(floor, cand_floor) if strict_floor else cand_floor)
        for yr in sorted({int(me[:4]) - 1 for me in months}):
            yd = f'{yr:04d}-12-31'
            if strict_floor and yd < floor:
                continue
            if _needs_macro_code(prior, yd, '120013414'):
                gdp_years.append(yr)
                missing_period_codes.append((('120013414',), yd))
    return missing_period_codes, write_floors, gdp_years


def _parse_day(value, max_end):
    if type(value) is not str or len(value) < 10:
        raise ValueError('date')
    day = value[:10]
    if len(value) > 10 and value[10:] not in (' 00:00:00', 'T00:00:00'):
        raise ValueError('date suffix')
    if date.fromisoformat(day).isoformat() != day or day > max_end:
        raise ValueError('date range')
    return day


def _parse(body, subrequest_specs):
    """按子请求顺序严格解析宏观二维表；字段、指标边界、日期或重复冲突非法时整批拒绝。"""
    try:
        payload = json.loads(body)
        if payload['status'] != 'SUCCESS':
            raise ValueError('envelope')
        results = payload['results']
        if not isinstance(results, list) or len(results) != len(subrequest_specs):
            raise ValueError('results length')
        admitted = {}
        for group, spec in zip(results, subrequest_specs):
            fields = group['meta']['fields']
            if len(set(fields)) != len(fields) or not {'indicator_code', 'end_date', 'indicator_value'} <= set(fields):
                raise ValueError('fields')
            data_rows = group['data']
            if not isinstance(data_rows, list):
                raise ValueError('data')
            expected_codes = spec['codes']
            allowed_days = spec.get('allowed_days')
            allowed_ym_by_code = spec.get('allowed_ym_by_code')
            min_day = spec['start']
            max_day = spec['end']
            for values in data_rows:
                if type(values) is not list or len(values) != len(fields):
                    raise ValueError('row')
                row = dict(zip(fields, values))
                code = str(row['indicator_code'])
                if code not in expected_codes:
                    raise ValueError('unexpected code')
                value = row['indicator_value']
                if value is None:
                    continue
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError('value')
                day = _parse_day(row['end_date'], max_day)
                if allowed_days is not None:
                    if day not in allowed_days:
                        continue
                elif day < min_day:
                    continue
                if allowed_ym_by_code and code in allowed_ym_by_code and day[:7] not in allowed_ym_by_code[code]:
                    continue
                numeric = float(value)
                key = (code, day)
                if key in admitted and not math.isclose(admitted[key], numeric, rel_tol=1e-12, abs_tol=1e-12):
                    raise ValueError('conflict')
                admitted[key] = numeric
        return admitted
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
        raise SourceFailure('ant_macro_response_invalid') from None


def collect(fetch, source, cn_days, previous, *, low_freq_start, low_freq_end, strict_low_freq_floor=False):
    """无状态幂等补采日频及已闭合低频宏观指标，已存有效值保持原值并校配对约束。"""
    groups = list(source['groups'])
    merged = {
        row['date']: {item['code']: item['value'] for item in row.get('items', ())}
        for row in previous
    }
    changed_days = set()
    completed_batches = 0

    def _run_batch(subrequests, specs, *, obs_date):
        nonlocal completed_batches
        if not subrequests:
            return
        fetch.budget.remaining()
        key = os.environ.get('FINANCIAL_DATA_API_KEY', '').strip()
        if not key:
            raise SourceFailure('ant_macro_credentials_missing')
        body = fetch.post_private_query(
            source['url'],
            dict(mode='macro_query', requests=subrequests),
            observation_date=obs_date,
            ant_api_key=key,
            ant_error_code='ant_macro_credentials_invalid',
        )
        parsed = _parse(body, specs)
        completed_batches += 1
        parsed_by_day = {}
        for (code, day), value in parsed.items():
            if _valid_macro_value(code, value):
                parsed_by_day.setdefault(day, {})[code] = value
        for day, incoming in parsed_by_day.items():
            day_bucket = merged.setdefault(day, {})
            blocked_codes = set()
            repaired_pairs = set()
            for upper_code, lower_code in _PAIR_CONSTRAINTS:
                if upper_code not in incoming and lower_code not in incoming:
                    continue
                upper_val = incoming.get(upper_code, day_bucket.get(upper_code))
                lower_val = incoming.get(lower_code, day_bucket.get(lower_code))
                if upper_val is not None and lower_val is not None:
                    trial = {upper_code: upper_val, lower_code: lower_val}
                    if not _valid_low_freq_bucket(trial, (upper_code, lower_code)):
                        blocked_codes.update(c for c in (upper_code, lower_code) if c in incoming)
                    elif not _valid_low_freq_bucket(day_bucket, (upper_code, lower_code)):
                        repaired_pairs.update((upper_code, lower_code))
            for code, value in incoming.items():
                if code in blocked_codes:
                    continue
                if code not in day_bucket or not _valid_macro_value(code, day_bucket[code]) or code in repaired_pairs:
                    day_bucket[code] = value
                    changed_days.add(day)

    daily_codes = [code for g in groups if g in DAILY_GROUPS for code in GROUPS[g]]
    missing_days = [day for day in cn_days if any(_needs_macro_code(merged, day, code) for code in daily_codes)]
    daily_subrequests = []
    daily_specs = []
    if missing_days:
        missing_daily_codes = [code for code in daily_codes if any(_needs_macro_code(merged, day, code) for day in missing_days)]
        allowed_daily = set(missing_days)
        for offset in range(0, len(missing_daily_codes), MAX_CODES_PER_SUBREQUEST):
            chunk = missing_daily_codes[offset:offset + MAX_CODES_PER_SUBREQUEST]
            daily_subrequests.append(dict(params=dict(
                indicator_codes=chunk,
                raw_question='观衡市场观察日频宏观与利率备用源',
                start_date=missing_days[0] + ' 00:00:00',
                end_date=missing_days[-1] + ' 23:59:59',
            )))
            daily_specs.append(dict(codes=set(chunk), allowed_days=allowed_daily, start=missing_days[0], end=missing_days[-1]))

    missing_lf, write_floors, missing_gdp_years = _expected_low_freq_periods(
        groups, merged, low_freq_start, low_freq_end, source['history_from'], strict_floor=strict_low_freq_floor,
    )
    lf_subrequests = []
    lf_specs = []
    ym_by_code = {}
    for pair_codes, period_end in missing_lf:
        if pair_codes == ('120013414',):
            continue
        ym = period_end[:7]
        for code in pair_codes:
            ym_by_code.setdefault(code, set()).add(ym)
    if ym_by_code and write_floors:
        lf_req_start = min(write_floors)
        if strict_low_freq_floor:
            lf_req_start = max(lf_req_start, source['history_from'], low_freq_start)
        ordered_lf_codes = sorted(ym_by_code)
        for offset in range(0, len(ordered_lf_codes), MAX_CODES_PER_SUBREQUEST):
            chunk = ordered_lf_codes[offset:offset + MAX_CODES_PER_SUBREQUEST]
            lf_subrequests.append(dict(params=dict(
                indicator_codes=chunk,
                raw_question='观衡市场观察低频宏观与机构备用源',
                start_date=lf_req_start + ' 00:00:00',
                end_date=low_freq_end + ' 23:59:59',
            )))
            lf_specs.append(dict(
                codes=set(chunk),
                allowed_ym_by_code={code: ym_by_code[code] for code in chunk},
                start=lf_req_start,
                end=low_freq_end,
            ))
    if missing_gdp_years:
        gdp_start = f'{min(missing_gdp_years):04d}-01-01'
        if strict_low_freq_floor:
            gdp_start = max(gdp_start, source['history_from'], low_freq_start)
        gdp_end = f'{max(missing_gdp_years):04d}-12-31'
        lf_subrequests.append(dict(params=dict(
            indicator_codes=['120013414'],
            raw_question='观衡市场观察年度现价GDP依赖备用源',
            start_date=gdp_start + ' 00:00:00',
            end_date=gdp_end + ' 23:59:59',
        )))
        lf_specs.append(dict(
            codes={'120013414'},
            allowed_days={f'{yr:04d}-12-31' for yr in missing_gdp_years},
            start=gdp_start,
            end=gdp_end,
        ))

    try:
        if daily_subrequests:
            _run_batch(daily_subrequests, daily_specs, obs_date=missing_days[-1])
        if lf_subrequests:
            _run_batch(lf_subrequests, lf_specs, obs_date=low_freq_end)
    except SourceFailure as exc:
        if completed_batches == 0 or exc.code not in _BUDGET_CODES:
            raise

    rows = [
        dict(
            date=day,  # 观察截止或报告期末日期（YYYY-MM-DD）。
            items=[
                dict(
                    code=code,                  # 蚂蚁宏观指标编码。
                    value=merged[day][code],    # 蚂蚁返回原始指标数值（按原报告单位）。
                )
                for code in sorted(merged[day])
            ],
        )
        for day in sorted(changed_days)
    ]
    post_lf_missing, _, _ = _expected_low_freq_periods(
        groups, merged, low_freq_start, low_freq_end, source['history_from'], strict_floor=strict_low_freq_floor,
    )
    missing_count = (
        sum(1 for day in cn_days for code in daily_codes if _needs_macro_code(merged, day, code))
        + len(post_lf_missing)
    )
    return rows, missing_count


def _by_code(tables):
    by_code = {}
    for row in tables.get(TABLE, ()):
        day = row['date']
        for item in row.get('items', ()):
            by_code.setdefault(item['code'], {})[day] = item['value']
    return by_code


def overlay_tables(tables, *, changed=None, added_dates=None, low_freq_end=None):
    """生成主源优先的源表叠加视图（10年国债均值兜底、年度GDP）。"""
    by_code = _by_code(tables)
    if not by_code:
        return dict(tables)
    effective = dict(tables)

    gov_days = by_code.get('110417890')
    if gov_days:
        covered = {row['date'] for row in effective.get('source.gov10y', ())} | {
            row['date'] for row in effective.get('source.wt_gov10y', ()) if row.get('gov10y_pct') is not None
        }
        additions = [
            dict(date=day, gov10y_pct=value)
            for day, value in gov_days.items()
            if day not in covered and _valid_macro_value('110417890', value)
        ]
        if additions:
            effective['source.gov10y'] = sorted([*effective.get('source.gov10y', ()), *additions], key=lambda row: row['date'])
            if changed is not None:
                changed.add('source.gov10y')
            if added_dates is not None:
                added_dates.setdefault('source.gov10y', set()).update(row['date'] for row in additions)

    gdp_days = by_code.get('120013414')
    if gdp_days:
        covered_years = {row['date'][:4] for row in effective.get('source.gdp_annual', ())}
        additions = [
            dict(date=day, value=value, available_at=None)
            for day, value in gdp_days.items()
            if day[:4] not in covered_years
            and _valid_macro_value('120013414', value)
            and _is_eligible_low_freq_day('120013414', day, low_freq_end)
        ]
        if additions:
            effective['source.gdp_annual'] = sorted([*effective.get('source.gdp_annual', ()), *additions], key=lambda row: row['date'])
            if changed is not None:
                changed.add('source.gdp_annual')
            if added_dates is not None:
                added_dates.setdefault('source.gdp_annual', set()).update(row['date'] for row in additions)

    return effective


def overlay_datasets(tables, datasets, effective_tables, *, low_freq_end=None):
    """在派生计算前对已登记数据集按主源优先原则补缺，返回各数据集新增日期映射。"""
    overlaid = {}
    by_code = _by_code(tables)
    if not by_code:
        return overlaid

    if 'liquidity_repo_fixing' in datasets:
        fr007, fdr007 = by_code.get('601220002', {}), by_code.get('601250002', {})
        existing = {row['date'] for row in datasets['liquidity_repo_fixing']}
        additions = [
            dict(date=day, fr007=fr007[day], fdr007=fdr007[day], available_at=None)
            for day in sorted(set(fr007) & set(fdr007))
            if day not in existing
            and _valid_macro_value('601220002', fr007[day])
            and _valid_macro_value('601250002', fdr007[day])
        ]
        if additions:
            datasets['liquidity_repo_fixing'] = sorted([*datasets['liquidity_repo_fixing'], *additions], key=lambda row: row['date'])
            overlaid['liquidity_repo_fixing'] = {row['date'] for row in additions}

    if 'northbound_turnover' in datasets:
        sse_map, szse_map = by_code.get('110264661', {}), by_code.get('110264681', {})
        existing = {row['date'] for row in datasets['northbound_turnover']}
        additions = []
        for day in sorted(set(sse_map) & set(szse_map)):
            if day in existing:
                continue
            if _valid_macro_value('110264661', sse_map[day]) and _valid_macro_value('110264681', szse_map[day]):
                sse_val, szse_val = sse_map[day] / 100.0, szse_map[day] / 100.0
                additions.append(dict(
                    date=day,
                    sse_turnover=sse_val,
                    szse_turnover=szse_val,
                    total_turnover=sse_val + szse_val,
                    sse_trades=None,
                    szse_trades=None,
                    total_trades=None,
                    available_at=None,
                ))
        if additions:
            datasets['northbound_turnover'] = sorted([*datasets['northbound_turnover'], *additions], key=lambda row: row['date'])
            overlaid['northbound_turnover'] = {row['date'] for row in additions}

    if 'swap.mid_history' in datasets or 'liquidity_shibor3m_swap' in datasets:
        tenor_maps = [(code, tenor, years, col, by_code.get(code, {})) for code, tenor, years, col in IRS_TENORS]
        common_days = sorted(set.intersection(*(set(m) for _, _, _, _, m in tenor_maps))) if all(m for _, _, _, _, m in tenor_maps) else []
        if 'swap.mid_history' in datasets and common_days:
            existing = {row['date'] for row in datasets['swap.mid_history']}
            additions = [
                dict(date=day, available_at=None, **{col: mapping[day] for _, _, _, col, mapping in tenor_maps})
                for day in common_days
                if day not in existing and all(_valid_macro_value(code, mapping[day]) for code, _, _, _, mapping in tenor_maps)
            ]
            if additions:
                datasets['swap.mid_history'] = sorted([*datasets['swap.mid_history'], *additions], key=lambda row: row['date'])
                overlaid['swap.mid_history'] = {row['date'] for row in additions}
        if 'liquidity_shibor3m_swap' in datasets and common_days:
            existing_days = {row['date'] for row in datasets['liquidity_shibor3m_swap']}
            additions = [
                dict(date=day, tenor=tenor, tenor_years=years, bid=None, mid=mapping[day], ask=None, available_at=None)
                for day in common_days
                if day not in existing_days and all(_valid_macro_value(code, mapping[day]) for code, _, _, _, mapping in tenor_maps)
                for _, tenor, years, _, mapping in tenor_maps
            ]
            if additions:
                datasets['liquidity_shibor3m_swap'] = sorted(
                    [*datasets['liquidity_shibor3m_swap'], *additions],
                    key=lambda row: (row['date'], float(row['tenor_years'])),
                )
                overlaid['liquidity_shibor3m_swap'] = {row['date'] for row in additions}

    if 'bond.custody' in datasets:
        custody = by_code.get('110112517', {})
        existing_periods = {row['date'][:7] for row in datasets['bond.custody']}
        additions = []
        for day, val in sorted(custody.items()):
            ym = day[:7]
            if ym in existing_periods:
                continue
            if _valid_macro_value('110112517', val) and _is_eligible_low_freq_day('110112517', day, low_freq_end):
                additions.append(dict(date=day, custody=val / 10000.0, available_at=None))
                existing_periods.add(ym)
        if additions:
            datasets['bond.custody'] = sorted([*datasets['bond.custody'], *additions], key=lambda row: row['date'])
            overlaid['bond.custody'] = {row['date'] for row in additions}

    for metric, total_code, bonds_code in INSURANCE_MAP:
        if metric not in datasets:
            continue
        totals, bonds = by_code.get(total_code, {}), by_code.get(bonds_code, {})
        existing_periods = {_quarter_key(row['date']) for row in datasets[metric]}
        additions = []
        for day in sorted(set(totals) & set(bonds)):
            if not (_is_eligible_low_freq_day(total_code, day, low_freq_end) and _is_eligible_low_freq_day(bonds_code, day, low_freq_end)):
                continue
            qk = _quarter_key(day)
            if qk in existing_periods:
                continue
            pair = {total_code: totals[day], bonds_code: bonds[day]}
            if _valid_low_freq_bucket(pair, (total_code, bonds_code)):
                total_val, bond_val = pair[total_code], pair[bonds_code]
                additions.append(dict(
                    date=day,
                    total=total_val,
                    bonds=bond_val,
                    bond_pct=100.0 * bond_val / total_val,
                    available_at=None,
                ))
                existing_periods.add(qk)
        if additions:
            datasets[metric] = sorted([*datasets[metric], *additions], key=lambda row: row['date'])
            overlaid[metric] = {row['date'] for row in additions}

    if 'valuation_marketcap_gdp_monthly' in datasets:
        totals, sz_map = by_code.get('110112379', {}), by_code.get('176676650', {})
        annual_gdp = {int(row['date'][:4]): row['value'] for row in effective_tables.get('source.gdp_annual', ()) if row.get('value') and row['value'] > 0}
        existing_periods = {row['date'][:7] for row in datasets['valuation_marketcap_gdp_monthly']}
        additions = []
        for day in sorted(set(totals) & set(sz_map)):
            ym = day[:7]
            if ym in existing_periods:
                continue
            if not (_is_eligible_low_freq_day('110112379', day, low_freq_end) and _is_eligible_low_freq_day('176676650', day, low_freq_end)):
                continue
            pair = {'110112379': totals[day], '176676650': sz_map[day]}
            gdp_year = int(day[:4]) - 1
            gdp_val = annual_gdp.get(gdp_year)
            if _valid_low_freq_bucket(pair, ('110112379', '176676650')) and gdp_val and gdp_val > 0:
                total_val, sz_val = pair['110112379'], pair['176676650']
                additions.append(dict(
                    date=day,
                    ratio=total_val / gdp_val,
                    sh_marketcap_yi=total_val - sz_val,
                    sz_marketcap_yi=sz_val,
                    total_marketcap_yi=total_val,
                    gdp_previous_year_yi=gdp_val,
                    gdp_year=gdp_year,
                    available_at=None,
                ))
                existing_periods.add(ym)
        if additions:
            datasets['valuation_marketcap_gdp_monthly'] = sorted([*datasets['valuation_marketcap_gdp_monthly'], *additions], key=lambda row: row['date'])
            overlaid['valuation_marketcap_gdp_monthly'] = {row['date'] for row in additions}

    for metric, oi_code, settle_code in CFFEX_MAP:
        if metric not in datasets:
            continue
        oi_map, settle_map = by_code.get(oi_code, {}), by_code.get(settle_code, {})
        existing = {row['date'] for row in datasets[metric]}
        additions = []
        for day in sorted(set(oi_map) & set(settle_map)):
            if day in existing:
                continue
            oi_val, settle_val = oi_map[day], settle_map[day]
            if _valid_macro_value(oi_code, oi_val) and _valid_macro_value(settle_code, settle_val):
                additions.append(dict(
                    date=day,
                    total_oi=int(oi_val),
                    total_volume=None,
                    total_oi_change=None,
                    front_contract=None,
                    roll_changed=None,
                    front_oi=None,
                    front_volume=None,
                    front_close=None,
                    front_settlement=settle_val,
                    available_at=None,
                ))
        if additions:
            datasets[metric] = sorted([*datasets[metric], *additions], key=lambda row: row['date'])
            overlaid[metric] = {row['date'] for row in additions}

    return overlaid
