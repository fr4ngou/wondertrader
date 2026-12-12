"""核验 WT 采集工作区，发布标准历史 DSB。每次处理一个已归档交易日。"""
import ctypes as C
from configparser import ConfigParser
from datetime import datetime, time, timedelta
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import grpc

from history.bars import SHANGHAI, close_time, day_number, expected_recent, from_day
from proxy.collection_profile import STOCK_OR_ETF
from manager.runtime import _lease, _load, _save


PERIODS = {'m1': ('min1', 'm1', 240), 'm5': ('min5', 'm5', 48), 'd1': ('day', 'd', 1)}
EXCHANGE = {'SH': 'SSE', 'SZ': 'SZSE'}


class Bar(C.Structure):
    """WtDtHelper 的公开 WTSBarStruct 布局。"""
    _pack_ = 8
    _fields_ = [('date', C.c_uint32), ('reserve', C.c_uint32), ('time', C.c_uint64),
                *[(key, C.c_double) for key in ('open', 'high', 'low', 'close', 'settle',
                                               'money', 'vol', 'hold', 'diff')]]


class Dsb:
    def __init__(self, library):
        self.lib = C.CDLL(str(library))
        self.bar_callback = C.CFUNCTYPE(None, C.POINTER(Bar), C.c_uint32, C.c_bool)
        self.count_callback = C.CFUNCTYPE(None, C.c_uint32)
        self.lib.read_dsb_bars.argtypes = [C.c_char_p, self.bar_callback, self.count_callback, C.c_void_p]
        self.lib.read_dsb_bars.restype = C.c_uint32
        self.lib.store_bars.argtypes = [C.c_char_p, C.POINTER(Bar), C.c_int, C.c_char_p, C.c_void_p]
        self.lib.store_bars.restype = C.c_bool

    def read(self, path):
        if not path.exists():
            return []
        chunks, counts = [], []

        @self.bar_callback
        def bars(pointer, count, _last):
            chunks.append(C.string_at(pointer, count * C.sizeof(Bar)))

        count = self.lib.read_dsb_bars(str(path).encode(), bars, self.count_callback(counts.append), None)
        payload = b''.join(chunks)
        if not count or counts != [count] or len(payload) != count * C.sizeof(Bar):
            raise ValueError(f'原生 Reader 未读回完整 DSB：{path}')
        return list((Bar * count).from_buffer_copy(payload))

    def publish_ticks(self, source, target):
        import shutil
        if not source.is_file() or source.stat().st_size == 0:
            raise ValueError('缺少 Tick 源文件')
        target.parent.mkdir(parents=True, exist_ok=True)
        tick_callback = C.CFUNCTYPE(None, C.c_void_p, C.c_uint32, C.c_bool)
        reader = self.lib.read_dsb_ticks
        reader.argtypes = [C.c_char_p, tick_callback, self.count_callback, C.c_void_p]
        reader.restype = C.c_uint32
        with TemporaryDirectory(prefix='.pending-', dir=target.parent) as directory:
            staged = Path(directory) / target.name
            shutil.copyfile(source, staged)
            counts, batches = [], []
            received = tick_callback(lambda ptr, size, last: batches.append(size if ptr else 0))
            count = reader(str(staged).encode(), received, self.count_callback(counts.append), None)
            if not count or counts != [count] or sum(batches) != count:
                raise ValueError('原生 Reader 未读回完整 Tick 文件')
            os.replace(staged, target)

    def publish(self, path, rows, wt_period):
        path.parent.mkdir(parents=True, exist_ok=True)
        content = (Bar * len(rows))(*rows)
        with TemporaryDirectory(prefix='.pending-', dir=path.parent) as directory:
            staged = Path(directory) / path.name
            if not self.lib.store_bars(str(staged).encode(), content, len(rows), wt_period.encode(), None):
                raise OSError('原生 Writer 写入 DSB 失败')
            readback = self.read(staged)
            if b''.join(map(bytes, readback)) != bytes(content):
                raise ValueError('原生 Reader 回读结果与待发布数据不同')
            os.replace(staged, path)


def archived_through(staging):
    marker = ConfigParser(interpolation=None)
    marker.read(staging / 'marker.ini', encoding='ascii')
    return marker.getint('markers', 'SD0930', fallback=0)


def archive_ready(staging, day):
    return archived_through(staging) >= day


def label(stamp, period):
    date = day_number(stamp.date())
    if period == 'd1':
        return date, 0
    close = close_time(stamp, period)
    return date, (date - 19900000) * 10000 + close.hour * 100 + close.minute


def label_of(row, period):
    return row.date, 0 if period == 'd1' else row.time


def valid(row):
    return (all(math.isfinite(value) and value > 0 for value in (row.open, row.high, row.low, row.close))
            and row.low <= min(row.open, row.close) <= max(row.open, row.close) <= row.high
            and all(math.isfinite(value) and value >= 0 for value in (row.vol, row.money)))


def index(rows, period):
    labels = [label_of(row, period) for row in rows]
    if labels != sorted(set(labels)):
        raise ValueError('归档存在乱序或重复的时间标签')
    return dict(zip(labels, rows))


