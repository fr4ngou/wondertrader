"""核验 WT 采集工作区，发布标准历史 DSB。每次处理一个已归档交易日。"""
import ctypes as C
from collections import defaultdict
from configparser import ConfigParser
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from hashlib import sha256
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time_ns
from uuid import uuid4

import grpc

from history.bars import (MAX_CLOSED_BATCH, SHANGHAI, HistoryResult, archive_batches, day_number,
                          expected_recent, from_day, milliseconds)
from proxy.collection_profile import HISTORY_BUSY, STOCK_OR_ETF
from manager.runtime import _lease, _load, _save


PERIODS = {'m1': ('min1', 'm1'), 'm5': ('min5', 'm5'), 'd1': ('day', 'd')}
EXCHANGE = {'SH': 'SSE', 'SZ': 'SZSE'}
AUTO_RETRY_LIMIT = 3
AUTO_RETRY_DELAY_MS = 60 * 60 * 1000
SUSPENDED = 'suspended'
NO_DATA = 'no_data'
WAITING_FOR_SUSPENSION = 'waiting_for_suspension'
WAITING_FOR_SINGLE_QUERY = 'waiting_for_single_query'
WAITING = {WAITING_FOR_SUSPENSION, WAITING_FOR_SINGLE_QUERY}
SUSPENSION_EVIDENCE_VERSION = 3


def has_legacy_suspensions(record):
    return bool(record.get('suspended')) and record.get('suspension_evidence_version') != SUSPENSION_EVIDENCE_VERSION


def archive_retry_plan(previous, *, now_ms, mtime_ms, manual, recover_exhausted=False):
    """按交易日回执决定是否开始一轮补跑。旧回执用最后落盘时间起算。"""
    count = previous.get('auto_retry_count', 0)
    if type(count) is not int or not 0 <= count <= AUTO_RETRY_LIMIT:
        raise ValueError('归档回执的自动重试次数无效')
    last = previous.get('last_attempt_at_ms')
    if 'last_attempt_at_ms' not in previous and previous.get('in_progress') is False and previous.get('failures'):
        last = mtime_ms
    if last is not None and (type(last) is not int or last <= 0):
        raise ValueError('归档回执的上次完成时间无效')
    next_retry = (last + AUTO_RETRY_DELAY_MS if last is not None and count < AUTO_RETRY_LIMIT else None)
    recovered = previous.get('final_recovery_done') is True
    recovering = previous.get('final_recovery_started') is True
    if not manual and ((count >= AUTO_RETRY_LIMIT and (recovered or not (recover_exhausted or recovering)))
                       or (next_retry is not None and now_ms < next_retry)):
        return None
    return dict(auto_retry_count=count, auto_retry_limit=AUTO_RETRY_LIMIT,
                last_attempt_at_ms=last, next_auto_retry_at_ms=next_retry,
                final_recovery_started=recovering or (not manual and count == AUTO_RETRY_LIMIT),
                final_recovery_done=recovered)


class Bar(C.Structure):
    """WtDtHelper 的公开 WTSBarStruct 布局。"""
    _pack_ = 8
    _fields_ = [('date', C.c_uint32), ('reserve', C.c_uint32), ('time', C.c_uint64),
                *[(key, C.c_double) for key in ('open', 'high', 'low', 'close', 'settle',
                                               'money', 'vol', 'hold', 'diff')]]


def _replace_dsb(source, target):
    """Windows 读者短暂未共享删除时重试，保留原来可读的文件。"""
    deadline = monotonic() + 2
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            if getattr(exc, 'winerror', None) not in (5, 32, 33) or monotonic() >= deadline:
                raise
            sleep(.02)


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
            _replace_dsb(staged, target)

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
            _replace_dsb(staged, path)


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
    return date, (date - 19900000) * 10000 + stamp.hour * 100 + stamp.minute


def label_of(row, period):
    return row.date, 0 if period == 'd1' else row.time


