"""东财公告独立任务及按来源页数读取的公开报表。"""

from datetime import date, timedelta
import re

from .. import executive_models, executive_source
from ..stock_universe import listed_codes
from .common import number, task, window
from .stock_pool import bse_pool, shsz_pool

EASTMONEY = 'https://datacenter.eastmoney.com/securities/api/data/v1/get'
EXECUTIVES = 'RPT_EXECUTIVE_HOLD_DETAILS'


def report_rows(http, report, first, last, *, date_field, columns='ALL', extra_filter='', sort_fields=()):
    """使用日期筛选及稳定排序，并沿每次响应给出的页数继续。"""
    page = 1
    result = []
    filters = f"({date_field}>='{first}')({date_field}<='{last}'){extra_filter}"
    while True:
        params = dict(reportName=report, columns=columns, pageNumber=page, pageSize=500,
                      sortColumns=','.join((date_field, *sort_fields)), sortTypes=','.join(('-1', *('1' for _ in sort_fields))),
                      source='WEB', client='WEB', filter=filters)
        packet = http.get_json(EASTMONEY, params=params)
        if packet.get('code') == 9201 and packet.get('result') is None:
            return result
        data = packet.get('result')
        if not isinstance(data, dict) or not isinstance(data.get('data'), list):
            raise ValueError(f'东财 {report} 返回 {packet.get("code")} {packet.get("message")}')
        rows = data['data']
        result.extend(row for row in rows if first <= str(row[date_field])[:10] <= last)
        if not rows or page >= int(data['pages']):
            return result
        page += 1


def margin_purchases(http, first, last):
    """按交易日读取两融融资买入额，单位为元。"""
    rows = report_rows(http, 'RPTA_WEB_MARGIN_DAILYTRADE', first, last,
                       date_field='STATISTICS_DATE', columns='STATISTICS_DATE,FIN_BUY_AMT')
    return {row['STATISTICS_DATE'][:10]: number(row['FIN_BUY_AMT'])
            for row in rows if number(row['FIN_BUY_AMT']) is not None}


def executive_rows(source, scopes, listings):
    """按已披露变动日聚合可确认的本人高管有偿交易。"""
    grouped = {}
    for row in source:
        day = date.fromisoformat(row['CHANGE_DATE'][:10]).isoformat()
        security = str(row.get('DERIVE_SECURITY_CODE') or '').split('.')
        if len(security) != 2 or security[-1] not in scopes or row.get('HOLD_TYPE') != 'A股':
            continue
        grouped.setdefault(day, {})[str(row['GGEID'])] = row
    result = []
    for day, events in sorted(grouped.items()):
        members = listed_codes(listings, day) if listings is not None else None
        buyers, sellers = set(), set()
        buy = sell = 0.0
        counts = dict.fromkeys(executive_models.QUALITY, 0)
        counts['reported_event_count'] = len(events)
        for row in events.values():
            code, market = row['DERIVE_SECURITY_CODE'].split('.')
            if members is not None and market.lower() + '.' + code not in members:
                counts['outside_pool_count'] += 1
                continue
            relation = row.get('PERSON_DSE_RELATION')
            if relation != '本人':
                if relation is None or relation == '':
                    counts['unknown_relation_count'] += 1
                continue
            role = executive_source.executive_role(row.get('POSITION_NAME'))
            if role is not True:
                counts['unknown_role_count'] += int(role is None)
                continue
            reason = row.get('CHANGE_REASON')
            if reason not in executive_source.PAID_REASONS:
                counts['unknown_reason_count'] += int(reason not in executive_source.NONCASH_REASONS)
                continue
            shares = number(row.get('CHANGE_SHARES'))
            if not shares:
                continue
            counts['eligible_event_count'] += 1
            issuer = row.get('ORG_CODE')
            if issuer:
                (buyers if shares > 0 else sellers).add(issuer)
            amount = number(row.get('CHANGE_AMOUNT'))
            if amount is None or amount == 0 or (amount > 0) != (shares > 0):
                counts['missing_amount_count'] += 1
                continue
            if shares > 0:
                buy += amount
            else:
                sell -= amount
        total = buy + sell
        unknown = sum(counts[k] for k in ('unknown_role_count', 'missing_amount_count',
                                         'unknown_reason_count', 'unknown_relation_count'))
        row = dict(date=day, buy_amount_cny=buy, sell_amount_cny=sell,
                   net_amount_cny=buy-sell if total or not unknown else None,
                   complete_net_amount_cny=buy-sell if not unknown else None,
                   net_amount_pct=100*(buy-sell)/total if total and not counts['missing_amount_count'] else None,
                   **counts)
        if members is not None:
            denominator = len(members)
            if denominator:
                changed = buyers | sellers
                bse = sum(code.startswith('bj.') for code in members)
                row.update(changed_company_pct=100*len(changed)/denominator,
                           buy_company_pct=100*len(buyers)/denominator, sell_company_pct=100*len(sellers)/denominator,
                           changed_company_count=len(changed), buy_company_count=len(buyers), sell_company_count=len(sellers),
                           market_company_count=denominator, known_market_company_count=denominator,
                           market_stock_count=denominator, unresolved_market_identity_count=0, cdr_excluded_count=0,
                           bse_market_count=bse, shsz_market_count=denominator-bse, universe_confirmed_through=day)
        result.append(row)
    return result


