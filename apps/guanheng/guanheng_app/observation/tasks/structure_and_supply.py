"""用公开日线和融资披露更新市场结构观察。"""

from bisect import bisect_left
from datetime import date, timedelta

from .. import ant_indices, broker_heat, buyback_announced, ipo_supply, market_structure
from .common import closes, merge_rows, number, read_rows, task, window
from .eastmoney_disclosures import margin_purchases
from .supply_reports import buyback_amounts, ipo_amounts, reduction_amounts

CSI_INDEX = 'https://www.csindex.com.cn/csindex-home/perf/index-perf'
INDEX_TABLES = market_structure.INDEX_TABLES


def broker_spec(store, config):
    """独立更新券商交易生态热度及事件。"""
    def collect(http):
        """按指标预热区间读融资买入额与三个标的。"""
        days, first = window(store, config, (broker_heat.METRIC,), warmup=broker_heat.PERIOD)
        if not days:
            return {}, ['请求区间内无交易日']
        prices = {identity: closes(http, symbol, days[0], days[-1], adjusted=adjusted)
                  for identity, symbol, adjusted in (
                      (broker_heat.CSI300_INDEX, 'sh000300', False),
                      (broker_heat.BROKER, 'sz300059', True),
                      (broker_heat.ETF, 'sh512880', True))}
        purchases = margin_purchases(http, days[0], days[-1])
        rows = broker_heat.calculate(days, prices, purchases, first)
        missing = [row['date'] for row in rows if not broker_heat.row_complete(row)]
        return {broker_heat.METRIC: [row for row in rows if broker_heat.row_complete(row)]}, (
            [f'券商热度缺少 {", ".join(missing)} 的融资或行情窗口'] if missing else [])

    return task(store, config, 'broker_heat', broker_heat.LABEL, (broker_heat.METRIC,), collect)


def csi_rows(http, code, first, last):
    """读取中证指数官网日线，成交额沿公开表的亿元口径。"""
    from datetime import date

    params = dict(indexCode=code, startDate=first.replace('-', ''), endDate=last.replace('-', ''))
    packet = http.get_json(CSI_INDEX, params=params, headers={'Referer': 'https://www.csindex.com.cn/'})
    if str(packet.get('code')) != '200' or not isinstance(packet.get('data'), list):
        raise ValueError(f'中证指数 {code} 响应格式变化')
    rows = []
    for item in packet['data']:
        day = date.fromisoformat(item['tradeDate']).isoformat()
        close = number(item['close'])
        if item['indexCode'] == code and first <= day <= last and close is not None and close > 0:
            rows.append(dict(date=day, close=close, amount_billion=number(item.get('tradingValue'))))
    return rows


def index_spec(store, config):
    """独立更新指数源表及中证2000的研究投影。"""
    outputs = (*INDEX_TABLES.values(), market_structure.SMALL)

    def collect(http):
        """小盘指数成交额使用公开原始日线，和沪深300同期计算。"""
        days, first = window(store, config, outputs, warmup=market_structure.PERIOD + 25)
        if not days:
            return {}, ['请求区间内无交易日']
        result, errors = {}, []
        for code, identity in INDEX_TABLES.items():
            try:
                if code == '932000':
                    result[identity] = csi_rows(http, code, days[0], days[-1])
                else:
                    prices = closes(http, 'sh' + code, days[0], days[-1])
                    result[identity] = [dict(date=day, close=price) for day, price in prices.items()]
            except Exception as error:
                errors.append(f'{code} {error}')
        tables = {identity: merge_rows(read_rows(store, identity), result.get(identity, []))
                  for identity in INDEX_TABLES.values()}
        tables[ant_indices.TABLE] = read_rows(store, ant_indices.TABLE)
        effective = ant_indices.overlay_tables(tables)
        small = {row['date']: row for row in effective[INDEX_TABLES['932000']]}
        reference = {row['date']: row['close'] for row in effective[INDEX_TABLES['000300']]}
        rows = market_structure.calculate(market_structure.SMALL, days,
            [small.get(day, {}).get('close') for day in days],
            [reference.get(day) for day in days],
            amounts=[small.get(day, {}).get('amount_billion') for day in days])
        result[market_structure.SMALL] = [row for row in rows if row['date'] >= first and row.get('score') is not None]
        missing = [row['date'] for row in rows if row['date'] >= first and row.get('score') is None]
        if missing:
            errors.append(f'中证2000指标缺 {", ".join(missing)} 的行情或计算窗口')
        return result, errors

    return task(store, config, 'structure_index', '中证2000与市场结构指数', outputs, collect)


def ipo_spec(store, config):
    """用独立公开报表更新科创50供给压强。"""
    outputs = (ipo_supply.METRIC, buyback_announced.TABLE)

    def collect(http):
        """保留已确认回购日，并按完整二十日窗口计算比例。"""
        days, first = window(store, config, (ipo_supply.METRIC,), warmup=ipo_supply.PERIOD + 1)
        if len(days) < 2:
            return {}, ['请求区间内交易日不足']
        errors = []
        closes_by_day = closes(http, 'sh000688', days[0], days[-1])
        # 行情漏日不改变交易日窗口，也不改变公告归属日期。
        previous, *sessions = days
        first_day = date.fromisoformat(previous)
        elapsed = (date.fromisoformat(sessions[-1]) - first_day).days
        natural = [(first_day + timedelta(days=offset)).isoformat() for offset in range(1, elapsed+1)]
        results = {}
        try:
            ipo = ipo_amounts(http, sessions)
        except Exception as error:
            ipo = {}
            errors.append(f'IPO {error}')
        try:
            reductions = reduction_amounts(http, sessions, previous)
        except Exception as error:
            reductions = {}
            errors.append(f'减持 {error}')
        try:
            announced, fresh = buyback_amounts(http, store, natural, errors)
            buyback = dict.fromkeys(sessions, 0.0)
            unknown = set()
            for day in natural:
                effective = sessions[bisect_left(sessions, day)]
                if day not in announced:
                    unknown.add(effective)
                else:
                    buyback[effective] += announced[day]
            for day in unknown:
                del buyback[day]
            if fresh:
                results[buyback_announced.TABLE] = fresh
        except Exception as error:
            buyback = {}
            errors.append(f'回购 {error}')
        inputs = dict(ipo=ipo, reduction=reductions, buyback=buyback)
        for identity, series in inputs.items():
            gaps = sorted(set(sessions) - series.keys())
            if gaps:
                errors.append(f'{identity} 缺 {", ".join(gaps)}')
        rows = ipo_supply.calculate(sessions, closes_by_day, inputs, first)
        results[ipo_supply.METRIC] = [row for row in rows if ipo_supply.row_complete(row)]
        missing = [row['date'] for row in rows if not ipo_supply.row_complete(row)]
        if missing:
            errors.append(f'供给比需补齐数据 {", ".join(missing)}')
        return results, errors

    return task(store, config, 'ipo_supply', ipo_supply.LABEL, outputs, collect)