def take_day(codec, source, staging, published, day, symbol, period, *, reconcile=False):
    market = EXCHANGE[symbol[-2:]]
    code = symbol[:6]
    directory, wt_period, count = PERIODS[period]
    relative = Path('his') / directory / market / (code + '.dsb')
    start = datetime.combine(from_day(day), time(), SHANGHAI)
    end = start + timedelta(days=1)
    expected = [label(stamp, period) for stamp in expected_recent([day], period, start, end, count)]
    # 临时读区和正式读区分开。补数后恢复的分钟以窗口标签定位，拒绝重复发布。
    try:
        staged = index((row for row in codec.read(staging / relative) if row.date == day), period)
    except (OSError, ValueError):
        staged = {}
    have = {key: staged[key] for key in expected if key in staged and valid(staged[key])}
    version = None
    if len(have) != count or reconcile:
        result = source.query(f'{market}.{code}', period, start, end, as_of=end)
        # QMT may include an auction bar before the continuous trading window.
        # The canonical WT archive uses the closed continuous-session labels above.
        expected_labels = set(expected)
        corrected = {}
        for data in result.bars:
            key = label(data.start, period)
            if key not in expected_labels:
                continue
            if key in corrected:
                return False, None
            corrected[key] = Bar(date=key[0], time=key[1], open=data.open, high=data.high,
                                 low=data.low, close=data.close, vol=data.volume, money=data.amount)
        if not result.complete or tuple(corrected) != tuple(expected) or not all(map(valid, corrected.values())):
            return False, None
        # 有缺口时采用同一来源的完整日，覆盖可能受丢 Tick 影响的相邻分钟量价。
        have = corrected
        version = result.source_version
    path = published / relative
    before = index(codec.read(path), period)
    merged = {key: row for key, row in before.items() if key[0] != day}
    merged.update(have)
    labels = sorted(merged)
    if labels != list(before) or any(bytes(merged[key]) != bytes(before[key]) for key in labels):
        codec.publish(path, [merged[key] for key in labels], wt_period)
    return True, version


def publish_day(codec, source, staging, published, day, symbols, *,
                reconcile=False, refresh=False, should_stop=None, manifest_version=None, archive_tick=False):
    """收盘标记与原生回读都通过后发布，失败证券下次沿交易日重试。"""
    if (staging == published or staging.is_relative_to(published) or published.is_relative_to(staging)
            or (published.exists() and os.path.samefile(staging, published))):
        raise ValueError('采集工作区与正式历史目录必须分开')
    if not archive_ready(staging, day):
        raise ValueError('尚未读到 WT 的当日归档完成标记')
    if not symbols or any(not STOCK_OR_ETF.fullmatch(code) for code in symbols):
        raise ValueError('采集证券清单无效')
    published.mkdir(parents=True, exist_ok=True)
    versions = {}
    finished = set()
    ordered = sorted(set(symbols))
    receipt_file = published / f'qmt-archive-{day}.json'
    with _lease(published / 'qmt-archive.lock') as acquired:
        if not acquired:
            raise RuntimeError('已经有一个收盘任务在写入正式历史目录')
        old = _load(receipt_file)
        if (old.get('symbols') == ordered and old.get('reconcile') == reconcile and old.get('staging') == str(staging)
                and old.get('manifest_version') == manifest_version and old.get('archive_tick', False) == archive_tick
                and not (refresh and old.get('state') == 'published')):
            finished.update(old.get('finished', ()))
            versions.update(old.get('source_versions', {}))
        failures = {}
        receipt = dict(schema='qmt.collection-publication.v1', day=day, symbols=ordered,
                       staging=str(staging), reconcile=reconcile, state='pending', failures=failures,
                       source_versions=versions)
        if archive_tick:
            receipt['archive_tick'] = True
        if manifest_version is not None:
            receipt['manifest_version'] = manifest_version
        _save(receipt_file, dict(receipt, finished=sorted(finished)))
        for pos, symbol in enumerate(ordered, 1):
            if should_stop is not None and should_stop():
                receipt.update(state='pending', finished=sorted(finished))
                _save(receipt_file, receipt)
                return receipt
            for period in PERIODS:
                key = f'{symbol}/{period}'
                market = EXCHANGE[symbol[-2:]]
                if key in finished and (published/'his'/PERIODS[period][0]/market/(symbol[:6]+'.dsb')).is_file():
                    continue
                finished.discard(key)
                versions.pop(key, None)
                try:
                    complete, version = take_day(codec, source, staging, published, day, symbol, period,
                                                 reconcile=reconcile)
                    if not complete:
                        failures[key] = 'source_incomplete'
                    else:
                        finished.add(key)
                        if version is not None:
                            versions[key] = version
                except (OSError, ValueError, grpc.RpcError) as error:
                    failures[key] = type(error).__name__
            if archive_tick:
                tick_key = f'{symbol}/tick'
                tick_path = Path('his/ticks') / EXCHANGE[symbol[-2:]] / str(day) / (symbol[:6]+'.dsb')
                if tick_key not in finished or not (published/tick_path).is_file():
                    finished.discard(tick_key)
                    try:
                        codec.publish_ticks(staging/tick_path, published/tick_path)
                        finished.add(tick_key)
                    except (OSError, ValueError, AttributeError) as error:
                        failures[tick_key] = type(error).__name__
            if pos % 32 == 0 and pos != len(ordered):
                _save(receipt_file, dict(receipt, finished=sorted(finished)))
        receipt.update(state='pending' if failures else 'published', finished=sorted(finished))
        _save(receipt_file, receipt)
    return receipt