def executive_spec(store, config):
    """分别按沪深、沪深北口径更新高管净额、净比例和公司占比。"""
    from .common import read_rows

    outputs = tuple(executive_models.ALL_METRICS)

    def collect(http):
        """公告明细和公司占比的股票池可分别失败。"""
        days, first = window(store, config, outputs)
        if not days:
            return {}, ['请求区间内无交易日']
        end_day = days[-1]
        start = config.start_date or (date.fromisoformat(first) - timedelta(days=7)).isoformat()
        old_net = {key: {str(row['date']): dict(row) for row in read_rows(store, key)}
                   for key in ('executive.net.shsz', 'executive.net.ashare')}
        for by_day in old_net.values():
            if not by_day:
                continue
            min_old = min(by_day)
            if min_old < start:
                expected = (date.fromisoformat(start) - date.fromisoformat(min_old)).days
                present = sum(1 for day in by_day if min_old <= day < start)
                if present < expected:
                    start = min_old
        rows = report_rows(http, EXECUTIVES, start, end_day, date_field='CHANGE_DATE',
                           sort_fields=('SECURITY_CODE', 'GGEID'))
        if not rows:
            return {}, ['东财高管明细未返回请求区间内的公告']
        errors = []
        try:
            shsz = shsz_pool()
        except Exception as error:
            shsz = None
            errors.append(f'沪深股票池 {error}')
        try:
            ashare = shsz | bse_pool(http) if shsz else None
        except Exception as error:
            ashare = None
            errors.append(f'全A股票池 {error}')
        output = {}
        zero_quality = dict.fromkeys(executive_models.QUALITY, 0)
        for scope, markets, listings in (('shsz', {'SH', 'SZ'}, shsz), ('ashare', {'SH', 'SZ', 'BJ'}, ashare)):
            aggregated = executive_rows(rows, markets, listings)
            agg_by_day = {row['date']: row for row in aggregated}
            for key, definition in executive_models.SCOPES[scope].items():
                if key.startswith('executive.net.'):
                    existing = old_net[key]
                    start_day = date.fromisoformat(min([start, *existing]))
                    stop_day = date.fromisoformat(end_day)
                    filled = []
                    for offset in range((stop_day - start_day).days + 1):
                        day = (start_day + timedelta(days=offset)).isoformat()
                        if day >= start:
                            if day in agg_by_day:
                                row = agg_by_day[day]
                                filled.append(dict(date=day, **{field: row.get(field) for field in definition['keys']}))
                            else:
                                zero_row = dict(
                                    date=day,
                                    buy_amount_cny=0.0,
                                    sell_amount_cny=0.0,
                                    net_amount_cny=0.0,
                                    complete_net_amount_cny=0.0,
                                    **zero_quality,
                                )
                                if scope == 'ashare':
                                    if listings is not None:
                                        members = listed_codes(listings, day)
                                        bse = sum(code.startswith('bj.') for code in members)
                                        zero_row.update(
                                            bse_market_count=bse,
                                            shsz_market_count=len(members) - bse,
                                            universe_confirmed_through=day,
                                        )
                                    else:
                                        zero_row.update(
                                            bse_market_count=None,
                                            shsz_market_count=None,
                                            universe_confirmed_through=None,
                                        )
                                filled.append(zero_row)
                        elif day in existing:
                            filled.append(dict(existing[day]))
                    output[key] = filled
                else:
                    output[key] = [dict(date=row['date'], **{field: row.get(field) for field in definition['keys']})
                                   for row in aggregated if row.get(definition['primary']) is not None]
        return output, errors

    return task(store, config, 'eastmoney.executive', '已披露高管本人增减持', outputs, collect, timeout=300)

