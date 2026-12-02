"""运行边界的最小失败诊断；不复制异常正文、路径、参数或金融状态。"""
from __future__ import annotations

from datetime import datetime, timezone
import atexit
from collections import deque
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import stat
import threading
import time


_PHASES = frozenset((
    'runtime_construct', 'signal_register', 'runtime_start',
    'initial_status_snapshot', 'initial_status_publish', 'ready_publish',
    'stop_poll', 'loop_status_snapshot', 'loop_status_publish',
    'stop_read', 'stop_validate', 'component_check', 'close_request', 'cycle_wait',
    'runtime_close', 'final_status_snapshot', 'final_status_publish',
    'signal_restore', 'receipt_publish',
    'python_binding', 'execution_configuration', 'execution_transition',
))
_TYPES = (FileNotFoundError, PermissionError, FileExistsError, TimeoutError,
          BrokenPipeError, ConnectionError, OSError, ValueError, TypeError,
          KeyError, RuntimeError, AssertionError, OverflowError, MemoryError, Exception)
_RUNTIME_PACKAGE = Path(__file__).resolve().parent
_MINUTE_TIMING_PREFIX = b'GH_MINUTE_TIMING '
_MINUTE_TIMING_BYTES = 1024
_STRUCTURED_PREFIX_LOOKAHEAD = 41  # 最多 40 字节的协议名，另留 1 字节确认分隔符。
_MINUTE_PHASES = frozenset(('reference', 'scan_archive', 'schedule', 'resume_requests',
    'expected_minutes', 'local_cache', 'source_history', 'publish_status',
    'read_qmt_pages', 'read_local_dat', 'archive_import', 'archive_verify'))
_MINUTE_OUTCOMES = frozenset(('idle', 'failed', 'complete', 'pending', 'reference_unavailable',
    'source_unready', 'retry_wait', 'no_session', 'session_unavailable', 'native_already_complete',
    'retained_consumed', 'retained_pending',
    'retained_ticket_ended', 'retained_unavailable', 'retained_scanning',
    'source_local_pending', 'source_local_complete', 'source_local_incomplete',
    'source_query_pending', 'source_window_complete', 'source_window_incomplete', 'Backpressure', 'Unavailable'))


def _minute_recovery_timing(wire):
    match = re.fullmatch(r'GH_MINUTE_TIMING ([0-9]{1,16}) ([0-9]{1,12}) '
        r'((?:SSE|SZSE|BSE)\.[0-9]{6}|-) ([0-9]{4}-[0-9]{2}-[0-9]{2}|-) '
        r'([A-Za-z_]{1,32}) (-|deadline|reply_pending|source_pending|source_budget|operation_failed) '
        r'([0-9]{1,9}) ([0-9]{1,9}) ([0-9]{1,12}) ([0-9]{1,12}) '
        r'(-|[a-z0-9_:,]{1,900})', wire)
    if not match or match[5] not in _MINUTE_OUTCOMES:
        return None
    stages = []
    if match[11] != '-':
        items = match[11].split(',')
        if len(items) > 16:  # 单轮固定阶段与有限子阶段，事件仍须在既有日志行预算内。
            return None
        for item in items:
            stage = re.fullmatch(r'([a-z_]+):([0-9]{1,12}):([0-9]{1,12})', item)
            if not stage or stage[1] not in _MINUTE_PHASES:
                return None
            stages.append(dict(phase=stage[1],  # 本轮实际运行的步骤。
                               offset_ms=int(stage[2]),  # 相对本轮单调时钟起点的毫秒。
                               elapsed_ms=int(stage[3])))  # 此步骤单调耗时，毫秒。
    return dict(started_utc_ms=int(match[1]),  # 子进程事件起点，UTC epoch 毫秒，用于对时。
                elapsed_ms=int(match[2]),  # 整轮单调耗时，毫秒。
                symbol=None if match[3] == '-' else match[3],  # 本轮派发的证券。
                trading_day=None if match[4] == '-' else match[4],  # 北京时间交易日。
                outcome=match[5],  # 完成、未完、等待或失败的固定类别。
                reason=None if match[6] == '-' else match[6],  # 来源等待、预算或操作故障的诊断类别。
                queued=int(match[7]),  # 轮末未派发的已知窗口数。
                retries=int(match[8]),  # 轮末已登记续查的窗口数。
                retry_ms=int(match[9]),  # 已安排的重试等待或离最近到期的时间，毫秒。
                ready_delay_ms=int(match[10]),  # 所选重试到期至实际派发的耗时，毫秒。
                stages=stages)  # 实际执行顺序，独立子阶段不可叠加到父阶段。


