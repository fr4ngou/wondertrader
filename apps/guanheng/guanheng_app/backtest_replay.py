"""Read bounded observations from the same WT run, independent of current market data."""
from bisect import bisect_left
from datetime import datetime
from hashlib import sha256
from math import isfinite
import re

from guanheng_market_client.runtime_status import _open_status_file
from . import wtpy_archive as archive
from .job_publication import owned_output

BARS = 'replay-bars.json'


def _read(folder, name, limit):
    with _open_status_file(archive._local_file(folder, name)) as f:
        archive._owns_file(f)
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('回放记录超限')
    return raw


def _number(v):
    return type(v) in (int, float) and isfinite(v)


def progress(root, directory, status):
    """读取失败不改变进程状态。日期覆盖进度仅供参考，完成仍须等待回执。"""
    try:
        output = owned_output(root, directory)
        if output is None:
            return None
        data = archive._json(_read(output, 'replay-progress.json', 32768))
        metric, points = data['metric'], data['points']
        if (data['job'] != directory.name or metric not in ('net', 'floating', 'equity')
                or not isinstance(points, list) or not 1 <= len(points) <= 300):
            return None
        first = datetime.fromisoformat(status['start'] + 'T09:30')
        last = datetime.fromisoformat(status['end'] + 'T15:00')
        previous = None
        for stamp, value in points:
            archive._stamp(stamp, '%Y%m%d' if len(stamp) == 8 else '%Y%m%d%H%M')
            current = datetime.strptime(stamp+'1500' if len(stamp) == 8 else stamp, '%Y%m%d%H%M')
            if (not _number(value) or previous and current <= previous
                    or not first.date() <= current.date() <= last.date()):
                return None
            previous = current
        percent = max(0, min(100, int((current - first) / (last - first) * 100)))
        return dict(metric=metric, points=points, percent=percent)
    except (OSError, TypeError, ValueError, KeyError, ArithmeticError):
        return None


class Replay:
    """按证券和回放时间关联成交。CTA 使用收柱时刻，Tick 回放按自然分钟合成。"""
    def __init__(self, directory, evidence, include, check):
        self.series = {}
        self.index = {}
        self.unmatched = 0
        if not (directory/BARS).is_file():
            return
        raw = _read(directory, BARS, 16*1024*1024)
        evidence[BARS] = sha256(raw).hexdigest()
        if not include:
            return
        data = archive._json(raw)
        if not isinstance(data, dict) or not isinstance(data.get('series'), dict):
            raise ValueError('回放格式无效')
        self.period = data['period']
        if self.period not in ('tick','d1','m1','m5') or not 1 <= len(data['series']) <= 128:
            raise ValueError('无效回放周期或标的数量')
        for code, rows in data['series'].items():
            check()
            if not re.fullmatch(r'[A-Za-z0-9_+.@-]{1,80}', code) or not 1 <= len(rows) <= 100000:
                raise ValueError('回放标的或记录数无效')
            stamps = []
            for i, (stamp, o, h, low, c) in enumerate(rows):
                if i % 512 == 0:
                    check()
                archive._stamp(stamp, '%Y%m%d' if self.period == 'd1' else '%Y%m%d%H%M')
                if (stamps and stamp <= stamps[-1] or not all(_number(v) for v in (o,h,low,c))
                        or not 0 < low <= min(o,c) <= max(o,c) <= h):
                    raise ValueError('无效回放 K 线')
                stamps.append(stamp)
            self.series[code] = dict(bars=rows, markers={})
            self.index[code] = stamps

    def match(self, code, stamp, side, index):
        if not self.series:
            return
        target = stamp[:8] if self.period == 'd1' else stamp[:12]
        stamps = self.index.get(code, ())
        i = bisect_left(stamps, target)
        if i == len(stamps) or not self._same_bar(stamps[i], target):
            self.unmatched += 1
            return
        counts = self.series[code]['markers'].setdefault(stamps[i], dict(buy=0, sell=0, first=index))
        counts[side.lower()] += 1

    def _same_bar(self, end, target):
        if end == target:
            return True
        if self.period in ('d1', 'tick') or end[:8] != target[:8]:
            return False
        def minutes(t):
            return int(t[8:10])*60 + int(t[10:])
        delta = minutes(end) - minutes(target)
        return delta < int(self.period[1:]) or (target[8:] in ('0930', '1300') and delta == int(self.period[1:]))

    def public(self):
        return dict(period=self.period, series=self.series, unmatched=self.unmatched)
