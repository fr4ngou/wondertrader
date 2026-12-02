"""原采集管理循环的分钟覆盖/闭合日恢复；行情接收线程继续仅交付原Writer。"""
from collections import Counter, deque
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import cached_property
from pathlib import Path
import threading
import logging
import time

from guanheng_qmt_shm_agent.protocol import canonical, decode
from ..guanheng_market_client import MarketUnavailable
from .collection_minute_reader import CollectionMinuteReader
from .market_generation import read_fixed, read_generation
from .minute_counter_quality import negative_counter_count
from .models import IntegrationUnavailable
from .quote_collection_service import MinuteRecoveryTiming, _maintenance_diagnostic
from .security_reference import _descriptor, _reference_catalog, _calendar
from .source_history_preparation import SourcePreparationBudget
from .source_history_transport import BoundHistorySource, SourcePending, require
from .source_history_reads import HistoryCompletion, retained_resume_state

ZONE = timezone(timedelta(hours=8))
_LOG = logging.getLogger(__name__)
_RETAINED_TIMING_OUTCOMES = {
    'consumed': 'retained_consumed',
    'pending': 'retained_pending',
    'ticket_ended': 'retained_ticket_ended',
    'unavailable': 'retained_unavailable',
    'scanning': 'retained_scanning',
}


def metadata(configuration):
    """消费资料owner原固定引用或原market-current，不调用Source/capture。"""
    require(type(configuration) is dict)
    if set(configuration) == {'current_file'}:
        pointer, unused = read_generation(configuration['current_file'])
        descriptor = pointer['configuration']
        value = decode(read_fixed(descriptor['path'], maximum=16777216, identity=descriptor['sha256']))
        require(value['mode'] == 'source-market-snapshot')
        snapshot = _descriptor(value['snapshot'], 16777216)
        for key in ('security_reference', 'calendar'):
            require(value[key]['sha256'] == snapshot['provenance'][key + '_sha256'])
        reference, calendar = value['security_reference'], value['calendar']
    else:
        require(set(configuration) == {'reference', 'calendar'})
        reference, calendar = configuration['reference'], configuration['calendar']
    original = _descriptor(reference, 16777216)
    if original.get('schema') == 'guanheng.security-reference.v3':
        reference = original['provenance']['current_reference']
        original = _descriptor(reference, 16777216)
    return _reference_catalog(original), _calendar(_descriptor(calendar, 1048576)), reference, calendar