def _integer(value):
    return value if type(value) is int and -(2**31) <= value < 2**31 else None


def _process_number(value):
    # Windows进程退出码也可为无符号DWORD，例如0xC0000005。
    return value if type(value) is int and -(2**31) <= value < 2**32 else None


def _event(phase, error):
    # 类型只取有限内置类别；自定义类名、args/filename/cause/traceback均可能携带秘密。
    return dict(phase=phase if phase in _PHASES else 'unknown',
        exception_type=next((kind.__name__ for kind in _TYPES if isinstance(error, kind)), 'Exception'),
        errno=_integer(getattr(error, 'errno', None)) if isinstance(error, OSError) else None,
        winerror=_integer(getattr(error, 'winerror', None)) if isinstance(error, OSError) else None)


def _runtime_exception(details, error):
    frames = deque(maxlen=8)
    cursor = error.__traceback__
    while cursor is not None:
        source = Path(cursor.tb_frame.f_code.co_filename)
        if source.parent == _RUNTIME_PACKAGE and re.fullmatch(r'[a-zA-Z0-9_]+\.py', source.name):
            frames.append(dict(file=source.name, line=cursor.tb_lineno))
        cursor = cursor.tb_next
    return dict(
        details,
        captured_at=datetime.now(timezone.utc).isoformat(),  # 捕获异常的UTC时刻。
        frames=list(frames),  # 最近八处运行包代码位置，仅文件名和行号。
    )


class FailureDiagnostic:
    """首错先提交进程日志，收口后发布原旁证；诊断故障不替换业务异常。"""
    def __init__(self, directory, identity, publish):
        self.directory = directory  # 本代原控制目录；只发布固定diagnostic.json，不采集或输出目录正文。
        self.identity = identity  # 原control/instance/PID/config摘要；不含凭证、账户或业务结果。
        self.publish = publish  # 原严格发布接缝；旁证写入失败不改变原异常、清理及退出结果。
        self.process_log = ProcessEventLog(directory.parent, identity['control_id'], 'wt-runtime')
        self.phase = 'runtime_construct'  # 当前边界固定阶段，捕获时只认_PHASES白名单。
        self.failure = None  # 首次异常的纯值分类；None表示未观察异常，后续清理错误独立保存。
        self.cleanup_failure = None  # 首个清理异常的纯值分类；已捕获与继续抛出的清理错误共用同一槽。
        self._first_error = None  # 仅在本次退出期间比较异常对象身份；收口释放，避免把同一异常重抛计成新错。
        self._status_failure = None  # 状态投影的一次连续发布故障；只保存脱敏纯值，随成功恢复清空。

    def __enter__(self):
        return self

    def capture(self, error, *, cleanup=False):
        """首错优先保留；关闭阶段另记首个错误，次数与历史长度无关。"""
        if error is self._first_error or (self.failure is not None and (not cleanup or self.cleanup_failure is not None)):
            return
        try:
            event = _event(self.phase, error)
            if self.failure is None:
                self.failure = event
                self._first_error = error
            else:
                self.cleanup_failure = event
            details = _runtime_exception(event, error)
            self.process_log.runtime_exception(details, pid=self.identity['pid'])
        except Exception:
            pass

    def publish_live_status(self, publish, value):
        """运行中的展示写盘失败保留上次快照，下一周期照常发布。"""
        try:
            published = publish(value)
        except OSError as error:
            if self._status_failure is None:
                self._status_failure = _runtime_exception(_event('loop_status_publish', error), error)
                self.process_log.runtime_status_publication(self._status_failure, pid=self.identity['pid'], recovered=False)
            return False
        if published and self._status_failure is not None:
            self.process_log.runtime_status_publication(self._status_failure, pid=self.identity['pid'], recovered=True)
            self._status_failure = None
        return published

    def __exit__(self, kind, error, traceback):
        if isinstance(error, Exception):
            self.capture(error, cleanup=True)
        if self.failure is not None:
            try:
                self.publish(self.directory, 'diagnostic.json', dict(
                    schema='guanheng.wt-runtime-diagnostic.v1', **self.identity,
                    failure=self.failure, cleanup_failure=self.cleanup_failure))
            except Exception:
                pass
        self._first_error = None
        return False


