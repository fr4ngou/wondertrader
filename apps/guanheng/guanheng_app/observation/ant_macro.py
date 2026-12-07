"""蚂蚁金融数据宏观、利率、北向、期指、机构与市值备用源；只读无状态幂等补缺，不覆写主源。"""

from datetime import date, timedelta
import json
import math

from .source_errors import SourceFailure

KIND = 'ant_macro'
SOURCE_ID = 'ant.macro'
TABLE = 'source.ant_macro'
MAX_CODES_PER_SUBREQUEST = 20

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
