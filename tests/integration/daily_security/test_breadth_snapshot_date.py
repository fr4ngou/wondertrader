"""WT 日事实使用当日证券池及前收计算宽度。"""

from integrations.guanheng.obs_compat.market_breadth import stock_day_counts
from integrations.guanheng.obs_compat.stock_universe import listed_codes, shsz_listings


def test_historical_breadth_uses_each_sessions_listed_members():
    """历史池和当前池不同，分别计算各自的分母。"""
    listings = shsz_listings(['code', 'type', 'ipoDate', 'outDate'], [
        ['sh.600000', '1', '2020-01-01', ''],
        ['sz.000001', '1', '2026-11-03', ''],
    ])
    fields = ['date', 'code', 'close', 'preclose', 'volume', 'turn', 'tradestatus', 'qualification']
    for day, expected in [('2026-11-02', ['sh.600000']), ('2026-11-03', ['sh.600000', 'sz.000001'])]:
        members = sorted(listed_codes(listings, day))
        assert members == expected
        rows = [[day, symbol, '10.5', '10', '1500', '6', '1', 'qualified'] for symbol in members]
        counts = stock_day_counts(fields, rows, members, day)
        assert counts['market_count'] == counts['advancing_count'] == len(expected)