_LOG_QUEUE = queue.Queue(maxsize=256)  # 整个宿主共用，最多256条、每条4096字节；原管道不等待磁盘。
_LOG_START = threading.Lock()  # 只保护本进程唯一写线程的创建，不与日志文件锁混用。
_LOG_THREAD = None  # daemon写线程仅一个；磁盘阻塞时不按运行代不断新增线程。


def _write_process_events():
    next_record = None
    while True:
        owner, body, critical = next_record if next_record is not None else _LOG_QUEUE.get()
        next_record = None
        batch = [body]
        size = len(body)
        if not critical:
            # 只合并队中连续的同一普通系列。首错与退出保持单独同步，原事件顺序不变。
            while len(batch) < 32:
                try:
                    item = _LOG_QUEUE.get_nowait()
                except queue.Empty:
                    break
                if item[0] is not owner or item[2] or size + len(item[1]) > owner.max_bytes:
                    next_record = item
                    break
                batch.append(item[1])
                size += len(item[1])
        try:
            owner._write(b''.join(batch), count=len(batch))
        finally:
            with owner._lock:
                owner._queued -= len(batch)
                if owner._queued == 0:
                    owner._drained.set()
            for _ in batch:
                _LOG_QUEUE.task_done()


def _start_process_log_writer():
    global _LOG_THREAD
    with _LOG_START:
        if _LOG_THREAD is None:
            worker = threading.Thread(target=_write_process_events, name='process-event-log', daemon=True)
            worker.start()
            _LOG_THREAD = worker


def flush_process_logs(timeout=.5):
    """业务收口完成后有限等候日志；未落盘仍为pending，不改变原关闭结果。"""
    end = time.monotonic() + timeout
    while _LOG_QUEUE.unfinished_tasks and time.monotonic() < end:
        time.sleep(min(.01, max(0., end-time.monotonic())))
    return _LOG_QUEUE.unfinished_tasks == 0


atexit.register(flush_process_logs)