def valid(row):
    return (all(math.isfinite(value) and value > 0 for value in (row.open, row.high, row.low, row.close))
            and row.low <= min(row.open, row.close) <= max(row.open, row.close) <= row.high
            and all(math.isfinite(value) and value >= 0 for value in (row.vol, row.money)))


def index(rows, period):
    result = {}
    previous = None
    for row in rows:
        key = label_of(row, period)
        if previous is not None and key <= previous:
            raise ValueError('归档存在乱序或重复的时间标签')
        result[key] = row
        previous = key
    return result


def bar_path(symbol, period):
    return Path('his') / PERIODS[period][0] / EXCHANGE[symbol[-2:]] / (symbol[:6] + '.dsb')


def day_window(day, period):
    start = datetime.combine(from_day(day), time(), SHANGHAI)
    end = start + timedelta(days=1)
    expected = tuple(label(stamp, period) for stamp in expected_recent([day], period, start, end))
    return start, end, expected


def staged_day(codec, path, day, period, expected):
    try:
        staged = index((row for row in codec.read(path) if row.date == day), period)
    except (OSError, ValueError):
        return {}
    return {key: staged[key] for key in expected if key in staged and valid(staged[key])}


def verified_bars(result, period, day):
    # QMT 返回的有效记录是当日归档内容，覆盖缺口不用于推定当天应有的根数。
    corrected = {}
    previous = None
    minutes = {'m1': 1, 'm5': 5}.get(period)
    for data in result.bars:
        stamp = data.time
        if minutes and (stamp.second or stamp.microsecond or stamp.minute % minutes):
            return None  # WT 分钟 DSB 的标签按 HHMM 保存，不对齐的来源时间不可截断。
        key = label(stamp, period)
        if key[0] != day or (previous is not None and key <= previous):
            return None
        previous = key
        corrected[key] = Bar(date=key[0], time=key[1], open=data.open, high=data.high,
                             low=data.low, close=data.close, vol=data.volume, money=data.amount)
    if not corrected or not all(map(valid, corrected.values())):
        return None
    return corrected


def _coverage(path, evidence):
    if not evidence.is_file() or not path.is_file():
        return set()
    try:
        data = _load(evidence)
        if (isinstance(data, dict) and isinstance(data.get('days'), list)
                and all(type(day) is int for day in data['days'])
                and data.get('sha256') == sha256(path.read_bytes()).hexdigest()):
            return set(data['days'])
    except (OSError, ValueError):
        pass
    return set()


def _evidence_path(path):
    if len(path.parts) >= 4 and path.parts[-4] == 'his':
        return path.parents[3] / '.coverage' / Path(*path.parts[-4:]).with_suffix('.json')
    return None


def _save_coverage(path, evidence, covered):
    if covered and path.is_file():
        evidence.parent.mkdir(parents=True, exist_ok=True)
        _save(evidence, dict(days=sorted(covered), sha256=sha256(path.read_bytes()).hexdigest()))
    else:
        evidence.unlink(missing_ok=True)


def check_retained_bars_on_empty(codec, published, symbol, period, day):
    """QMT 成功返回空数据时保留旧文件，并撤销该日的核验证据。"""
    path = published / bar_path(symbol, period)
    if not path.is_file() or not any(row.date == day for row in codec.read(path)):
        return False
    evidence = _evidence_path(path)
    covered = _coverage(path, evidence)
    if day in covered:
        covered.remove(day)
        _save_coverage(path, evidence, covered)
    return True


def publish_window(codec, path, period, updates, replace_days, *, evidence=None, verified=None):
    updates = list(updates)
    covered = _coverage(path, evidence) if evidence else set()
    before = index(codec.read(path), period)
    merged = {key: row for key, row in before.items() if key[0] not in replace_days}
    for rows in updates:
        for key, row in rows.items():
            merged.setdefault(key, row)
    labels = sorted(merged)
    if labels != list(before) or any(bytes(merged[key]) != bytes(before[key]) for key in labels):
        codec.publish(path, [merged[key] for key in labels], PERIODS[period][1])
    if evidence:
        verified = verified or {}
        touched = set(replace_days) | {key[0] for rows in updates for key in rows}
        # 非覆盖合并可能保留与来源不同的旧值或多余标签，或由工作区合成未向 QMT 核验，这些日期不能标为已核实。
        actual = defaultdict(dict)
        for key, row in merged.items():
            if key[0] in verified:
                actual[key[0]][key] = row
        covered.difference_update(touched | verified.keys())
        for day, (rows, _, complete) in verified.items():
            if (complete and actual[day].keys() == rows.keys()
                    and all(bytes(actual[day][k]) == bytes(v) for k, v in rows.items())):
                covered.add(day)
        _save_coverage(path, evidence, covered)


