"""手工历史区间任务。由持有工作区锁的采集服务执行，和每日回执分开记账。"""
import sqlite3
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from datetime import timedelta
from hashlib import sha256
from time import monotonic, sleep
from uuid import uuid4

from .collection import (HISTORY_TURN_SECONDS, _archive_calendar, _archive_window, _calendar, _clock, _native,
                         _history_client, _remaining, _read_manifest, _today, archive_allowed, locations)
from .connections import RuntimeUnavailable, adapter_imports, runtime, verify_runtime_role
from .state import encode, lease, read, write


ACTIVE = {'queued', 'running', 'paused'}


def _read_state(path):
    try:
        data = read(path)
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def status(cfg):
    return _read_state(locations(cfg)[0] / 'archive-range.json')


@contextmanager
def _locked(work):
    work.mkdir(parents=True, exist_ok=True)
    deadline = monotonic() + 2
    while True:
        with lease(work / 'archive-range.lock') as lock:
            if lock is not None:
                yield
                return
        if monotonic() >= deadline:
            raise ValueError('区间任务正在更新，请稍后重试')
        sleep(0.02)


def cancel(cfg, identifier):
    work = locations(cfg)[0]
    with _locked(work):
        job = status(cfg)
        if not identifier or identifier != job.get('id') or job.get('state') not in ACTIVE:
            raise ValueError('任务已结束或已更换，请刷新状态')
        write(work / 'archive-range-stop.json', {'id': identifier})
        write(work / 'archive-range.json', dict(job, stop_requested=True))


def _checkpoint(work, update=None):
    # 任务切换、停止和进度提交串行化，磁盘发布和远程请求不占用此锁。
    with _locked(work):
        path = work / 'archive-range.json'
        marker = work / 'archive-range-stop.json'
        job = _read_state(path)
        has_marker = marker.is_file()
        if has_marker or job.get('stop_requested') is True:
            stop_id = _read_state(marker).get('id') if has_marker else None
            matched = job.get('state') in ACTIVE and (
                job.get('stop_requested') is True or (stop_id is not None and job.get('id') == stop_id))
            if matched:
                cancelled = {k: v for k, v in job.items() if k != 'stop_requested'}
                cancelled['state'] = 'cancelled'
                write(path, cancelled)
            marker.unlink(missing_ok=True)
            if matched:
                return False
        if update is not None:
            if job.get('state') not in ACTIVE or job.get('id') != update['id']:
                return False
            if job.get('stop_requested') and update.get('state') in ACTIVE:
                update = dict(update, stop_requested=True)
            write(path, update)
        return True


def check_cancel(work):
    return not _checkpoint(work)