class ProcessEventLog:
    """受管进程的有界事件留存；只接受固定类别和结构，不写入原始输出。

    管道/监督者只解析并投入全进程有界队列，磁盘由唯一写线程处理。
    同系列的跨进程写入通过非阻塞文件锁协调，容量判断、轮转和追加同锁。
    三份轮转加当前文件，默认总预算4MiB；另有固定1字节锁文件。
    """
    _exceptions = frozenset(kind.__name__ for kind in _TYPES) | {
        'ModuleNotFoundError', 'ImportError', 'SyntaxError', 'NameError', 'AttributeError',
        'UnicodeDecodeError', 'JSONDecodeError', 'KeyboardInterrupt', 'SystemExit',
        'RetainedValidationError', 'CtaBridgeError', 'SessionError', 'SourceUnavailable', 'SourcePending'}
    _files = frozenset(('host.py', '__main__.py', 'managed_local_process.py', 'qmt_host_process.py',
        'source_market_process.py', 'history_preparation_process.py', 'execution_process.py',
        'execution_configured.py', 'strategy_job.py', 'runtime.py', 'source.py', 'protocol.py',
        'source_runtime.py', 'threading.py', 'runpy.py'))
    _codes = frozenset(('configuration', 'process_start', 'pipe_start', 'control_receipt',
        'startup_timeout', 'unexpected_exit', 'stop_timeout', 'host_exit', 'job_stop',
        'cleanup_unconfirmed', 'output_limit', 'pipe_read', 'monitor_start'))
    _events = frozenset(('process_started', 'process_ready', 'process_failure',
        'process_closed', 'stream_exception', 'stream_summary', 'output_truncated',
        'pipe_read_degraded', 'unrecognized_structured_line'))
    _critical_events = frozenset(('process_started', 'process_failure', 'process_closed', 'stream_exception'))
    DEFAULT_MAX_BYTES = 1024 * 1024
    DEFAULT_BACKUPS = 3
    _structured_stderr = {
        'trade-host-process': (b'GH_TRADE_REPLY_INTERRUPTED ', b'GH_ACCOUNT_READ_FINISH ', b'GH_ACCOUNT_READ_IO '),
        'qmt-quote-collector-process': (b'GH_COLLECTION_PROJECTION ', b'GH_MINUTE_MAINTENANCE ', _MINUTE_TIMING_PREFIX),
    }
    _structured_names = frozenset(prefix.rstrip() for prefixes in _structured_stderr.values() for prefix in prefixes)

    def __init__(self, root, control_id, component, *, max_bytes=DEFAULT_MAX_BYTES, backups=DEFAULT_BACKUPS):
        if not 4096 <= max_bytes <= 16*1024*1024 or type(backups) is not int or not 1 <= backups <= 8:
            raise ValueError('process_log_budget')
        self.root = Path(root)  # 部署的稳定控制根；跨运行代复用，日志不放入金融状态目录。
        self.control_id = control_id  # 当前运行代UUID，仅用于关联原状态及进程。
        self.component = component  # 固定宿主组件名，不接受配置正文或账户标识。
        self.max_bytes, self.backups = max_bytes, backups  # 每文件字节上限和轮转份数，总占用有界。
        self._lock = threading.Lock()  # 只保护内存解析/计数；磁盘IO始终在锁外。
        self._pending = [bytearray(), bytearray()]  # 每流最多8192字节未换行片段，归本对象。
        self._oversize = [0, 0]  # 超长行累计字节，缓冲区仅留用于识别协议前缀的开头。
        self._hashes = [hashlib.sha256(), hashlib.sha256()]  # 整条流摘要，不保留原文。
        self._sizes = [0, 0]  # 实际消费字节数，区别于受限内存前缀长度。
        self._structured_bytes = 0  # 本代严格准入的stderr诊断字节，独立走有界日志队列。
        self._truncated_streams = set()  # 本代已报告普通输出截断的管道，每流最多一次。
        self._pipe_read_degraded_count = 0  # 本代接收的管道读取降级次数。
        self._unrecognized_structured_count = 0  # 本代收到的未准入结构化行，包括限流丢弃的告警。
        self._frames = [[], []]  # 每条流最多八个已知模块的行位置，不保存路径、源码或局部变量。
        self._errors = 0  # 日志写入失败次数；不覆盖原业务失败或改变交易语义。
        self._written = 0  # 本代成功落盘事件数，供验真核查日志是否实际工作。
        self._queued = 0  # 本代尚未完成的日志数，包含正在磁盘写入的一条。
        self._dropped = 0  # 全进程队列已满/写线程启动失败导致的未受理数，不授落盘资格。
        self._drained = threading.Event()  # 只供独立诊断验真有限等待，监督关闭不等待此事件。
        self._drained.set()

    @staticmethod
    def _regular(path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise OSError('process_log_path')

    @contextmanager
    def _series_lock(self):
        """固定锁文件留存以保持锁身份；竞争时即时报错，不阻塞监督或无限等待。"""
        path = self.root/'process-events.lock'
        self._regular(path)
        with path.open('a+b') as stream:
            stream.seek(0)
            def initialize():
                # 锁可覆盖EOF之外的字节；先取得锁再初始化，避免两个初代各追加一字节。
                if stream.seek(0, os.SEEK_END) == 0:
                    stream.write(b'\0')
                    stream.flush()
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                try:
                    initialize()
                    yield
                finally:
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                try:
                    initialize()
                    yield
                finally:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def _write(self, body, *, count):
        """写入并同步一组完整的脱敏记录，结果按原记录数计数。"""
        try:
            info = self.root.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise OSError('process_log_root')
            with self._series_lock():
                path = self.root/'process-events.jsonl'
                self._regular(path)
                if path.exists() and path.stat().st_size+len(body) > self.max_bytes:
                    oldest = self.root/('process-events.jsonl.'+str(self.backups))
                    self._regular(oldest)
                    oldest.unlink(missing_ok=True)
                    for index in range(self.backups-1, 0, -1):
                        source = self.root/('process-events.jsonl.'+str(index))
                        self._regular(source)
                        if source.exists():
                            os.replace(source, self.root/('process-events.jsonl.'+str(index+1)))
                    os.replace(path, self.root/'process-events.jsonl.1')
                with path.open('ab') as stream:
                    if stream.write(body) != len(body):
                        raise OSError('process_log_short_write')
                    stream.flush()
                    os.fsync(stream.fileno())
            with self._lock:
                self._written += count
        except Exception:
            with self._lock:
                self._errors += count

    def _append(self, event, data):
        # 调用方持有内存锁：先登记pending，再允许写线程消费；队满立即退回。
        try:
            row = dict(schema='guanheng.process-event.v1', occurred_at=datetime.now(timezone.utc).isoformat(),
                       component=self.component, control_id=self.control_id, event=event, **data)
            body = (json.dumps(row, sort_keys=True, separators=(',', ':'), allow_nan=False)+'\n').encode('utf8')
            if len(body) > 4096:
                raise ValueError('process_log_record_capacity')
            _start_process_log_writer()
            self._queued += 1
            self._drained.clear()
            try:
                _LOG_QUEUE.put_nowait((self, body, event in self._critical_events))
            except queue.Full:
                self._queued -= 1
                if self._queued == 0:
                    self._drained.set()
                raise
        except Exception:
            self._dropped += 1

    def event(self, event, *, code=None, error=None, exit_code=None, host_pid=None, host_exit_code=None):
        """固定生命周期事件；异常正文、参数、路径及自定义类型名不进入记录。"""
        if event not in self._events:
            raise ValueError('process_log_event')
        value = dict(code=code if code in self._codes else None, exit_code=_process_number(exit_code))
        if event == 'process_closed' or host_pid is not None or host_exit_code is not None:
            value.update(host_pid=_process_number(host_pid), host_exit_code=_process_number(host_exit_code))
        if error is not None:
            try:
                value['exception'] = _event('unknown', error)
            except Exception:
                value['exception'] = dict(phase='unknown', exception_type='Exception', errno=None, winerror=None)
        with self._lock:
            self._append(event, value)

    def output_truncated(self, *, stream, ordinary_bytes, max_output_bytes):
        """记录每流首次超出普通输出预算的字节数；管道线程仅提交到有界日志队列。"""
        if type(stream) is not str or stream not in ('stdout', 'stderr'):
            return
        ordinary = _process_number(ordinary_bytes)
        maximum = _integer(max_output_bytes)
        with self._lock:
            if stream in self._truncated_streams:
                return
            self._truncated_streams.add(stream)
            self._append('output_truncated', dict(
                level='WARNING',  # 进程继续运行时的降级级别。
                stream=stream,  # 达到普通输出限额的标准管道。
                ordinary_bytes=ordinary if ordinary is not None and ordinary >= 0 else None,  # 首次超限时累计字节。
                max_output_bytes=maximum if maximum is not None and maximum >= 0 else None,  # 配置字节上限。
                action='truncate_and_drain'))  # 宿主停止保留正文并继续排空管道。

    def pipe_read_degraded(self, *, stream, error):
        """记录单条标准管道的读故障，异常证据仅包含固定类别与安全错误号。"""
        if type(stream) is not str or stream not in ('stdout', 'stderr'):
            return
        try:
            details = _event('unknown', error)
        except Exception:
            details = _event('unknown', None)
        with self._lock:
            self._pipe_read_degraded_count += 1
            self._append('pipe_read_degraded', dict(
                level='WARNING',  # 单管道失效时的降级级别。
                stream=stream,  # 发生读取故障的标准管道。
                exception=details,  # 异常的有限类别与数值代码。
                action='continue_process'))  # 进程继续受原监督逻辑管理。

    def runtime_exception(self, details, *, pid):
        """提交运行包提取的脱敏异常证据；沿用进程日志队列及落盘预算。"""
        with self._lock:
            self._append('runtime_exception', dict(details, pid=_process_number(pid)))

    def runtime_status_publication(self, details, *, pid, recovered):
        """恢复事件携带原首错，初次日志也受磁盘故障影响时仍可定位。"""
        event = 'runtime_status_publish_recovered' if recovered else 'runtime_status_publish_failed'
        with self._lock:
            self._append(event, dict(details, pid=_process_number(pid), level='INFO' if recovered else 'ERROR'))

    def broker_query(self, *, kind, rows, previously_applied, unbound, new_fills,
                     duplicate_fills, applied_orders, pending, receive_ms, projection_ms, deferred):
        """记录一次原生查询回报批次的分账计数与本地阶段耗时，复用后台发布。"""
        with self._lock:
            self._append('broker_query_batch', dict(
                kind=kind,  # 8 表示成交，9 表示委托。
                rows=rows,  # 原批次传入的行数，可含重复行。
                previously_applied=previously_applied,  # 收件时已有完成投影的行数。
                unbound=unbound,  # 收件时未查到原委托归属的行数。
                new_fills=new_fills,  # 此批次投影新增成交数。
                duplicate_fills=duplicate_fills,  # 投影时再次识别的重复成交数。
                applied_orders=applied_orders,  # 此批次完成的委托投影数。
                pending=pending,  # 投影后保留待核查的事实数。
                receive_ms=receive_ms,  # 收件键、去重及收件提交耗时，毫秒。
                projection_ms=projection_ms,  # 后续分账投影阶段耗时，毫秒。
                deferred=deferred))  # 投影截止后留原身份续查，阶段计数记录已观察结果。

    def market_input_timeout(self, strategy_id, epoch, sequence, seconds):
        """记录本轮读超时及重试动作；只使用已准入策略和原CTA调度身份。"""
        with self._lock:
            self._append('strategy_market_input_timeout', dict(strategy_id=strategy_id, epoch=epoch,
                sequence=sequence, budget_seconds=seconds, action='retry_next_schedule'))

    def strategy_round(self, strategy_id, epoch, sequence, seconds, *, phase, elapsed_ms,
                       total_ms, reason, commit_started):
        """慢轮次复用后台日志；阶段字段只记录耗时和提交边界。"""
        with self._lock:
            self._append('strategy_round_timing', dict(strategy_id=strategy_id, epoch=epoch,
                sequence=sequence, budget_seconds=seconds, phase=phase, elapsed_ms=elapsed_ms,
                total_ms=total_ms, reason=reason, commit_started=commit_started,
                action='retry_next_schedule' if reason is not None else None))

    def _line(self, index, raw):
        # 只解析标准异常类别和Windows错误码；秘密出现在正文、普通输出或自定义
        # 异常类名时均丢弃。完整输出仅形成摘要，不写入日志或公开状态。
        if (index == 1 and self.component == 'qmt-quote-collector-process'
                and raw.startswith(_MINUTE_TIMING_PREFIX) and len(raw) <= _MINUTE_TIMING_BYTES
                and raw.endswith(b'\n')):
            timing = _minute_recovery_timing(raw.removesuffix(b'\n').removesuffix(b'\r').decode('utf8', errors='replace'))
            if timing is not None:
                self._append('minute_recovery_timing', timing)
                self._structured_bytes += len(raw)
                return
        if index == 1 and self.component == 'qmt-quote-collector-process' and len(raw) <= 160 and raw.endswith(b'\n'):
            wire = raw.removesuffix(b'\n').removesuffix(b'\r').decode('utf8', errors='replace')
            projection = re.fullmatch(r'GH_COLLECTION_PROJECTION (status|coverage|minute-maintenance)\.json '
                r'(recovered|failed ([a-zA-Z]{1,32}) (-|[0-9]{1,5}) (-|[0-9]{1,5}))', wire)
            if projection and (projection[3] is None or projection[3] in self._exceptions):
                recovered = projection[3] is None
                self._append('collection_projection_recovered' if recovered else 'collection_projection_failed', dict(
                    level='INFO' if recovered else 'ERROR', file=projection[1]+'.json',
                    exception_type=projection[3], winerror=int(projection[4]) if projection[4] not in (None, '-') else None,
                    errno=int(projection[5]) if projection[5] not in (None, '-') else None))
                self._structured_bytes += len(raw)
                return
            maintenance = re.fullmatch(r'GH_MINUTE_MAINTENANCE (start|scan|step)_'
                r'(recovered|failed ([a-zA-Z]{1,32}) (-|[0-9]{1,5}) (-|[0-9]{1,5}))', wire)
            if maintenance and (maintenance[3] is None or maintenance[3] in self._exceptions):
                recovered = maintenance[3] is None
                self._append('minute_maintenance_recovered' if recovered else 'minute_maintenance_failed', dict(
                    level='INFO' if recovered else 'ERROR', phase=maintenance[1],
                    exception_type=maintenance[3], errno=int(maintenance[4]) if maintenance[4] not in (None, '-') else None,
                    winerror=int(maintenance[5]) if maintenance[5] not in (None, '-') else None))
                self._structured_bytes += len(raw)
                return
        if index == 1 and self.component == 'trade-host-process' and len(raw) <= 160 and raw.endswith(b'\n'):
            wire = raw.removesuffix(b'\n').removesuffix(b'\r').decode('utf8', errors='replace')
            reply = re.fullmatch(r'GH_TRADE_REPLY_INTERRUPTED '
                r'(invalid_arguments|queue_full|capability_unavailable|call_expired|reply_too_large|binding_closed|unknown) '
                r'(replied|not_sent|unknown) ([a-f0-9]{64})', wire)
            if reply:
                self._append('trade_reply_interrupted', dict(level='ERROR', phase='collect_trade_reply',
                    rpc_error=reply[1], delivery=reply[2], command_sha256=reply[3], action='reconcile_original'))
                self._structured_bytes += len(raw)
                return
            timing = re.fullmatch(r'GH_ACCOUNT_READ_IO (finish|reconcile) ([a-f0-9]{64}) '
                r'(timeout|sqlite|failed) (decode|validate|lock|begin|transaction|commit|after_commit)'
                + r' ([0-9]{1,8})' * 9, wire)
            if timing:
                fields = ('budget_ms', 'queue_ms', 'decode_ms', 'validate_ms', 'lock_ms',
                          'begin_ms', 'transaction_ms', 'commit_ms', 'after_commit_ms')
                self._append('account_read_io_failure', dict(level='ERROR', operation=timing[1],
                    request_sha256=timing[2], error_kind=timing[3], phase=timing[4],
                    **dict(zip(fields, map(int, timing.groups()[4:])))))
                self._structured_bytes += len(raw)
                return
            finish = re.fullmatch(r'GH_ACCOUNT_READ_FINISH '
                r'(commit_timeout|reconcile_timeout|identity_unconfirmed|original_rejection_already_terminal|'
                r'original_result_already_terminal|original_request_interrupted) ([a-f0-9]{64})', wire)
            if finish:
                level = 'ERROR' if finish[1] in ('commit_timeout', 'reconcile_timeout', 'identity_unconfirmed') else 'INFO'
                self._append('account_read_finish_recovery', dict(level=level, phase='persist_original_read',
                    outcome=finish[1], request_sha256=finish[2]))
                self._structured_bytes += len(raw)
                return
        if index == 1 and self._unrecognized_structured_line(raw, len(raw)):
            return
        line = raw.decode('utf8', errors='replace').strip()
        frame = re.fullmatch(r'File "(.*)", line ([0-9]{1,8}), in .*', line)
        if frame:
            filename = frame[1].replace('\\', '/').rsplit('/', 1)[-1]
            if filename in self._files:
                self._frames[index].append(dict(file=filename, line=int(frame[2])))
                self._frames[index] = self._frames[index][-8:]
            return
        kind = line.split(':', 1)[0]
        if kind not in self._exceptions:
            return
        code = re.search(r'\[WinError ([0-9]{1,5})\]', line)
        number = re.search(r'\[Errno ([0-9]{1,5})\]', line)
        self._append('stream_exception', dict(stream='stdout' if index == 0 else 'stderr',
            exception_type=kind, winerror=int(code[1]) if code else None,
            errno=int(number[1]) if number else None, frames=list(self._frames[index])))
        self._frames[index].clear()

    def _unrecognized_structured_line(self, raw, line_bytes):
        if not re.match(rb'GH_[A-Z0-9_]', raw):
            return False
        self._unrecognized_structured_count += 1
        # 每代头八条足以暴露协议漂移，后续只计数，避免挤占正常诊断。
        if self._unrecognized_structured_count <= 8:
            name = bytes(raw[:_STRUCTURED_PREFIX_LOOKAHEAD]).split(None, 1)[0]
            self._append('unrecognized_structured_line', dict(
                level='WARNING',  # 诊断帧未通过协议检查。
                prefix=name.decode('ascii') if name in self._structured_names else 'unknown',  # 仅记录已登记的协议名。
                line_bytes=line_bytes))  # 原始字节数，包含实际收到的行尾。
        return True

    def feed(self, index, chunk):
        """同次消费管道，返回本流计入原普通输出限额的累计字节。"""
        with self._lock:
            self._sizes[index] += len(chunk)
            self._hashes[index].update(chunk)
            for part in chunk.splitlines(keepends=True):
                pending = self._pending[index]
                complete = part.endswith(b'\n')
                if self._oversize[index]:
                    self._oversize[index] += len(part)
                elif len(pending)+len(part) > 8192:
                    self._oversize[index] = len(pending) + len(part)
                    pending.extend(part[:max(0, _STRUCTURED_PREFIX_LOOKAHEAD-len(pending))])
                    del pending[_STRUCTURED_PREFIX_LOOKAHEAD:]
                else:
                    pending.extend(part)
                if complete:
                    if not self._oversize[index]:
                        self._line(index, bytes(pending))
                    elif index == 1:
                        self._unrecognized_structured_line(pending, self._oversize[index])
                    pending.clear()
                    self._oversize[index] = 0
            prefixes = self._structured_stderr.get(self.component, ())
            if index != 1 or not prefixes:
                return self._sizes[index]
            pending = self._pending[index]
            # 仅暂缓可能的固定诊断帧；无效整行或超长仍回到原输出预算。
            provisional = len(pending) if not self._oversize[index] and any(
                len(pending) <= (_MINUTE_TIMING_BYTES if prefix == _MINUTE_TIMING_PREFIX else 160)
                and (prefix.startswith(pending) or pending.startswith(prefix)) for prefix in prefixes) else 0
            return self._sizes[index] - self._structured_bytes - provisional

    def finish(self, index):
        """EOF时落盘尾行和整流摘要；原内存前缀稍后清空也保留诊断。"""
        with self._lock:
            if self._oversize[index]:
                if index == 1:
                    self._unrecognized_structured_line(self._pending[index], self._oversize[index])
            elif self._pending[index]:
                self._line(index, bytes(self._pending[index]))
            self._pending[index].clear()
            self._oversize[index] = 0
            self._append('stream_summary', dict(stream='stdout' if index == 0 else 'stderr',
                bytes=self._sizes[index], sha256=self._hashes[index].hexdigest()))
            return self._sizes[index] - (self._structured_bytes if index == 1 else 0)

    def snapshot(self):
        """独立诊断纯值；日志故障与原进程状态各自留证。"""
        with self._lock:
            return dict(schema='guanheng.process-log-status.v1', records_written=self._written,
                        write_failures=self._errors, records_pending=self._queued, records_dropped=self._dropped,
                        max_series_bytes=self.max_bytes*(self.backups+1), queue_capacity=256,
                        output_truncated_count=len(self._truncated_streams),  # 本代已截断的标准管道数。
                        pipe_read_degraded_count=self._pipe_read_degraded_count,  # 本代读降级次数。
                        unrecognized_structured_count=self._unrecognized_structured_count)  # 本代拒收帧总条数。

    def drain(self, timeout=1.):
        """独立验真在既定预算内等候本代落盘；原进程start/close从不调用。"""
        return self._drained.wait(timeout)