def publish_bars(codec, path, day, period, have, *, complete=True, evidence=None):
    publish_window(codec, path, period, [have], {day} if complete else set(),
                   evidence=_evidence_path(path) if evidence is None else evidence)


def split_result(result, period, days):
    """按自然日投影已返回的 K 线并验证 DSB 标签。"""
    if result is None:
        return {}

    grouped = defaultdict(list)
    for bar in result.bars:
        grouped[day_number(bar.time.date())].append(bar)
    values = {}
    for day in days:
        if day not in grouped:
            continue
        start = milliseconds(datetime.combine(from_day(day), time(), SHANGHAI))
        gap = any(left < start + 86400000 and right > start for left, right in result.gaps)
        complete = not gap and (result.complete or bool(result.gaps))
        rows = verified_bars(HistoryResult(tuple(grouped[day]), 'qmt', complete), period, day)
        if rows:
            values[day] = (rows, result.source_version, complete)
    return values


def history_query_busy(error):
    return (isinstance(error, grpc.RpcError) and getattr(error, 'code', lambda: None)() == grpc.StatusCode.RESOURCE_EXHAUSTED
            and getattr(error, 'details', lambda: '')() == HISTORY_BUSY)


def suspension_outcomes(source, code, days, cache, should_stop, cancelled):
    pending = [day for day in days if (code, day) not in cache]
    if pending and hasattr(type(source), 'query_daily_suspensions'):
        if should_stop and should_stop():
            for day in days:
                yield day, (WAITING_FOR_SUSPENSION if (code, day) not in cache
                            else SUSPENDED if cache[code, day] else NO_DATA)
            return
        try:
            observed = source.query_daily_suspensions(code, pending[0], pending[-1])
        except (OSError, ValueError, grpc.RpcError) as error:
            if history_query_busy(error):
                for day in days:
                    yield day, WAITING_FOR_SUSPENSION
                raise
            observed = {}
        for day in pending:
            cache[code, day] = observed.get(day)
    if not (cancelled and cancelled()):
        for day in days:
            yield day, SUSPENDED if cache.get((code, day)) is True else NO_DATA


def sync_batch(codec, source, published, symbols, period, days, *, overwrite, should_stop=None, cancelled=None,
               interrupt_on_rpc=False, suspension_cache=None, progress=None):
    """返回每项的补数结果，停牌与待补分别计入回执。"""
    if suspension_cache is None:
        suspension_cache = {}
    if not progress and overwrite:
        yield from _sync_missing(codec, source, published, symbols, period, days, overwrite,
                                 should_stop, cancelled, interrupt_on_rpc, suspension_cache)
        return
    progress = progress or {}
    covered = {}
    if not overwrite:
        for symbol in symbols:
            relative = bar_path(symbol, period)
            covered[symbol] = _coverage(published / relative, published / '.coverage' / relative.with_suffix('.json'))
    for symbol in symbols:
        empty_days = [day for day in days if progress.get((symbol, day)) == WAITING_FOR_SUSPENSION]
        if empty_days:
            code = f'{EXCHANGE[symbol[-2:]]}.{symbol[:6]}'
            for day, outcome in suspension_outcomes(source, code, empty_days, suspension_cache, should_stop, cancelled):
                yield symbol, day, outcome, None
        single_days = [day for day in days if progress.get((symbol, day)) == WAITING_FOR_SINGLE_QUERY]
        if single_days:
            yield from _sync_missing(codec, source, published, [symbol], period, single_days, overwrite,
                                     should_stop, cancelled, interrupt_on_rpc, suspension_cache, single=True)
    pending, window = [], []
    for day in days:
        missing = [s for s in symbols if (s, day) not in progress and day not in covered.get(s, ())]
        if pending and pending != missing:
            yield from _sync_missing(codec, source, published, pending, period, window, overwrite,
                                     should_stop, cancelled, interrupt_on_rpc, suspension_cache)
            window = []
        if should_stop and should_stop():
            return
        for symbol in symbols:
            if (symbol, day) not in progress and day in covered.get(symbol, ()):
                yield symbol, day, None, None
        pending = missing
        if missing:
            window.append(day)
    if pending:
        yield from _sync_missing(codec, source, published, pending, period, window, overwrite,
                                 should_stop, cancelled, interrupt_on_rpc, suspension_cache)


