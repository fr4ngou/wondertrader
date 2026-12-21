"""A reviewed exchange calendar is fixed for the lifetime of a Proxy process."""
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path


def _date(day):
    if type(day) is not int or not 19000101 <= day <= 21991231:
        raise ValueError('日历日期必须是八位整数')
    return datetime.strptime(str(day), '%Y%m%d').date()


def calendar_version(data):
    body = {k: data[k] for k in ('calendar_coverage', 'calendar_weekday_closures')}
    encoded = json.dumps(body, sort_keys=True, separators=(',', ':')).encode()
    return sha256(encoded).hexdigest()


def market_closed(day, calendar):
    """周末直接休市，工作日须有覆盖当天的沪深休市记录。"""
    if day.weekday() >= 5:
        return True
    date_code = day.year * 10000 + day.month * 100 + day.day
    bounds = calendar.get('calendar_coverage', {})
    holidays = calendar.get('calendar_weekday_closures', {})
    for market in ('SH', 'SZ'):
        first, last = bounds.get(market, (0, 0))
        if not first <= date_code <= last or date_code not in holidays.get(market, ()):
            return False
    return True


def load_calendar(path):
    path = Path(path)
    if path.stat().st_size > 1024 * 1024:
        raise ValueError('日历文件过大')
    doc = json.loads(path.read_bytes())
    if not isinstance(doc, dict) or set(doc) != {'version', 'source', 'calendar_coverage', 'calendar_weekday_closures'}:
        raise ValueError('无效日历格式')
    if not isinstance(doc['source'], str) or not doc['source'].strip() or doc['version'] != calendar_version(doc):
        raise ValueError('日历来源或版本错误')
    bounds, holidays = doc['calendar_coverage'], doc['calendar_weekday_closures']
    for table in (bounds, holidays):
        if not isinstance(table, dict) or set(table) != {'SH','SZ'}:
            raise ValueError('日历需要同时覆盖沪深交易所')
    for market, dates in bounds.items():
        first, last = dates
        if _date(first) > _date(last):
            raise ValueError('日历范围倒置')
        days = holidays[market]
        if not isinstance(days, list) or days != sorted(set(days)) or any(
                _date(day).weekday() >= 5 or not first <= day <= last for day in days):
            raise ValueError('休市日必须是范围内有序、不重复的工作日')
    return doc


def configure_calendar(cfg, directory):
    profile = cfg['channel']['profile']
    file = Path(directory) / '.manager/calendar.json'
    if file.exists():
        calendar = load_calendar(file)
        cfg['channel'] = dict(cfg['channel'], profile=dict(
            profile, calendar_coverage=calendar['calendar_coverage'],
            calendar_weekday_closures=calendar['calendar_weekday_closures']))
        cfg['runtime_calendar'] = calendar
    elif 'calendar_coverage' in profile and 'calendar_weekday_closures' in profile:
        version = calendar_version(profile)
        cfg['calendar_version'] = version
        cfg['runtime_calendar'] = dict(
            version=version,
            calendar_coverage=profile['calendar_coverage'],
            calendar_weekday_closures=profile['calendar_weekday_closures'],
        )