class MinuteCollectionMaintenance:
    """创建线程单owner；原准备收据拥有副作用身份，本对象只保留可重建的进度。"""

    def __init__(self, configuration, coverage, *, clock=time.monotonic, wall_clock=time.time):
        self.owner = threading.get_ident()  # 原采集管理线程；原生句柄和补缺调用都在此线程。
        self.clock, self.wall_clock = clock, wall_clock  # 推进间隔用单调时钟，业务日期用北京时间。
        self.coverage = coverage  # 原成功报价纯时间投影，不由本对象修改订阅。
        self.producer = None  # 原SourcePreparingMarket，唯一写owner及原请求身份所有者。
        self.completion = None  # 本实例唯一的已派发历史读取通知连接。
        self.notified_key = None  # 待推进的通知窗口，给新任务让出一轮时保留。
        self.reader = None  # 当前批次标准Reader；关闭未确认时保持本owner强引用。
        self.reader_retry_at = 0.  # 扫描读取器的重试时点，不影响已知补数窗口。
        self.reader_error = None  # 最近扫描读取故障；恢复时清除。
        self.discovery_error = None  # 新日期发现异常，已知缺口继续。
        self.source_time_ms = None  # 成功交付给原Writer的最新来源时间，epoch毫秒。
        self.closed = False  # close成功后不再推进。
        self.rows = {}  # 每证券/日期的可重建覆盖投影，价格留在原Reader/Importer。
        self.recovery_proofs = {}  # 可读覆盖范围内，已验证恢复版本与其文件指纹。
        self.restored_days = set()  # 重启恢复的缺口需要先核对原生归档。
        self.jobs = deque()  # 缺口选择，仅含证券/日期，不制造来源命令或请求ID。
        self.priority_jobs = deque()  # 后发现的优先缺口在下一个新窗口轮次先派发。
        self.queued = set()  # 同轮去重，最大为当前证券数乘日期数。
        self.retry_at = {}  # 未完窗口的下次观察时点；到期仍沿原请求，与新窗口轮流推进。
        self.prefer_retry = True  # 两类队列均可推进时轮流选择，慢失败原请求不会长期抢占未尝试窗口。
        self.prefer_retained_resume = True  # 原读取交接与窗口工作并存时交替，历史责任不会饿死新窗口。
        self.symbols = []  # 本次原生产base支持的标准代码；资料新增只产生订阅差异。
        self.cursor = 0  # 可重建扫描游标；不属于来源完成事实。
        self.dates = ()  # 原官方日历确认的闭合日及当天。
        self.next_step = 0.  # 原管理循环下一次允许推进的单调时刻。
        self.reference_sha = None  # 最近成功资料原件SHA，失败时原成功名册保持。
        self.reference_error = None  # 固定失败类型，不保存来源异常正文。
        self.cycle = 0  # 本进程完成扫描轮数，不作为历史覆盖资格。
        self.next_scan_at = 0.  # 本地补齐积压期间节流重复原生扫描的下一次单调时刻。
        self.next_resume_at = 0.  # 本地补齐积压期间节流历史收据目录续扫的下一次单调时刻。
        self.next_cold_retry_at = 0.  # 本地队列积压期间节流冷历史RPC重试的下一次单调时刻。
        self.last_error_type = None  # 可重试观察失败类型；原生关闭失败向外层收束。
        self.retained_read_resume = retained_resume_state('not_scanned')  # 原已派发读取交接进度，独立于滚动分钟日期。
        try:
            require(type(configuration) is dict and set(configuration) - {'transport_port', 'local_qmt_dat_root'} == {
                'schema', 'producer', 'metadata', 'lookback_trading_days', 'batch_size',
                'interval_seconds', 'retry_seconds', 'priority_symbols'}
                and configuration['schema'] == 'qmt.collection-maintenance.v1')
            c = decode(canonical(configuration))
            for key, maximum in (('lookback_trading_days', 20), ('batch_size', 64)):
                require(type(c[key]) is int and 1 <= c[key] <= maximum)
            for key in ('interval_seconds', 'retry_seconds'):
                require(type(c[key]) in (int, float) and .1 <= c[key] <= 3600)
            require(type(c['priority_symbols']) is list and len(c['priority_symbols']) <= 10000)
            if 'local_qmt_dat_root' in c:
                from .daily_local_prices import validate_local_dat_root
                validate_local_dat_root(c['local_qmt_dat_root'])
            descriptor = c['producer']
            require(type(descriptor) is dict and set(descriptor) == {'path', 'sha256'}
                    and Path(descriptor['path']).is_absolute())
            producer = decode(read_fixed(descriptor['path'], maximum=16777216, identity=descriptor['sha256']))
            require(producer['mode'] == 'source-preparing'
                    and producer['preparation']['partitioned_receipts'] is True)
            self.c = c  # 本实例固定维护策略及原producer描述符。
            self.producer_configuration = producer  # 共享原生产配置，公开读方据此核同一身份。
            from .source_history_preparation import SourcePreparingMarket
            self.producer = SourcePreparingMarket(producer, transport_port=c.get('transport_port'))
            if self.producer.reads.client is not None:
                transport = BoundHistorySource(producer['preparation']['host'], transport_port=c.get('transport_port'))
                self.completion = self.producer.reads.client.completion = HistoryCompletion(transport)
            base = self.producer.base
            require(base._minute_native is not None)
            self.profile = base._minute_native  # 原标准Reader全部固定制品/基础资料身份。
            self.codes = dict(base._minute_codes)  # 原base已验证的证券→标准代码，未接入类别保持缺项。
            requested = dict.fromkeys(symbol for symbol in c['priority_symbols'] if type(symbol) is str)
            priority = [symbol for symbol in requested if symbol in self.codes]
            self.unmapped_priority = sorted(requested.keys() - self.codes.keys())  # 仅供维护诊断。
            self.priority_symbols = frozenset(priority)  # 新窗口入队时按原配置判定优先级。
            self.symbols = priority + sorted(set(self.codes) - self.priority_symbols)
            self.producer.on_pending_day = self._restore_pending_day
            self._refresh_metadata()
        except BaseException:
            self.close()
            raise

    @cached_property
    def local_incomplete_counts(self):
        return {}  # 本地未齐窗口的上次有效分钟数，覆盖扫描重建行时保留。

    @cached_property
    def local_partial_proofs(self):
        return {}  # 按证券和日期保存从准备收据核对过的DAT指纹、网格摘要及条数。

    @cached_property
    def expected_day_grids(self):
        return {}  # 已结束交易日的标准分钟标签网格缓存，避免重复启停原生Reader。

    def _accept_local_partial(self, key, count):
        """保留原生缺口明细，单独展示本地已归档的有效分钟数。"""
        self.rows[key] = dict(self.rows[key], state='local_partial', local_source_count=count,
                              recovered_count=None, recovery_status='source_local_incomplete',
                              recovery_observed_at=self.wall_clock())
        self.local_incomplete_counts.pop(key, None)

    def _refresh_metadata(self):
        try:
            reference, calendar, reference_descriptor, calendar_descriptor = metadata(self.c['metadata'])
            if calendar_descriptor['sha256'] != getattr(self, 'calendar_sha', None):
                from guanheng_market_client.exchange_calendar import official_calendar
                calendar_rows, unused = official_calendar(calendar)
                open_dates = tuple(r['date'] for r in calendar_rows if r['is_open'] == 1)
            else:
                open_dates = self.open_dates
            self.coverage.adopt_reference(reference)
            self.reference_sha = reference_descriptor['sha256']
            self.calendar = calendar  # 原日历声明及验证摘要；交易日算法复用既有模块。
            self.calendar_sha = calendar_descriptor['sha256']
            self.open_dates = open_dates  # 同一已验证日历的纯日期投影；每批扫描复用，不重复遍历多年日历。
            self.reference_error = None
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.coverage.reference_waiting('unavailable')
            self.reference_error = type(error).__name__
            if not hasattr(self, 'calendar'):
                return False
        return True

    def _days(self, now):
        today = now.date().isoformat()
        if not hasattr(self, 'calendar') or not self.calendar['coverage_start'] <= today <= self.calendar['coverage_end']:
            return ()
        previous = [day for day in self.open_dates if day < today]
        dates = previous[-self.c['lookback_trading_days']:]
        if today in self.open_dates:
            dates.append(today)
        return tuple(dates)

    @staticmethod
    def _day_query(symbol, grid):
        exchange, code = symbol.split('.')
        return dict(exchange=exchange, code=code, **{'from': grid[0], 'to': grid[-1]}, limit=len(grid))

    def _restore_pending_day(self, symbol, day):
        key = symbol, day
        if symbol not in self.codes or key in self.queued or key in self.retry_at:
            return
        if self.rows.get(key, {}).get('state') == 'recovered':
            return
        self.rows.setdefault(key, dict(symbol=symbol, date=day, state='recovery_pending'))
        self.restored_days.add(key)
        self.jobs.append(key)
        self.queued.add(key)

    def step(self, *, source_ready=True, source_time_ms=None):
        """每步至多一批原生扫描与一个原窗口推进；原来源调用受其30秒总预算约束。"""
        require(threading.get_ident() == self.owner and not self.closed)
        self.source_time_ms = source_time_ms
        notified = self.completion.completed_key() if self.completion is not None else None
        if notified is not None:
            self.next_step = self.clock()
            if notified in self.retry_at:
                self.retry_at[notified] = self.next_step
                self.notified_key = notified
            else:
                self.prefer_retained_resume = True
        if self.clock() < self.next_step:
            return False
        timing = MinuteRecoveryTiming(self.clock, self.wall_clock)
        try:
            with timing.active():
                self._step(source_ready, timing)
        except BaseException:
            timing.outcome = 'failed'
            raise
        finally:
            timing.emit(queued=len(self.queued), retries=len(self.retry_at),
                        always=bool(self.queued or self.retry_at or timing.outcome != 'idle'),
                        slow_seconds=self.c['interval_seconds'])
        return True

    def _step(self, source_ready, timing):
        wall = datetime.fromtimestamp(self.wall_clock(), ZONE)
        try:
            source = datetime.fromtimestamp(self.source_time_ms / 1000, ZONE) if self.source_time_ms else None
        except (OSError, OverflowError, ValueError):
            source = None
        now = wall
        if source is not None and source.date() > wall.date():
            now = source
        local_cache = self.c.get('local_qmt_dat_root')
        local_priority = bool(local_cache is not None and self.priority_jobs
                              and self.priority_jobs[0][1] == now.date().isoformat())
        # 有已发现的当日重点缺口或本地队列尚有积压且未到节流点时先消费本地原件，避免每补一窗重开原生Reader或空转资料校验。
        skip_scan = (local_priority and bool(self.priority_jobs)) or (
            local_cache is not None and bool(self.queued)
            and self.clock() < getattr(self, 'next_scan_at', 0.))
        if self.cursor == 0 and not local_priority and not skip_scan:
            with timing.phase('reference'):
                self._refresh_metadata()
        dates = self._days(now)
        if not dates and source is not None and source != now:
            now, dates = source, self._days(source)
        today = now.date().isoformat()
        self.discovery_error = None if dates and now is wall else 'source_date_used' if dates else 'calendar_unavailable'
        if dates and dates != self.dates:
            self.dates = dates
            self.rows = {key: value for key, value in self.rows.items()
                         if key[1] in dates or key in self.queued or key in self.retry_at}
            self.recovery_proofs = {key: proof for key, proof in self.recovery_proofs.items()
                                    if key[1] in dates}
            self.local_partial_proofs = {key: proof for key, proof in self.local_partial_proofs.items()
                                         if key[1] in dates}
            self.local_incomplete_counts = {key: count for key, count in self.local_incomplete_counts.items()
                                            if key[1] == today and today in dates}
            self.expected_day_grids = {key: grid for key, grid in self.expected_day_grids.items()
                                       if key[1] in dates or key in self.queued or key in self.retry_at}
            self.cursor = 0
        symbols = [] if skip_scan else self.symbols[self.cursor:self.cursor + self.c['batch_size']]
        if symbols and dates and self.clock() >= self.reader_retry_at:
            try:
                with timing.phase('scan_archive'):
                    self._scan_coverage(symbols, dates, now, local_cache)
            except (OSError, ValueError, RuntimeError) as error:
                kind = type(error).__name__
                if self.reader_error != kind:
                    _maintenance_diagnostic('scan_failed', error)
                self.reader_error = kind
                self.reader_retry_at = self.clock() + self.c['retry_seconds']
            else:
                if self.reader_error:
                    _maintenance_diagnostic('scan_recovered')
                self.reader_error = None
                if local_cache is not None and self.queued:
                    self.next_scan_at = self.clock() + (
                        self.c['retry_seconds'] * 5 if self.cycle >= 1 else self.c['interval_seconds'])
                else:
                    self.next_scan_at = 0.
        # 本地覆盖扫描照常进行；Source尚未连接时保留队首，避免启动失败项排到全市场队尾。
        with timing.phase('schedule'):
            ready_retries = [(due, key) for key, due in self.retry_at.items() if due <= self.clock()]
            local_retries = [(due, key) for due, key in ready_retries
                             if key[1] == today and key in self.local_incomplete_counts]
            window_work = bool(self.queued or ready_retries)
            retry_turn = not self.queued or getattr(self, 'prefer_retry', True)
        local_priority = bool(local_cache is not None and self.priority_jobs and self.priority_jobs[0][1] == today)
        waiting = self.completion is not None and self.completion.future is not None and not self.completion.future.done()
        if (source_ready and not local_priority and self.notified_key is None and not waiting
                and (self.prefer_retained_resume or not window_work)
                and (local_cache is None or not self.queued
                     or self.clock() >= getattr(self, 'next_resume_at', 0.))):
            try:
                with timing.phase('resume_requests'):
                    self.retained_read_resume = self.producer.resume_read_responsibility(
                        self.clock() + self.producer.c['timeout_seconds'])
            except (OSError, ValueError, KeyError, TypeError) as error:
                self.retained_read_resume = retained_resume_state('unavailable')
                _LOG.warning('minute outstanding request scan failed: %s', type(error).__name__)
            resume_state = self.retained_read_resume['state']
            if resume_state == 'scanning' and local_cache is not None and self.queued:
                self.next_resume_at = self.clock() + self.c['retry_seconds']
            elif resume_state != 'scanning':
                self.next_resume_at = 0.
            # 无窗口结果时保留续查结果；有窗口工作时仍按原轮次派发。
            timing.outcome = _RETAINED_TIMING_OUTCOMES.get(resume_state, timing.outcome)
            if resume_state in ('consumed', 'pending', 'ticket_ended'):
                # 原终态由原client交接；下个管理步保留给原窗口队列，未知历史也不能长期独占。
                self.prefer_retained_resume = False
                self.next_step = self.clock() + self.c['interval_seconds']
                return
        if (source_ready or local_cache is not None) and window_work:
            notified = self.notified_key
            cold_retry_due = (not local_priority) and bool(ready_retries) and (
                local_cache is None or not self.queued
                or self.clock() >= getattr(self, 'next_cold_retry_at', 0.))
            if retry_turn and ((notified is not None and not local_priority)
                               or local_retries or cold_retry_due):
                if notified is not None and not local_priority:
                    ready_at, key = self.retry_at[notified], notified
                elif local_retries:
                    ready_at, key = min(local_retries)
                else:
                    ready_at, key = min(ready_retries)
                    if local_cache is not None and self.queued:
                        self.next_cold_retry_at = self.clock() + self.c['retry_seconds']
                timing.ready_delay_ms = round((self.clock() - ready_at) * 1000)
                del self.retry_at[key]
                symbol, day = key
                self.prefer_retry = False
                if key == self.notified_key:
                    self.notified_key = None
            else:
                queue = self.priority_jobs or self.jobs
                symbol, day = key = queue.popleft(); self.queued.remove(key)
                self.prefer_retry = True
                if not self.queued:
                    self.next_cold_retry_at = 0.
            self.prefer_retained_resume = True  # 窗口推进或其失败后，下步仍给原责任交接机会。
            timing.symbol, timing.day = symbol, day
            timing.outcome = 'no_session'
            row = self.rows[key]
            self.local_partial_proofs.pop(key, None)
            try:
                with timing.phase('expected_minutes'):
                    if day < today:
                        grid = self.expected_day_grids.get(key)
                        if grid is None:
                            grid = self.producer.base.expected_minutes(symbol, day)
                            if grid:
                                self.expected_day_grids[key] = list(grid)
                    else:
                        grid = self.producer.base.expected_minutes(symbol, day)
            except (OSError, ValueError, RuntimeError) as error:
                self.retry_at[key] = self.clock() + self.c['retry_seconds']
                timing.outcome = 'session_unavailable'
                _LOG.warning('minute session unavailable: symbol=%s day=%s error=%s', symbol, day, type(error).__name__)
                grid = ()
            if not grid:
                next_retry = self.clock() + self.c['retry_seconds']
                self.retry_at.setdefault(key, next_retry)
                timing.retry_ms = round(self.c['retry_seconds'] * 1000)
            if grid:
                query = self._day_query(symbol, grid)
                recovery_status = 'source_query_pending'
                try:
                    if key in self.restored_days or row['state'] == 'observed_complete':
                        if row['state'] == 'observed_complete' or self.producer.native_day_complete(query, grid):
                            self.producer.track_maintenance_day(query, pending=False)
                            self.rows[key] = dict(row, state='observed_complete')
                            self.local_incomplete_counts.pop(key, None)
                            self.restored_days.discard(key)
                            self.next_step = self.clock()
                            timing.outcome = 'native_already_complete'
                            return
                        self.restored_days.discard(key)
                    if local_cache is not None:
                        recovery_status = 'source_local_pending'
                        with timing.phase('local_cache'):
                            count = self.producer.recover_local_day(query, grid, local_cache)
                        complete = count == len(grid)
                        row = self.rows[key] = dict(row, local_source_count=count)
                        if day < today and 0 < count < len(grid):
                            if (row.get('invalid_counter_count') is None and hasattr(self, 'profile')
                                    and symbol in getattr(self, 'codes', ())):
                                # 重启恢复的窗口可能先于覆盖扫描出队，用同一原生Reader和量额规则核对一次。
                                try:
                                    with self._coverage_reader([symbol]) as reader:
                                        native = reader.read_day(self.codes[symbol], day, 2359)
                                        invalid_count = negative_counter_count(native['bars'])
                                except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
                                    invalid_count = None
                                    _LOG.warning('minute counter inspection failed: symbol=%s day=%s error=%s',
                                                 symbol, day, type(error).__name__)
                                row = self.rows[key] = dict(row, invalid_counter_count=invalid_count)
                            if row.get('invalid_counter_count') == 0:
                                self.producer.track_maintenance_day(query, pending=False)
                                self._accept_local_partial(key, count)
                                timing.outcome = 'source_local_incomplete'
                                more_ready = self.queued or self.notified_key is not None
                                self.next_step = self.clock() + (0 if more_ready else self.c['interval_seconds'])
                                return
                        if complete or day == today:
                            timing.outcome = 'source_local_complete' if complete else 'source_local_incomplete'
                            retry_seconds = self.c['retry_seconds']
                            if complete:
                                self.local_incomplete_counts.pop(key, None)
                            else:
                                # 当日重点缺口初查或发现新增分钟后，按采集节拍复查。
                                previous_count = self.local_incomplete_counts.get(key)
                                self.local_incomplete_counts[key] = count
                                if (symbol in self.priority_symbols
                                        and (previous_count is None or count > previous_count)):
                                    retry_seconds = self.c['interval_seconds']
                                timing.retry_ms = round(retry_seconds * 1000)
                            self.rows[key] = dict(row, state='recovered' if complete else 'recovery_pending',
                                       recovered_count=count if complete else None,
                                       recovery_status='source_local_complete' if complete else 'source_local_incomplete',
                                       recovery_observed_at=self.wall_clock())
                            if not complete:
                                self.retry_at[key] = self.clock() + retry_seconds
                            # 本地有实际进展时继续消费已发现的窗口；空查和外部失败沿原退避。
                            more_ready = (complete and self.queued) or self.notified_key is not None
                            self.next_step = self.clock() + (0 if more_ready else self.c['interval_seconds'])
                            return
                    recovery_status = 'source_query_pending'
                    if not source_ready or self.notified_key is not None:
                        raise SourcePending('original history source unavailable for this window')
                    with timing.phase('source_history'):
                        count = self.producer.recover_source_day(query, grid)
                except SourcePending:
                    count = 0  # 原窗口持有已派发请求，下一轮继续观察同一身份。
                except SourcePreparationBudget:
                    count, recovery_status = 0, 'Backpressure'
                except (OSError, ValueError, KeyError, TypeError, MarketUnavailable, IntegrationUnavailable) as error:
                    count, recovery_status = 0, 'Unavailable'
                    _LOG.warning('minute gap recovery failed: symbol=%s day=%s error=%s',
                                 symbol, day, type(error).__name__)
                else:
                    recovery_status = 'source_window_complete' if count else 'source_window_incomplete'
                timing.outcome = recovery_status
                self.rows[key] = dict(row, state='recovered' if count else 'recovery_pending',
                           recovered_count=count or None,
                           recovery_status=recovery_status, recovery_observed_at=self.wall_clock())
                if count:
                    self.local_incomplete_counts.pop(key, None)
                else:
                    timing.retry_ms = round(self.c['retry_seconds'] * 1000)
                    self.retry_at[key] = self.clock() + self.c['retry_seconds']
                    if (self.notified_key is not None or (self.queued and local_cache is not None)
                            or (self.queued and self.completion is not None
                            and self.completion.future is not None and self.completion.key == key)):
                        # 已受理的慢请求或反压重试不占着下一轮，其他队列中的缓存可马上补。
                        self.next_step = self.clock()
                        return
        elif not source_ready and (self.queued or self.retry_at):
            timing.outcome = 'source_unready'
        elif not window_work and self.retry_at:
            if timing.outcome == 'idle':
                timing.outcome = 'retry_wait'
            timing.retry_ms = round(max(0., min(self.retry_at.values()) - self.clock()) * 1000)
        self.next_step = self.clock() + self.c['interval_seconds']

    @contextmanager
    def _coverage_reader(self, symbols):
        """由管理线程持有本批原生句柄，关闭成功后释放引用。"""
        if getattr(self, 'reader', None) is not None:
            self.reader.close()
            self.reader = None
        selected = {self.codes[symbol]: symbol for symbol in symbols}
        self.reader = reader = CollectionMinuteReader(self.profile, selected)
        try:
            yield reader
        finally:
            reader.close()
            self.reader = None

    def _scan_coverage(self, symbols, dates, now, local_cache):
        today = now.date().isoformat()
        current_recovery = []  # 本批新发现的当日重点缺口，保持配置中的发现次序。
        with self._coverage_reader(symbols) as reader:
            for symbol in symbols:
                for day in dates:
                    cutoff = now.hour * 100 + now.minute if day == today else 2359
                    key = (symbol, day)
                    try:
                        result = reader.read_day(self.codes[symbol], day, cutoff)
                    except (OSError, ValueError, RuntimeError) as error:
                        # 可确认的单次查询失败只影响该证券观察；close失败由批次finally向外收束。
                        self.rows[key] = dict(symbol=symbol, date=day, state='reader_unavailable',
                            error_type=type(error).__name__, expected_count=None, native_count=None,
                            invalid_counter_count=None,  # Reader失败时未取得量额质量；区别成功观察的0。
                            missing_count=None, first_missing=None, last_missing=None,
                            unexpected_count=None, observed_at=self.wall_clock(), recovered_count=None)
                        continue
                    invalid_count = negative_counter_count(result['bars'])
                    full_grid = list(result['expected_minutes']) if (day < today and result['expected_minutes']) else None
                    if full_grid is not None:
                        self.expected_day_grids[key] = full_grid
                    old = self.rows.get(key)
                    restored = old is not None and old['state'] == 'recovered'
                    if restored and (result['missing_minutes'] or invalid_count):
                        grid = full_grid if full_grid is not None else self.producer.base.expected_minutes(symbol, day)
                        if grid:
                            try:
                                proof = self.producer.observe_published_day(
                                    self._day_query(symbol, grid), grid, self.recovery_proofs.get(key))
                            except (OSError, SourcePending, MarketUnavailable):
                                pass  # 暂时读不到，保留上次验证好的归档，下一轮复查。
                            except (ValueError, KeyError, TypeError):
                                restored = False
                                self.recovery_proofs.pop(key, None)
                            else:
                                restored = proof is not None
                                if restored:
                                    self.recovery_proofs[key] = proof
                                else:
                                    self.recovery_proofs.pop(key, None)
                    state = ('recovered' if restored else 'awaiting_market_session' if not result['expected_minutes']
                             else 'observed_complete' if not result['missing_minutes'] and not invalid_count
                             else 'awaiting_closed_day' if day == today and local_cache is None
                             else 'invalid_counters' if invalid_count else 'missing')
                    self.rows[key] = dict(
                        symbol=symbol, date=day, state=state,  # 本次原Reader观察与完整恢复证明分别表达。
                        expected_count=len(result['expected_minutes']), native_count=len(result['bars']),
                        missing_count=len(result['missing_minutes']),  # 全部缺口可按原Reader重建；投影不复制万证券分钟清单。
                        invalid_counter_count=invalid_count,  # 原Reader负量/负额分钟数；原行及标签保持，官方恢复资格单独核。
                        first_missing=next(iter(result['missing_minutes']), None),
                        last_missing=result['missing_minutes'][-1] if result['missing_minutes'] else None,
                        unexpected_count=len(result['unexpected_minutes']),
                        observed_at=self.wall_clock(),  # 原Reader查询完成的本机epoch秒。
                        recovered_count=old.get('recovered_count') if restored else None,
                        local_source_count=old.get('local_source_count') if old else None)  # 本地实际有效数，独立于整日恢复。
                    if state in ('recovered', 'observed_complete'):
                        self.local_incomplete_counts.pop(key, None)
                        self.local_partial_proofs.pop(key, None)
                    if state in ('missing', 'invalid_counters') and key not in self.queued and key not in self.retry_at:
                        if symbol in self.priority_symbols:
                            queue = current_recovery if local_cache is not None and day == today else self.priority_jobs
                        else:
                            queue = self.jobs
                        grid = full_grid if full_grid is not None else self.producer.base.expected_minutes(symbol, day)
                        previous = self.local_partial_proofs.pop(key, None)
                        if grid:
                            query = self._day_query(symbol, grid)
                            if day < today and local_cache is not None and invalid_count == 0:
                                try:
                                    proof = self.producer.observe_local_partial_day(query, grid, local_cache, previous)
                                except (OSError, ValueError, KeyError, TypeError, SourcePending,
                                        SourcePreparationBudget, MarketUnavailable, IntegrationUnavailable) as error:
                                    proof = None
                                    _LOG.warning('minute partial receipt unavailable: symbol=%s day=%s error=%s',
                                                 symbol, day, type(error).__name__)
                                if proof is not None:
                                    self.local_partial_proofs[key] = proof
                                    self._accept_local_partial(key, proof['count'])
                                    continue
                            try:
                                self.producer.track_maintenance_day(query, pending=True)
                            except (OSError, ValueError, KeyError, TypeError) as error:
                                _LOG.warning('minute gap could not be recorded: symbol=%s day=%s error=%s',
                                             symbol, day, type(error).__name__)
                        queue.append(key)
                        self.queued.add(key)
        self.priority_jobs.extendleft(reversed(current_recovery))
        self.cursor += len(symbols)
        if self.cursor >= len(self.symbols):
            self.cursor = 0; self.cycle += 1

    def snapshot(self):
        """供发布端保留上一份明细。行与续查状态更新时始终替换对象。"""
        require(threading.get_ident() == self.owner)
        rows = [value for unused, value in sorted(self.rows.items())]
        return dict(schema='qmt.collection-minute-maintenance.v1', observed_at=self.wall_clock(),
            producer_sha256=self.c['producer']['sha256'], reference_sha256=self.reference_sha,
            reference_error=self.reference_error, last_error_type=self.last_error_type,
            calendar_sha256=getattr(self, 'calendar_sha', None),
            discovery_error=self.discovery_error, unmapped_priority=self.unmapped_priority, reader_error=self.reader_error,
            scan_cycles=self.cycle, scan_cursor=self.cursor, scan_symbols=len(self.symbols),
            dates=list(self.dates), queued_count=len(self.queued), states=dict(Counter(r['state'] for r in rows)), rows=rows,
            retained_read_resume=self.retained_read_resume)  # 有界原ID交接状态；不授分钟完整性。

    def close(self):
        require(threading.get_ident() == self.owner)
        if self.reader is not None:
            self.reader.close()
            self.reader = None
        if self.producer is not None:
            self.producer.close()
            self.producer = None
        self.closed = True