def _sync_missing(codec, source, published, symbols, period, days, overwrite, should_stop, cancelled,
                  interrupt_on_rpc, suspension_cache, *, single=False):
    start = datetime.combine(from_day(days[0]), time(), SHANGHAI)
    end = datetime.combine(from_day(days[-1]), time(), SHANGHAI) + timedelta(days=1)
    codes = {symbol: f'{EXCHANGE[symbol[-2:]]}.{symbol[:6]}' for symbol in symbols}
    batch = {}
    errors = (OSError, ValueError, grpc.RpcError)
    # 区间任务遇到瞬时断线需从已提交的检查点续跑。每日归档仍使用逐项失败回执。
    interruptions = (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED,
                     grpc.StatusCode.UNAUTHENTICATED, grpc.StatusCode.UNIMPLEMENTED)
    if should_stop and should_stop():
        return
    if not single and hasattr(type(source), 'query_batch'):
        # 【临时做法 / Temporary Workaround】
        # 国信 QMT 终端内 WT_QMT_PROXY（业务）与 WT_QMT_COLLECTION（采集）共用唯一的定时回调线程（agent_tick），
        # 当前 agent/market.py:bars() 在单次 agent_tick 内同步循环执行多标的 download_history_data，
        # 16 只 1m 连跑会阻塞 QMT 主线程 23~28s 并饿死业务查询。
        # 此处在调用侧临时拆小 RPC 子批（m1=3，其余=8）并在批间 sleep 让出回调窗口；
        # 后续应下沉至 QmtAdapters（agent/entry.py + agent/market.py）按单标的跨 agent_tick 分帧调度后移除此节流。
        code_list = list(codes.values())
        chunk_size = 3 if period == 'm1' else 8
        for offset in range(0, len(code_list), chunk_size):
            if (should_stop and should_stop()) or (cancelled and cancelled()):
                break
            sub_codes = code_list[offset:offset + chunk_size]
            try:
                part_batch = source.query_batch(sub_codes, period, start, end, as_of=end) or {}
                batch.update(part_batch)
            except errors as error:
                status = getattr(error, 'code', lambda: None)()
                if history_query_busy(error) or (interrupt_on_rpc and status in interruptions):
                    raise
                # 目录跨日变化时隔离已移出的证券，保留其余证券的归档机会。
                if status == grpc.StatusCode.PERMISSION_DENIED:
                    if len(symbols) > 1 and not (should_stop and should_stop()):
                        mid = len(symbols) // 2
                        for part in (symbols[:mid], symbols[mid:]):
                            yield from sync_batch(codec, source, published, part, period, days,
                                                  overwrite=overwrite, should_stop=should_stop, cancelled=cancelled,
                                                  interrupt_on_rpc=interrupt_on_rpc, suspension_cache=suspension_cache)
                        return
                    # 单查仍须由 Proxy 核验当前标的权限。
                else:
                    for symbol in symbols:
                        for day in days:
                            yield symbol, day, status.name if status else type(error).__name__, None
                    return
            # 主动让出 QMT 单线程终端回调窗口，确保业务 Proxy 账户/行情查询不被饿死。
            sleep(0.25)
    for symbol, code in codes.items():
        if cancelled and cancelled():
            return
        result = batch.get(code)
        reasons = {}
        if result is None:
            if should_stop and should_stop():
                for day in days:
                    yield symbol, day, WAITING_FOR_SINGLE_QUERY, None
                continue
            try:
                result = source.query(code, period, start, end, as_of=end, adjustment='none')
            except errors as error:
                status = getattr(error, 'code', lambda: None)()
                if history_query_busy(error) or (interrupt_on_rpc and status in interruptions):
                    raise
                reasons = dict.fromkeys(days, status.name if status else type(error).__name__)
            else:
                # 临时做法：同上，单只回退查询后让出 QMT 单线程回调窗口；下沉跨 tick 分帧后移除。
                sleep(0.1)
        values = split_result(result, period, days)
        observed = {day_number(bar.time.date()) for bar in result.bars} if result is not None else set()
        empty = [day for day in days if day not in observed] if result is not None and result.complete else []
        if cancelled and cancelled():
            return
        if values:
            replace = {d for d, (_, _, ok) in values.items() if ok and overwrite}
            try:
                publish_window(codec, published / bar_path(symbol, period), period,
                               (v[0] for v in values.values()), replace,
                               evidence=published / '.coverage' / bar_path(symbol, period).with_suffix('.json'),
                               verified=values)
            except errors as error:
                reasons.update(dict.fromkeys(values, type(error).__name__))
                values.clear()
        for day in days:
            if day in empty:
                continue
            _, version, complete = values.get(day, (None, None, False))
            outcome = None if complete else reasons.get(day, 'source_incomplete')
            yield symbol, day, outcome, version
        for day, outcome in suspension_outcomes(source, code, empty, suspension_cache, should_stop, cancelled):
            yield symbol, day, outcome, None