def margin_spec(store, config):
    """东财两融日汇总，金额显示单位为亿元。"""
    outputs = ('leverage_margin', 'margin.short')

    def collect(http):
        """同时保存来源净买入与买入减偿还计算值。"""
        days, _ = window(store, config, outputs)
        if not days:
            return {}, ['请求区间内无交易日']
        fields = dict(fin_balance='RZYE', fin_buy='RZMRE', fin_net_reported='RZJME',
                      fin_repay='RZCHE', short_balance='RQYE', total_balance='RZRQYE')
        entries = report_rows(http, 'RPTA_RZRQ_LSHJ', days[0], days[-1], date_field='DIM_DATE')
        rows = []
        for row in entries:
            values = {key: number(row.get(field)) for key, field in fields.items()}
            values = {key: value / 1e8 for key, value in values.items() if value is not None}
            if 'fin_buy' in values and 'fin_repay' in values:
                values['fin_net_arithmetic'] = values['fin_buy'] - values['fin_repay']
            if values:
                rows.append(dict(date=row['DIM_DATE'][:10], **values))
        return {identity: rows for identity in outputs}, []

    return task(store, config, 'eastmoney.margin', '东财两融余额与净买入', outputs, collect)


def shibor_spec(store, config):
    """隔夜、一周和三个月 SHIBOR 公开日表。"""
    identity = 'liquidity_shibor'

    def collect(http):
        """按同一来源日拼接已发布利率，各期限保留独立失败说明。"""
        days, _ = window(store, config, (identity,))
        if not days:
            return {}, ['请求区间内无交易日']
        result, errors = {}, []
        for field, code in (('shibor_on', '001'), ('shibor_1w', '101'), ('shibor_3m', '203')):
            try:
                rows = report_rows(http, 'RPT_IMP_INTRESTRATEN', days[0], days[-1], date_field='REPORT_DATE',
                                   extra_filter=f'(MARKET_CODE="001")(CURRENCY_CODE="CNY")(INDICATOR_ID="{code}")')
                if not rows:
                    errors.append(f'SHIBOR {field} 未发布')
                for row in rows:
                    day = row['REPORT_DATE'][:10]
                    rate = number(row.get('IR_RATE'))
                    if rate is not None:
                        result.setdefault(day, dict(date=day))[field] = rate
            except Exception as error:
                errors.append(f'SHIBOR {field} {error}')
        return {identity: list(result.values())}, errors

    return task(store, config, 'eastmoney.shibor', '东财 SHIBOR 日利率', (identity,), collect)


def northbound_spec(store, config):
    """按沪股通、深股通与合计读取北向成交。"""
    identity = 'northbound_turnover'

    def collect(http):
        """日成交额按原报表单位转亿元，选择实际公布的交易日。"""
        days, _ = window(store, config, (identity,))
        if not days:
            return {}, ['请求区间内无交易日']
        entries = report_rows(http, 'RPT_MUTUAL_DEAL_HISTORY', days[0], days[-1], date_field='TRADE_DATE',
                              extra_filter='(MUTUAL_TYPE in ("001","003","005"))', sort_fields=('MUTUAL_TYPE',))
        result = {}
        for row in entries:
            day = row['TRADE_DATE'][:10]
            prefix = {'001': 'sse', '003': 'szse', '005': 'total'}[row['MUTUAL_TYPE']]
            amount = number(row.get('DEAL_AMT'))
            if amount is not None:
                result.setdefault(day, dict(date=day))[prefix + '_turnover'] = amount / 100
            trades = number(row.get('DEAL_NUM'))
            if trades is not None:
                result.setdefault(day, dict(date=day))[prefix + '_trades'] = trades
        rows = [row for row in result.values() if all(k + '_turnover' in row for k in ('sse', 'szse', 'total'))]
        return {identity: rows}, [f'{day} 成交通道未齐' for day, row in result.items() if row not in rows]

    return task(store, config, 'eastmoney.northbound', '北向沪深股通成交', (identity,), collect)


