"""计算观察任务和读侧使用的交易日日历。"""

from datetime import date, timedelta

from .source_errors import SourceFailure
from guanheng_market_client.exchange_calendar import official_calendar as _official_calendar, last_open_day as _last_open_day, CalendarFailure


# 未迁入官方日历时沿用已知的境内交易所休市日。
CN_HOLIDAYS = frozenset(('2020-01-01',
 '2020-01-24',
 '2020-01-25',
 '2020-01-26',
 '2020-01-27',
 '2020-01-28',
 '2020-01-29',
 '2020-01-30',
 '2020-04-04',
 '2020-04-05',
 '2020-04-06',
 '2020-05-01',
 '2020-05-02',
 '2020-05-03',
 '2020-05-04',
 '2020-05-05',
 '2020-06-25',
 '2020-06-26',
 '2020-06-27',
 '2020-10-01',
 '2020-10-02',
 '2020-10-03',
 '2020-10-04',
 '2020-10-05',
 '2020-10-06',
 '2020-10-07',
 '2020-10-08',
 '2021-01-01',
 '2021-01-02',
 '2021-01-03',
 '2021-02-11',
 '2021-02-12',
 '2021-02-13',
 '2021-02-14',
 '2021-02-15',
 '2021-02-16',
 '2021-02-17',
 '2021-04-03',
 '2021-04-04',
 '2021-04-05',
 '2021-05-01',
 '2021-05-02',
 '2021-05-03',
 '2021-05-04',
 '2021-05-05',
 '2021-06-12',
 '2021-06-13',
 '2021-06-14',
 '2021-09-19',
 '2021-09-20',
 '2021-09-21',
 '2021-10-01',
 '2021-10-02',
 '2021-10-03',
 '2021-10-04',
 '2021-10-05',
 '2021-10-06',
 '2021-10-07',
 '2022-01-01',
 '2022-01-02',
 '2022-01-03',
 '2022-01-31',
 '2022-02-01',
 '2022-02-02',
 '2022-02-03',
 '2022-02-04',
 '2022-02-05',
 '2022-02-06',
 '2022-04-03',
 '2022-04-04',
 '2022-04-05',
 '2022-04-30',
 '2022-05-01',
 '2022-05-02',
 '2022-05-03',
 '2022-05-04',
 '2022-06-03',
 '2022-06-04',
 '2022-06-05',
 '2022-09-10',
 '2022-09-11',
 '2022-09-12',
 '2022-10-01',
 '2022-10-02',
 '2022-10-03',
 '2022-10-04',
 '2022-10-05',
 '2022-10-06',
 '2022-10-07',
 '2022-12-31',
 '2023-01-01',
 '2023-01-02',
 '2023-01-21',
 '2023-01-22',
 '2023-01-23',
 '2023-01-24',
 '2023-01-25',
 '2023-01-26',
 '2023-01-27',
 '2023-04-05',
 '2023-04-29',
 '2023-04-30',
 '2023-05-01',
 '2023-05-02',
 '2023-05-03',
 '2023-06-22',
 '2023-06-23',
 '2023-06-24',
 '2023-09-29',
 '2023-09-30',
 '2023-10-01',
 '2023-10-02',
 '2023-10-03',
 '2023-10-04',
 '2023-10-05',
 '2023-10-06',
 '2023-12-30',
 '2023-12-31',
 '2024-01-01',
 '2024-02-09',
 '2024-02-10',
 '2024-02-11',
 '2024-02-12',
 '2024-02-13',
 '2024-02-14',
 '2024-02-15',
 '2024-02-16',
 '2024-02-17',
 '2024-04-04',
 '2024-04-05',
 '2024-04-06',
 '2024-05-01',
 '2024-05-02',
 '2024-05-03',
 '2024-05-04',
 '2024-05-05',
 '2024-06-10',
 '2024-09-15',
 '2024-09-16',
 '2024-09-17',
 '2024-10-01',
 '2024-10-02',
 '2024-10-03',
 '2024-10-04',
 '2024-10-05',
 '2024-10-06',
 '2024-10-07',
 '2025-01-01',
 '2025-01-28',
 '2025-01-29',
 '2025-01-30',
 '2025-01-31',
 '2025-02-01',
 '2025-02-02',
 '2025-02-03',
 '2025-02-04',
 '2025-04-04',
 '2025-04-05',
 '2025-04-06',
 '2025-05-01',
 '2025-05-02',
 '2025-05-03',
 '2025-05-04',
 '2025-05-05',
 '2025-05-31',
 '2025-06-01',
 '2025-06-02',
 '2025-10-01',
 '2025-10-02',
 '2025-10-03',
 '2025-10-04',
 '2025-10-05',
 '2025-10-06',
 '2025-10-07',
 '2025-10-08',
 '2026-01-01',
 '2026-01-02',
 '2026-01-03',
 '2026-02-15',
 '2026-02-16',
 '2026-02-17',
 '2026-02-18',
 '2026-02-19',
 '2026-02-20',
 '2026-02-21',
 '2026-02-22',
 '2026-02-23',
 '2026-04-04',
 '2026-04-05',
 '2026-04-06',
 '2026-05-01',
 '2026-05-02',
 '2026-05-03',
 '2026-05-04',
 '2026-05-05',
 '2026-06-19',
 '2026-06-20',
 '2026-06-21',
 '2026-09-25',
 '2026-09-26',
 '2026-09-27',
 '2026-10-01',
 '2026-10-02',
 '2026-10-03',
 '2026-10-04',
 '2026-10-05',
 '2026-10-06',
 '2026-10-07'))