def take_day(codec, source, staging, published, day, symbol, period, *, reconcile=False):
    relative = bar_path(symbol, period)
    _, _, expected = day_window(day, period)
    have = {} if reconcile else staged_day(codec, staging / relative, day, period, expected)
    version, complete = None, True
    if len(have) != len(expected):
        _, _, error, version = next(sync_batch(codec, source, published, [symbol], period, [day], overwrite=True))
        return not error, version
    publish_bars(codec, published / relative, day, period, have, complete=complete)
    return complete, version


def publish_period(codec, source, staging, published, day, symbols, period, *, reconcile, state, should_stop,
                   suspension_cache, retained_on_empty, interrupt_on_rpc=False, deferred=None):
    failures, finished, versions, suspended, no_data = state
    if deferred is None:
        deferred = {}
    _, _, expected = day_window(day, period)
    pending = []
    for symbol in symbols:
        key = f'{symbol}/{period}'
        relative = bar_path(symbol, period)
        path = published / relative
        if key in failures or key in suspended or key in no_data or (key in finished and path.is_file()):
            continue
        if should_stop and should_stop():
            return False
        finished.discard(key)
        versions.pop(key, None)
        have = {} if reconcile else staged_day(codec, staging / relative, day, period, expected)
        if len(have) != len(expected):
            pending.append(symbol)
            continue
        try:
            publish_bars(codec, path, day, period, have)
        except (OSError, ValueError) as error:
            failures[key] = type(error).__name__
        else:
            finished.add(key)

    processed = 0
    for _, days, group in archive_batches(pending, [day], [period]):
        if should_stop and should_stop():
            return False
        progress = {(symbol, day): deferred[key] for symbol in group if (key := f'{symbol}/{period}') in deferred}
        for symbol, _, error, version in sync_batch(codec, source, published, group, period, days,
                                                     overwrite=True, should_stop=should_stop, interrupt_on_rpc=interrupt_on_rpc,
                                                     suspension_cache=suspension_cache, progress=progress):
            key = f'{symbol}/{period}'
            if error in WAITING:
                deferred[key] = error
                continue
            deferred.pop(key, None)
            processed += 1
            if error in (SUSPENDED, NO_DATA):
                try:
                    if check_retained_bars_on_empty(codec, published, symbol, period, day):
                        retained_on_empty.add(key)
                except (OSError, ValueError) as exc:
                    failures[key] = type(exc).__name__
                    continue
            if error == SUSPENDED:
                suspended.add(key)
            elif error == NO_DATA:
                no_data.add(key)
            elif error:
                failures[key] = error
            else:
                finished.add(key)
                if version is not None:
                    versions[key] = version
    return processed == len(pending)


