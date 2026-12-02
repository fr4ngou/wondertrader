"""原二ETF冻结资金算法的可配置输入入口；算法顺序及数值口径保持。"""
import json
from decimal import Decimal as D
from statistics import quantiles
from struct import Struct


def flow_588000(frozen, original_input, trace=None):
    """沿冻结binary_run.py的五日算法，只由参数提供原预热文件。"""
    records = json.loads(frozen.CATALOG.read_bytes())['rows']
    shares = {int(row['date'].replace('-', '')): float(row['value'])
              for row in records if row['symbol'] == 'SSE.588000' and row['metric'] == 'etf_total_shares'}
    historic = json.loads(original_input.read_bytes(), parse_float=D)['daily'][frozen.SYMBOL]
    warmup = {int(row['date'].replace('-', '')): D(str(row['shares_yi'])) * 100000000
              for row in historic if row['shares_yi'] is not None and row['date'] >= '2023-08-01'}
    assert warmup[20240830] == 95_240_668_200 and warmup[20240328] == 91_123_168_200
    assert warmup[20240902] == shares[20240902]
    for day, value in warmup.items():
        if day < 20240902:
            shares[day] = float(value)
    blob = frozen.PRICE.read_bytes()
    raw = list(Struct('<IIQ9d').iter_unpack(frozen.ZstdDecompressor().decompress(blob[20:])))
    assert all(a[0] < b[0] for a, b in zip(raw, raw[1:]))
    close = {row[0]: row[6] for row in raw}
    days = [day for day in close if min(shares) <= day <= frozen.LAST]
    assert set(days) <= shares.keys()
    rates, rolling, signal = [], [], {}
    short = long = dea = None
    prev_hist = 0
    for previous, day in zip(days, days[1:]):
        rate = (shares[day] - shares[previous]) * close[day] / (shares[previous] * close[previous])
        rates.append(rate)
        short = rate if short is None else short + (rate - short) * 2 / 13
        long = rate if long is None else long + (rate - long) * 2 / 27
        dif = short - long
        dea = dif if dea is None else dea + (dif - dea) * 2 / 10
        hist = dif - dea
        if len(rates) >= 5:
            total = sum(rates[-5:])
            if len(rolling) >= 252:
                percentiles = quantiles(rolling[-252:], n=100, method='inclusive')
                p5, p95 = percentiles[4], percentiles[94]
                signal[day] = (bool(prev_hist <= 0 < hist and total > 0 and total >= p95),
                               bool(prev_hist >= 0 > hist and total < 0 and total <= p5),
                               hist, total, p5, p95)
                if trace is not None:
                    trace.append(dict(date=day, total_shares=shares[day],
                                      net_flow_cny=(shares[day] - shares[previous]) * close[day],
                                      net_flow_rate=rate, flow_5d=total, p5=p5, p95=p95,
                                      dif=dif, dea=dea, histogram=hist,
                                      large_golden_cross=signal[day][0], large_death_cross=signal[day][1]))
            rolling.append(total)
        prev_hist = hist
    return signal, str(frozen.PRICE), str(frozen.CATALOG)


def flow_510300(frozen, original_input, trace=None, *, accumulation_days=5, half_life=None):
    """保持冻结510300的累积日数/半衰分支，路径由外层配置解析后传入。"""
    weights = tuple(2 ** (-age / half_life) for age in range(251, -1, -1)) if half_life else None
    records = json.loads(frozen.CATALOG.read_bytes())['rows']
    shares = {int(row['date'].replace('-', '')): float(row['value'])
              for row in records if row['symbol'] == 'SSE.510300' and row['metric'] == 'etf_total_shares'}
    historic = json.loads(original_input.read_bytes(), parse_float=D)['daily'][frozen.SYMBOL]
    warmup = {int(row['date'].replace('-', '')): round(D(str(row['shares_yi'])) * 100000000)
              for row in historic if row['shares_yi'] is not None and row['date'] >= '2023-08-01'}
    assert warmup[20240830] == 85_261_987_700 and warmup[20240328] == 55_510_687_700
    assert warmup[20240902] == shares[20240902]
    for day, value in warmup.items():
        if day < 20240902:
            shares[day] = float(value)
    blob = frozen.PRICE.read_bytes()
    raw = list(Struct('<IIQ9d').iter_unpack(frozen.ZstdDecompressor().decompress(blob[20:])))
    assert all(a[0] < b[0] for a, b in zip(raw, raw[1:]))
    close = {row[0]: row[6] for row in raw}
    days = [day for day in close if min(shares) <= day <= frozen.LAST]
    assert set(days) <= shares.keys()
    rates, rolling, signal = [], [], {}
    short = long = dea = None
    prev_hist = 0
    for previous, day in zip(days, days[1:]):
        rate = (shares[day] - shares[previous]) * close[day] / (shares[previous] * close[previous])
        rates.append(rate)
        short = rate if short is None else short + (rate - short) * 2 / 13
        long = rate if long is None else long + (rate - long) * 2 / 27
        dif = short - long
        dea = dif if dea is None else dea + (dif - dea) * 2 / 10
        hist = dif - dea
        if len(rates) >= accumulation_days:
            total = sum(rates[-accumulation_days:])
            if len(rolling) >= 252:
                history = rolling[-252:]
                if weights is None:
                    percentiles = quantiles(history, n=100, method='inclusive')
                    p5, p95 = percentiles[4], percentiles[94]
                else:
                    p5, p95 = frozen.weighted_thresholds(history, weights)
                signal[day] = (bool(prev_hist <= 0 < hist and total > 0 and total >= p95),
                               bool(prev_hist >= 0 > hist and total < 0 and total <= p5),
                               hist, total, p5, p95)
                if trace is not None:
                    trace.append(dict(date=day, total_shares=shares[day],
                                      net_flow_cny=(shares[day] - shares[previous]) * close[day],
                                      net_flow_rate=rate, p5=p5, p95=p95,
                                      dif=dif, dea=dea, histogram=hist,
                                      large_golden_cross=signal[day][0], large_death_cross=signal[day][1],
                                      **{f'flow_{accumulation_days}d': total}))
            rolling.append(total)
        prev_hist = hist
    return signal, str(frozen.PRICE), str(frozen.CATALOG)