def cn_open_days(rows, first, last):
    """优先使用源表的开闭市记录，缺日按内置日历确定。"""
    official = {str(row['date']): row['is_open'] for row in rows}
    day = date.fromisoformat(first)
    end = date.fromisoformat(last)
    result = []
    while day <= end:
        key = day.isoformat()
        if official.get(key, day.weekday() < 5 and key not in CN_HOLIDAYS):
            result.append(key)
        day += timedelta(days=1)
    return result


def official_calendar(config, *, check=lambda: None):
    try:
        return _official_calendar(config, check=check)
    except CalendarFailure as error:
        raise SourceFailure(str(error)) from error


def last_open_day(config, end, *, check=lambda: None):
    try:
        return _last_open_day(config, end, check=check)
    except CalendarFailure as error:
        raise SourceFailure(str(error)) from error


def comparison_calendars(tables, markets, config):
    """A configured official calendar fails closed outside its admitted coverage."""
    calendars = {}
    metadata = {}
    for market, symbol in (('cn', 'sh000001'), ('hk', 'hkHSCEI')):
        source = config.get('calendars', {}).get(market, {})
        if source.get('kind') == 'official-exchange-calendar/v1':
            rows, meta = official_calendar(source)
            start, end = source['coverage_start'], source['coverage_end']
            active = {r['date'] for r in rows if r['is_open']}
            observed = {d for d in markets[symbol] if d >= config['base_date']}
            if any(d < start or d > end for d in observed):
                raise SourceFailure('official_calendar_outside_coverage')
            latest = max(observed, default=config['base_date'])
            missing = {d for d in active if config['base_date'] <= d <= latest} - observed
            if missing:
                raise SourceFailure('official_calendar_price_days_missing')
            meta.update(excluded_provider_dates=sorted(observed-active),
                        observed_through=latest,
                        official_history_verified=latest <= source['verified_through'],
                        qualification=source['method'] if latest <= source['verified_through'] else 'official_annual_schedule_with_provider_days')
            calendars[market] = active
            metadata[market] = meta
        else:
            closed = set(config.get('closed_dates', {}).get(market, []))
            if market == 'cn':
                closed.update(r['date'] for r in tables.get('source.cn_calendar', []) if not r['is_open'])
            calendars[market] = set(markets[symbol]) - closed
            metadata[market] = dict(id=source.get('id', market+'.provider-days'),
                source=source,
                official_history_verified=False, qualification='provider_days_with_verified_closure_overrides')
    return calendars, metadata