def gdp_spec(store, config):
    """东财年度 GDP 与月末沪深市值口径。"""
    outputs = ('source.gdp_annual', 'valuation_marketcap_gdp_monthly', 'valuation_marketcap_gdp_observed')

    def collect(http):
        """使用上年全年 GDP 计算当年各月末的比率。"""
        import calendar

        days, first = window(store, config, outputs[1:])
        if not days:
            return {}, ['请求区间内无交易日']
        year = int(first[:4])
        last = days[-1]
        annual = {}
        for row in report_rows(http, 'RPT_ECONOMY_GDP', f'{year-1}-01-01', last, date_field='REPORT_DATE'):
            stamp = row['REPORT_DATE'][:10]
            value = number(row.get('DOMESTICL_PRODUCT_BASE'))
            if stamp[5:7] == '12' and value is not None and value > 0:
                annual[stamp[:4]] = value
        entries = report_rows(http, 'RPT_ECONOMY_STOCK_STATISTICS', f'{year}-01-01', last, date_field='REPORT_DATE')
        rows = []
        for row in entries:
            y, m = map(int, row['REPORT_DATE'][:7].split('-'))
            day = f'{y:04d}-{m:02d}-{calendar.monthrange(y,m)[1]:02d}'
            sh, sz = number(row.get('TOTAL_MARKE_SH')), number(row.get('TOTAL_MARKE_SZ'))
            gdp = annual.get(str(y-1))
            if day <= last and sh is not None and sz is not None and gdp:
                rows.append(dict(date=day, ratio=(sh+sz)/gdp, sh_marketcap_yi=sh, sz_marketcap_yi=sz,
                                 total_marketcap_yi=sh+sz, gdp_previous_year_yi=gdp, gdp_year=y-1))
        return {outputs[0]: [dict(date=f'{y}-12-31', value=value) for y, value in annual.items()],
                outputs[1]: rows, outputs[2]: rows}, []

    return task(store, config, 'eastmoney.marketcap_gdp', '市值与 GDP 月度比率', outputs, collect)

def annual_spec(store, config):
    """按报告期汇总沪深和全 A 年报 EPS、ROE 及同批营业收入。"""
    from .. import financial_models
    from .common import merge_rows, read_rows

    outputs = tuple(financial_models.METRICS)

    def collect(http):
        """独立获取上市池和全年报表；为已取得的报告保留源知晓时间。"""
        days, first = window(store, config, outputs)
        if not days:
            return {}, ['请求区间内无交易日']
        shsz = shsz_pool()
        errors = []
        try:
            ashare = shsz | bse_pool(http)
        except Exception as error:
            ashare = None
            errors.append(f'沪深北上市池 {error}')
        last = days[-1]
        first_year = int(first[:4]) - 1
        result = {key: [] for key in outputs}
        for year in range(first_year, int(last[:4]) + 1):
            period = f'{year}-12-31'
            if period > last:
                continue
            try:
                records = report_rows(http, financial_models.REPORT, period, period, date_field='REPORT_DATE',
                                      columns=financial_models.COLUMNS + ',TOTALOPERATEREVE',
                                      sort_fields=('SECUCODE', 'UPDATE_DATE'))
                # 同一证券取截止日可见的最新修订，跳过供应商跨页重复事件及非沪深北记录。
                by_code = {}
                for row in sorted(records, key=lambda r: r.get('UPDATE_DATE') or ''):
                    secucode = row.get('SECUCODE')
                    if (not isinstance(secucode, str)
                            or re.fullmatch(r'[A-Z0-9]{6}\.(SH|SZ|BJ)', secucode) is None
                            or secucode[:6] != row.get('SECURITY_CODE')):
                        continue
                    updated = (row.get('UPDATE_DATE') or '')[:10]
                    if updated and updated <= last:
                        by_code[secucode] = row
                for listings, fields in ((shsz, financial_models.FIELDS), (ashare, financial_models.ASHARE_METRICS)):
                    if not listings:
                        continue
                    members = listed_codes(listings, period)
                    projected = financial_models.annual_values(
                        list(by_code.values()), members, period, last, metrics={**fields, 'revenue': 'TOTALOPERATEREVE'})
                    revenue = projected.pop('revenue')
                    for key, row in projected.items():
                        if row['mean'] is not None:
                            result[key].append(dict(row, revenue_mean_cny=revenue['mean'],
                                                    revenue_valid_count=revenue['valid_count']))
            except Exception as error:
                errors.append(f'{period} 年报 {error}')
        combined = {key: merge_rows(read_rows(store, key), rows) for key, rows in result.items() if rows}
        financial_models.refresh_ranks(combined)
        return combined, errors

    return task(store, config, 'eastmoney.annual', '东财沪深及全 A 年报', outputs, collect, timeout=300)