def submit(cfg, body):
    adapter_imports(cfg['client_stubs'])
    from history.bars import archive_windows, day_number, from_day
    from proxy.collection_profile import STOCK_OR_ETF

    if not isinstance(body, dict) or type(body.get('latest_manifest', False)) is not bool:
        raise ValueError('请核对补数范围')
    if status(cfg).get('state') in ACTIVE:
        raise ValueError('已有区间补数任务，请等待完成')
    first, last = body.get('start'), body.get('end')
    symbols, periods = body.get('symbols'), body.get('periods')
    overwrite = body.get('overwrite', False)
    if (type(first) is not int or type(last) is not int or not 19900101 <= first <= last <= 21991231
            or type(overwrite) is not bool):
        raise ValueError('请核对补数日期和覆盖设置')
    try:
        start, end = from_day(first), from_day(last)
    except ValueError:
        raise ValueError('补数日期无效') from None
    work = locations(cfg)[0]
    if body.get('latest_manifest') is True:
        if symbols:
            raise ValueError('选择采集清单时请清空自选代码')
        latest = max((work / 'manifests').glob('????????.json'), default=None)
        if not latest or not latest.stem.isdecimal():
            raise ValueError('尚无可用的采集清单')
        symbols = _read_manifest(latest, int(latest.stem))['symbols']
    if (not isinstance(symbols, list) or not symbols
            or not all(isinstance(s, str) and STOCK_OR_ETF.fullmatch(s) for s in symbols)):
        raise ValueError('请输入沪深股票或 ETF 代码，例如 510300.SH')
    if not isinstance(periods, list) or not periods or any(p not in ('m1', 'm5', 'd1') for p in periods):
        raise ValueError('请至少选择一个有效的 K 线周期')
    calendar = _calendar(cfg, first)
    if _calendar(cfg, last)['version'] != calendar['version']:
        raise ValueError('交易日历已更新，请重新提交')
    closed = set(calendar['calendar_weekday_closures']['SH'])
    dates = (start + timedelta(days=n) for n in range((end-start).days + 1))
    days = [day_number(d) for d in dates if d.weekday() < 5 and day_number(d) not in closed]
    if not days:
        raise ValueError('所选区间没有交易日')
    now = _clock()
    if days[-1] > _today(now) or (days[-1] == _today(now) and now.time() < _native(cfg)['archive_after']):
        raise ValueError('结束交易日尚未到配置的归档时间')
    symbols = sorted(set(symbols))
    periods = list(dict.fromkeys(periods))
    job = dict(id=uuid4().hex, start=first, end=last, periods=periods, overwrite=overwrite,
               symbol_count=len(symbols), total=len(days)*len(symbols)*len(periods), checked=0,
               failed=0, failures=[], error_counts={}, suspended_count=0, no_data_count=0, suspended={}, state='queued')
    plan = dict(id=job['id'], days=days, symbols=symbols, calendar=calendar['version'],
                periods=periods, overwrite=overwrite, windows=list(archive_windows(days, periods)))
    job['plan_hash'] = sha256(encode(plan)).hexdigest()
    with _locked(work):
        if status(cfg).get('state') in ACTIVE:
            raise ValueError('已有区间补数任务，请等待完成')
        write(work / 'archive-range-plan.json', plan)
        write(work / 'archive-range.json', job)
    return job


class _YieldRead(Exception):
    """预取仍在进行，交还调度并保留已发布的进度。"""


class _RangeReader:
    """最多提前一个批次，每次只派发一个缺口窗口。主线程独占覆盖判定、DSB 发布和检查点。"""

    def __init__(self, source, client_factory, root, overwrite, should_stop):
        self.source = source
        self.client_factory = client_factory
        self.root, self.overwrite, self.should_stop = root, overwrite, should_stop
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='qmt-range-read')
        self.client = self.pending = self.following = None
        self.disabled = not hasattr(type(source), 'query_batch')
        self.windows = iter(())

    def close(self):
        if self.pending:
            self.pending.cancel()
        try:
            if self.client is not None:
                self.client.close()  # 关闭独立通道，取消尚未交付的 RPC。
        finally:
            self.pool.shutdown(wait=True, cancel_futures=True)

    def batches(self, batches):
        it = iter(batches)
        current = next(it, None)
        while current is not None:
            self.following = next(it, None)
            yield current
            current = self.following

    @staticmethod
    def _request(plan):
        from proxy.collection_archive import EXCHANGE, batch_bounds
        period, days, symbols = plan
        start, end = batch_bounds(days)
        return [f'{EXCHANGE[s[-2:]]}.{s[:6]}' for s in symbols], period, start, end

    def query(self, *args, **kwargs):
        return self.source.query(*args, **kwargs)

    def query_daily_suspensions(self, *args):
        method = getattr(self.source, 'query_daily_suspensions', None)
        return method(*args) if method else {}

    def window_read(self, start_next):
        from history.bars import HistorySource
        from proxy.collection_archive import missing_windows

        if self.disabled or self.pending is not None or self.should_stop():
            return
        try:
            if start_next:
                if not self.following:
                    return
                period, days, symbols = self.following
                self.windows = (self._request((period, window, missing))
                                for missing, window in missing_windows(
                                    self.root, period, days, symbols, self.overwrite, {})
                                if missing)
            args = next(self.windows, None)
            if args is None:
                return
            if self.client is None:
                self.client = self.client_factory()
                self.reader = HistorySource(self.client)
            if not self.should_stop():
                self.prefetched_key = args
                self.pending = self.pool.submit(self.reader.query_batch, *args, as_of=args[-1])
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            # 可选优化失败不影响当前批发布，后续恢复串行。
            self.disabled = True

    def query_batch(self, codes, period, start, end, *, as_of):
        if not hasattr(type(self.source), 'query_batch'):
            return None
        key = codes, period, start, end
        if self.pending is not None and (as_of != end or key != self.prefetched_key):
            # 正式读重新核验覆盖。任务内计划改变时，过期结果不得交给其他窗口。
            if not self.pending.cancel() and not self.pending.done():
                # 已发出的旧请求不能靠 Future.cancel() 撤销。关闭专用连接后才改走串行。
                self.client.close()
                self.client = None
                self.disabled = True
            self.pending = None
            self.windows = iter(())
        if self.pending is None:
            return self.source.query_batch(*key, as_of=as_of)
        while not self.pending.done():
            if self.should_stop():
                raise _YieldRead()
            wait([self.pending], timeout=.1)
        pending, self.pending = self.pending, None
        return pending.result()