class ArchiveLockBusy(RuntimeError):
    """正式历史目录或其归档运行进度锁正被另一任务短暂占用。"""


@contextmanager
def publication_lease(root):
    with _lease(root / 'qmt-archive.lock') as acquired:
        if not acquired:
            raise ArchiveLockBusy('已经有一个收盘任务在写入正式历史目录')
        run = uuid4().hex
        with _lease(root / 'qmt-archive-progress.lock', token=run) as active:
            if not active:
                raise ArchiveLockBusy('行情归档运行状态正在核对')
            yield run


def publish_day(codec, source, staging, published, day, symbols, *,
                reconcile=False, refresh=False, should_stop=None, manifest_version=None, archive_tick=False,
                history_only=False, retry_plan=None, clock_ms=None, request_id=None):
    """只在收盘标记之后使用工作区。无 Writer 补数须按固化清单全量核验 QMT。"""
    if (staging == published or staging.is_relative_to(published) or published.is_relative_to(staging)
            or (staging.exists() and published.exists() and os.path.samefile(staging, published))):
        raise ValueError('采集工作区与正式历史目录必须分开')
    if history_only:
        if not reconcile or not manifest_version:
            raise ValueError('无原生归档标记时须按日清单核验完整历史')
    elif not archive_ready(staging, day):
        raise ValueError('尚未读到 WT 的当日归档完成标记')
    if not symbols or any(not STOCK_OR_ETF.fullmatch(code) for code in symbols):
        raise ValueError('采集证券清单无效')
    published.mkdir(parents=True, exist_ok=True)
    versions = {}
    finished = set()
    suspended, no_data = set(), set()
    retained_on_empty = set()
    ordered = sorted(set(symbols))
    receipt_file = published / f'qmt-archive-{day}.json'
    retry_file = published / f'qmt-retry-{day}.json'
    with publication_lease(published) as run:
        old = _load(receipt_file)
        # 已发布的回执在复核全部通过前保留。中断后只能接续本轮复核的进度。
        progress_file = retry_file if old.get('state') == 'published' else receipt_file
        if progress_file == retry_file and (refresh or retry_file.exists()):
            old = _load(progress_file)
        same_scope = (old.get('symbols') == ordered and old.get('staging') == str(staging)
                      and old.get('manifest_version') == manifest_version and old.get('archive_tick', False) == archive_tick)
        same_source = same_scope and old.get('reconcile') == reconcile
        if same_source and 'retained_on_empty' in old:
            allowed = {'%s/%s' % (symbol, period) for symbol in ordered
                       for period in (*PERIODS, 'tick') if archive_tick or period != 'tick'}
            if not has_legacy_suspensions(old):
                suspended.update(key for key in old.get('suspended', ()) if key in allowed)
            if not refresh or (request_id is not None and old.get('request_id') == request_id):
                no_data.update(key for key in old.get('no_data', ()) if key in allowed)
            retained_on_empty.update(set(old['retained_on_empty']) & (suspended | no_data))
        if same_source and (not history_only or old.get('history_only')):
            finished.update(old.get('finished', ()))
            versions.update(old.get('source_versions', {}))
        suspension_cache = {(f'{EXCHANGE[symbol[-2:]]}.{symbol[:6]}', day): True
                            for symbol in {key.split('/')[0] for key in suspended}}
        previous_attempt = old.get('pending_attempt', {})
        resume_attempt = (same_source and not has_legacy_suspensions(old)
                          and old.get('history_only') is history_only and old.get('request_id') == request_id
                          and previous_attempt.get('refresh') is refresh)
        failures = dict(old.get('failures', {})) if resume_attempt else {}
        deferred = dict(previous_attempt.get('awaiting_queries', {})) if resume_attempt else {}
        receipt = dict(schema='qmt.collection-publication.v1', day=day, symbols=ordered,
                       staging=str(staging), reconcile=reconcile, state='pending', failures=failures,
                       source_versions=versions, in_progress=True, history_only=history_only, archive_run=run,
                       suspension_evidence_version=SUSPENSION_EVIDENCE_VERSION,
                       pending_attempt={'refresh': refresh, 'awaiting_queries': deferred})
        if retry_plan is not None:
            receipt.update(retry_plan)
        if archive_tick:
            receipt['archive_tick'] = True
        if manifest_version is not None:
            receipt['manifest_version'] = manifest_version
        if request_id is not None:
            receipt['request_id'] = request_id
        def save_progress():
            receipt.update(finished=sorted(finished), suspended=sorted(suspended), no_data=sorted(no_data),
                           retained_on_empty=sorted(retained_on_empty))
            _save(progress_file, receipt)

        save_progress()
        final_recovery = not refresh and retry_plan is not None and retry_plan['auto_retry_count'] == AUTO_RETRY_LIMIT
        for offset in range(0, len(ordered), MAX_CLOSED_BATCH):
            group = ordered[offset:offset + MAX_CLOSED_BATCH]
            for period in PERIODS:
                try:
                    complete = publish_period(codec, source, staging, published, day, group, period,
                                              reconcile=reconcile, state=(failures, finished, versions, suspended, no_data),
                                              should_stop=should_stop, suspension_cache=suspension_cache,
                                              retained_on_empty=retained_on_empty, interrupt_on_rpc=final_recovery,
                                              deferred=deferred)
                except grpc.RpcError:
                    receipt['in_progress'] = False
                    save_progress()
                    raise
                if not complete:
                    receipt['in_progress'] = False
                    save_progress()
                    return receipt
            if archive_tick:
                for symbol in group:
                    if should_stop and should_stop():
                        receipt['in_progress'] = False
                        save_progress()
                        return receipt
                    tick_key = f'{symbol}/tick'
                    if tick_key in failures:
                        continue
                    tick_path = Path('his/ticks') / EXCHANGE[symbol[-2:]] / str(day) / (symbol[:6] + '.dsb')
                    if all(f'{symbol}/{period}' in suspended for period in PERIODS):
                        finished.discard(tick_key)
                        suspended.add(tick_key)
                    elif history_only:
                        finished.discard(tick_key)
                        failures[tick_key] = 'missing_writer_archive'
                    elif tick_key not in finished or not (published/tick_path).is_file():
                        finished.discard(tick_key)
                        try:
                            codec.publish_ticks(staging/tick_path, published/tick_path)
                            finished.add(tick_key)
                        except (OSError, ValueError, AttributeError) as error:
                            failures[tick_key] = type(error).__name__
            if offset + len(group) < len(ordered):
                save_progress()
        receipt.update(state='pending' if failures else 'published', in_progress=False,
                       finished=sorted(finished), suspended=sorted(suspended), no_data=sorted(no_data),
                       retained_on_empty=sorted(retained_on_empty))
        receipt.pop('pending_attempt')
        if retry_plan is not None:
            count = retry_plan['auto_retry_count']
            if final_recovery:
                # 上个交易日多一次恢复机会，完整跑完才消耗，分批中断仍可续跑。
                receipt['final_recovery_done'] = True
            elif not refresh and retry_plan['last_attempt_at_ms'] is not None:
                count += 1
            last = clock_ms() if clock_ms is not None else time_ns() // 1_000_000
            receipt.update(auto_retry_count=count, last_attempt_at_ms=last,
                           next_auto_retry_at_ms=(last + AUTO_RETRY_DELAY_MS
                                                  if failures and count < AUTO_RETRY_LIMIT else None))
        if failures:
            _save(progress_file, receipt)
        else:
            _save(receipt_file, receipt)
            retry_file.unlink(missing_ok=True)
    return receipt