def shareholders_spec(store, config):
    """按公告日更新重要股东净增减持和计价质量。"""
    from .common import read_rows, reference_close
    from ..shareholder_archive import INDEXES

    identity = 'shareholder.net.ashare'

    def collect(http):
        """从东财明细及公开历史参考价计算已计价净金额。"""
        days, first = window(store, config, (identity,))
        if not days:
            return {}, ['请求区间内无交易日']
        end_day = days[-1]
        old_by_day = {str(row['date']): dict(row) for row in read_rows(store, identity)}
        if old_by_day:
            min_old = min(old_by_day)
            if min_old < first:
                expected = (date.fromisoformat(first) - date.fromisoformat(min_old)).days
                present = sum(1 for day in old_by_day if min_old <= day < first)
                if present < expected:
                    first = min_old
        entries = report_rows(http, 'RPT_SHARE_HOLDER_INCREASE', first, end_day, date_field='NOTICE_DATE',
                              sort_fields=('SECURITY_CODE', 'HOLDER_NAME', 'TRADE_DATE'))
        index_values = {}
        for symbol, field in INDEXES.items():
            code, exchange = symbol.split('.')
            source_id = 'source.csi_all' if code == '000985' else 'market.' + exchange.lower() + code
            index_values[field] = {str(row['date']): row['close'] for row in read_rows(store, source_id)}
        observed, seen, errors = {}, set(), []
        for row in entries:
            day = row['NOTICE_DATE'][:10]
            code = row.get('SECURITY_CODE') or ''
            trade = str(row.get('TRADE_DATE') or '')[:10]
            quantity = number(row.get('CHANGE_NUM_SYMBOL'))
            key = (day, code, trade, row.get('HOLDER_NAME'), quantity)
            if key in seen or not code.startswith(('00', '30', '60', '68', '83', '92', '43')) or not quantity:
                continue
            seen.add(key)
            values = observed.setdefault(day, dict(date=day, net_amount_cny=0.0,
                priced_trade_count=0, estimated_count=0, timing_conflict_count=0, unpriced_count=0))
            if trade and trade > day:
                values['timing_conflict_count'] += 1
                continue
            price = number(row.get('TRADE_AVERAGE_PRICE'))
            if price and price > 0:
                values['priced_trade_count'] += 1
            else:
                price = number(row.get('CLOSE_PRICE'))
                if not price and trade and code.startswith(('00', '30', '60', '68')):
                    try:
                        market = 'sh' if code.startswith(('60', '68')) else 'sz'
                        price = reference_close(http, market + code, trade)
                    except Exception as error:
                        errors.append(f'{day} {code} 参考收盘 {error}')
                values['estimated_count' if price else 'unpriced_count'] += 1
            if price and price > 0:
                values['net_amount_cny'] += quantity * price * 10000
        for day, row in observed.items():
            if row['unpriced_count']:
                errors.append(f'{day} 股东披露缺参考价格 {row["unpriced_count"]} 笔')
        start_day = date.fromisoformat(min([first, *old_by_day]))
        stop_day = date.fromisoformat(end_day)
        result = []
        for offset in range((stop_day - start_day).days + 1):
            day = (start_day + timedelta(days=offset)).isoformat()
            zero_row = dict(date=day, net_amount_cny=0.0,
                            priced_trade_count=0, estimated_count=0, timing_conflict_count=0, unpriced_count=0)
            if day >= first:
                base = dict(observed[day]) if day in observed else zero_row
            else:
                base = dict(old_by_day[day]) if day in old_by_day else zero_row
            result.append(dict(base, **{
                field: (values[day] if day in values and values[day] is not None else base.get(field))
                for field, values in index_values.items()
            }))
        return {identity: result}, errors

    return task(store, config, 'eastmoney.shareholders', '重要股东公告净增减持', (identity,), collect, timeout=300)