def process(cfg, native, stop, *, calendar=None, should_yield=None, guard=None):
    import grpc
    from history.bars import HistoryDeadline, HistorySource, archive_batches
    from proxy.collection_archive import (ArchiveLockBusy, Dsb, EXCHANGE, NO_DATA, SUSPENDED, SUSPENSION_EVIDENCE_VERSION,
                                          WAITING, check_retained_bars_on_empty, has_legacy_suspensions,
                                          history_query_busy, publication_lease, sync_batch)

    work, _, archive = locations(cfg)
    job = status(cfg)
    if job.get('state') not in ACTIVE:
        return
    marker = work / 'archive-range-stop.json'
    deadline = monotonic() + HISTORY_TURN_SECONDS
    now = _clock()
    if calendar is None:
        calendar = _archive_calendar(cfg, now)
    before_automatic = not _archive_window(now, native, calendar)

    def defer(reason):
        job['state'] = 'queued'
        job['reason'] = reason
        _checkpoint(work, job)

    if check_cancel(work) or stop():
        return
    try:
        plan_path = work / 'archive-range-plan.json'
        if not plan_path.is_file():
            raise ValueError('区间补数计划缺失，请重新提交')
        plan = read(plan_path)
        if (not isinstance(plan, dict) or sha256(encode(plan)).hexdigest() != job['plan_hash']
                or 'windows' not in plan or plan.get('id') != job['id']
                or plan.get('overwrite') != job['overwrite'] or plan.get('periods') != job['periods']):
            raise ValueError('区间补数计划已损坏，请重新提交')

        last_day = plan['days'][-1]

        def pause():
            current = _clock()
            return (stop() or marker.is_file() or not archive_allowed(last_day, current, native, calendar, manual=True)
                    or (before_automatic and _archive_window(current, native, calendar)))

        def yield_batch():
            return pause() or bool(should_yield and should_yield()) or monotonic() >= deadline

        if pause():
            return
        try:
            info = runtime(cfg['client_config'], cfg['client_stubs'], timeout=_remaining(guard, 1.25))
        except HistoryDeadline:
            defer('等待 Writer 收盘保护结束')
            return
        except RuntimeUnavailable as error:
            if error.retryable:
                defer('全推代理暂时不可用，等待自动重试')
                return
            raise ValueError(str(error)) from None
        verify_runtime_role(info, 'fullpush')
        if info['calendar_version'] != plan['calendar']:
            raise ValueError('交易日历版本已变化，请重新提交')
        if job.get('source', info['source_id']) != info['source_id']:
            raise ValueError('全推配对来源已变化，请重新提交')
        if not info['agent_ready']:
            defer('全推 Agent 未就绪，等待恢复')
            return
        job.pop('reason', None)
        # 区间任务按批次偏移续跑。旧停牌项须重新检查，已发布的数据仍由覆盖设置控制。
        if has_legacy_suspensions(job):
            job.update(checked=0, failed=0, failures=[], error_counts={}, suspended_count=0, no_data_count=0,
                       suspended={}, retained_on_empty_count=0, retained_on_empty=[])
            job.pop('batch_results', None)
        job['suspension_evidence_version'] = SUSPENSION_EVIDENCE_VERSION
        job.update(source=info['source_id'], state='running')
        archive.mkdir(exist_ok=True, parents=True)
        codec = Dsb(native['data_helper'])
        if not _checkpoint(work, job):
            return
        batches = archive_batches(plan['symbols'], plan['days'], plan['periods'],
                                  windows=plan['windows'], checked=job['checked'])
        suspended = job.setdefault('suspended', {})
        suspension_cache = {}
        for day, items in suspended.items():
            for item in items:
                symbol = item.split('/')[0]
                suspension_cache[f'{EXCHANGE[symbol[-2:]]}.{symbol[:6]}', int(day)] = True
        job.setdefault('suspended_count', 0)
        job.setdefault('no_data_count', 0)
        try:
            with (closing(_history_client(cfg, guard)) as sdk, publication_lease(archive),
                  closing(_RangeReader(HistorySource(sdk), lambda: _history_client(cfg, guard),
                                       archive, job['overwrite'], yield_batch)) as source):
                for period, days, symbols in source.batches(batches):
                    if check_cancel(work):
                        return
                    if yield_batch():
                        job['state'] = 'paused' if pause() else 'queued'
                        break
                    progress = {(symbol, day): error for symbol, day, error in job.get('batch_results', ())}
                    if any(symbol not in symbols or day not in days for symbol, day in progress):
                        raise ValueError('区间补数批次进度与计划不符，请重新提交')
                    try:
                        for symbol, day, error, _ in sync_batch(
                                codec, source, archive, symbols, period, days, overwrite=job['overwrite'],
                                should_stop=yield_batch, cancelled=marker.is_file, interrupt_on_rpc=True,
                                suspension_cache=suspension_cache, progress=progress.copy(),
                                on_window_read=source.window_read):
                            progress[symbol, day] = error
                    finally:
                        if progress:
                            job['batch_results'] = [[symbol, day, error] for (symbol, day), error in sorted(progress.items())]
                    if len(progress) != len(symbols) * len(days) or any(error in WAITING for error in progress.values()):
                        job['state'] = 'paused' if pause() else 'queued'
                        break
                    for (symbol, day), error in sorted(progress.items()):
                        if error in (SUSPENDED, NO_DATA):
                            try:
                                if check_retained_bars_on_empty(codec, archive, symbol, period, day):
                                    job['retained_on_empty_count'] = job.get('retained_on_empty_count', 0) + 1
                                    examples = job.setdefault('retained_on_empty', [])
                                    if len(examples) < 20:
                                        examples.append(f'{day} {symbol}/{period}')
                            except (OSError, ValueError) as exc:
                                error = type(exc).__name__
                        if error == SUSPENDED:
                            job['suspended_count'] += 1
                            suspended.setdefault(str(day), []).append(f'{symbol}/{period}')
                        elif error == NO_DATA:
                            job['no_data_count'] += 1
                        elif error:
                            job['failed'] += 1
                            counts = job.setdefault('error_counts', {})
                            counts[error] = counts.get(error, 0) + 1
                            if len(job['failures']) < 20:
                                job['failures'].append(f'{day} {symbol}/{period} {error}')
                    job['checked'] += len(progress)
                    job.pop('batch_results', None)
                    if not _checkpoint(work, job):
                        return
                else:
                    if job['checked'] != job['total']:
                        raise ValueError('区间补数进度与计划不符，请重新提交')
                    job.pop('reason', None)
                    job['state'] = 'partial' if job['failed'] else 'completed'
        except _YieldRead:
            job['state'] = 'paused' if pause() else 'queued'
            _checkpoint(work, job)
            return
        except HistoryDeadline:
            defer('历史查询总时限已到，等待下一轮调度')
            return
        except ArchiveLockBusy:
            defer('正式历史目录正在归档或核对，等待下一轮调度')
            return
        except grpc.RpcError as error:
            code = error.code()
            if history_query_busy(error):
                defer('全推历史查询通道繁忙，等待下一轮调度')
                return
            if code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED):
                defer(f'全推历史查询暂时中断（{code.name}），等待自动重试')
                return
            raise ValueError(f'全推历史访问失败（{code.name}）') from None
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        job.update(state='failed', reason=str(error) if isinstance(error, ValueError) else type(error).__name__)
    _checkpoint(work, job)
