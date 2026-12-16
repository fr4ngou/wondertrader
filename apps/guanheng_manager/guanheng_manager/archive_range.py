"""手工历史区间任务。由持有工作区锁的采集服务执行，和每日回执分开记账。"""
from contextlib import closing, contextmanager
from datetime import timedelta
from hashlib import sha256
from time import monotonic, sleep
from uuid import uuid4

from .collection import _archive_window, _calendar, _clock, _native, _read_manifest, _today, locations
from .connections import RuntimeUnavailable, adapter_imports, runtime, verify_runtime_role
from .state import encode, lease, read, write


ACTIVE = {'queued', 'running', 'paused'}


def status(cfg):
    path = locations(cfg)[0] / 'archive-range.json'
    return read(path) if path.is_file() else {}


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
        job = read(path) if path.is_file() else {}
        if marker.is_file():
            matched = job.get('state') in ACTIVE and job['id'] == read(marker)['id']
            if matched:
                cancelled = {k: v for k, v in job.items() if k != 'stop_requested'}
                cancelled['state'] = 'cancelled'
                write(path, cancelled)
            marker.unlink(missing_ok=True)
            if matched:
                return False
        if update is not None:
            if job.get('state') not in ACTIVE or job['id'] != update['id']:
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
               failed=0, failures=[], error_counts={}, suspended_count=0, suspended={}, state='queued')
    plan = dict(id=job['id'], days=days, symbols=symbols, calendar=calendar['version'],
                periods=periods, overwrite=overwrite, windows=list(archive_windows(days, periods)))
    job['plan_hash'] = sha256(encode(plan)).hexdigest()
    with _locked(work):
        if status(cfg).get('state') in ACTIVE:
            raise ValueError('已有区间补数任务，请等待完成')
        write(work / 'archive-range-plan.json', plan)
        write(work / 'archive-range.json', job)
    return job


def process(cfg, native, stop):
    import grpc
    from history.bars import HistorySource, archive_batches
    from proxy.collection_archive import ArchiveLockBusy, Dsb, EXCHANGE, SUSPENDED, publication_lease, sync_batch
    from sdk.python_client import Client

    work, _, archive = locations(cfg)
    job = status(cfg)
    if not isinstance(job, dict) or job.get('state') not in ACTIVE:
        return
    marker = work / 'archive-range-stop.json'
    deadline = monotonic() + 25

    def pause():
        return stop() or not _archive_window(_clock(), native) or marker.is_file()

    def defer(reason):
        job['state'] = 'queued'
        job['reason'] = reason
        _checkpoint(work, job)

    if check_cancel(work) or pause():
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
        try:
            info = runtime(cfg['client_config'], cfg['client_stubs'])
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
        try:
            with closing(Client(cfg['client_config'])) as sdk, publication_lease(archive):
                source = HistorySource(sdk)
                for period, days, symbols in batches:
                    if check_cancel(work):
                        return
                    if pause() or monotonic() >= deadline:
                        job['state'] = 'paused' if pause() else 'queued'
                        break
                    results = list(sync_batch(codec, source, archive, symbols, period, days,
                                              overwrite=job['overwrite'], should_stop=pause,
                                              cancelled=marker.is_file, interrupt_on_rpc=True,
                                              suspension_cache=suspension_cache))
                    if len(results) != len(symbols) * len(days):
                        job['state'] = 'paused'
                        break
                    for symbol, day, error, _ in results:
                        if error == SUSPENDED:
                            job['suspended_count'] += 1
                            suspended.setdefault(str(day), []).append(f'{symbol}/{period}')
                        elif error:
                            job['failed'] += 1
                            counts = job.setdefault('error_counts', {})
                            counts[error] = counts.get(error, 0) + 1
                            if len(job['failures']) < 20:
                                job['failures'].append(f'{day} {symbol}/{period} {error}')
                    job['checked'] += len(results)
                    if not _checkpoint(work, job):
                        return
                else:
                    if job['checked'] != job['total']:
                        raise ValueError('区间补数进度与计划不符，请重新提交')
                    job.pop('reason', None)
                    job['state'] = 'partial' if job['failed'] else 'completed'
        except ArchiveLockBusy:
            defer('正式历史目录正在归档或核对，等待下一轮调度')
            return
        except grpc.RpcError as error:
            code = error.code()
            if code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED):
                defer(f'全推历史查询暂时中断（{code.name}），等待自动重试')
                return
            raise ValueError(f'全推历史访问失败（{code.name}）') from None
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        job.update(state='failed', reason=str(error) if isinstance(error, ValueError) else type(error).__name__)
    _checkpoint(work, job)
