"""轻量来源探测及归档摘要。归档回执不能证明某个策略缺数。"""
from datetime import datetime, timezone
import errno
from functools import lru_cache
import json
import os
from pathlib import Path
import re
from time import monotonic

from fastapi import APIRouter, Request, Response


def router(settings):
    routes = APIRouter(prefix='/v1/ui')

    @routes.get('/account/context')
    def account_context(request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        account = request.app.state.qmt_account
        if account is not None:
            return account.context()
        return dict(status='unavailable', scope_id=None, trading_day=None, environment=None,
                    label='未接入账户直查', observed_at=datetime.now(timezone.utc).isoformat())

    @routes.get('/archive/status')
    def archive_status(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        folder = settings.archive_receipts_dir if settings.collection_enabled else None
        return archive_summary(folder)

    @routes.get('/account/attribution')
    def account_attribution(request: Request, response: Response, run_id: str | None = None):
        response.headers['Cache-Control'] = 'no-store'
        account = request.app.state.qmt_account
        empty = dict(scope_id=None, trading_day=None, status='unavailable', records=[], reason='无法确认当前账户来源')
        if account is None:
            return empty
        try:
            deadline = monotonic() + 3
            scope, route, day = account.attribution_route(deadline)
            if not day:
                return empty
            rows = attribution_files(settings.runs_root, day, route[0], run_id)
            if account._route(deadline, scope) != (scope, route, day):
                return empty
            return dict(scope_id=scope, trading_day=day, records=rows, status='partial' if rows else 'unavailable',
                        reason='仅列出已核实的委托关联' if rows else '尚无可核实的运行归属')
        except (OSError, TypeError, ValueError, KeyError):
            return empty

    return routes


def active_archive_run(folder):
    """只有写入者仍持有进度锁时，才把对应回执视为正在运行。"""
    try:
        with (folder / 'qmt-archive-progress.lock').open('rb') as lock:
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBRLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    lock.seek(1)
                    run = lock.read(33).decode('ascii')
                    if re.fullmatch('[0-9a-f]{32}', run):
                        return run
    except (OSError, UnicodeError):
        pass
    return None


@lru_cache(maxsize=4096)
def _receipt(path, inode, mtime_ns, size):
    """回执通过原子替换发布，仅缓存小型摘要，不反复解析历史全市场清单。"""
    if size > 32 << 20:
        raise ValueError
    data = json.loads(path.read_bytes())
    day = str(data['day'])
    if (data['schema'] != 'qmt.collection-publication.v1' or not re.fullmatch('[0-9]{8}', day)
            or path.stem.split('-')[-1] != day or data['state'] not in ('pending', 'published')
            or not isinstance(data['failures'], dict)):
        raise ValueError
    date = datetime.strptime(day, '%Y%m%d').date().isoformat()
    missing = 0
    if data.get('in_progress') is True:
        state = 'running'
    elif data['state'] == 'pending' and data.get('in_progress') is not False:
        state = 'unknown'
    elif data['failures']:
        state, missing = 'partial', len(data['failures'])
    else:
        state = 'complete' if data['state'] == 'published' else 'unknown'
    return (date, state, missing, _receipt_progress(data, date, state, mtime_ns, path.name.startswith('qmt-retry-')),
            data.get('archive_run'))


def _receipt_progress(data, day, state, mtime_ns, retry):
    symbols, finished = data.get('symbols'), data.get('finished')
    suspended, no_data = data.get('suspended', []), data.get('no_data', [])
    if (state == 'unknown' or not isinstance(symbols, list) or not symbols
            or not isinstance(finished, list) or not isinstance(suspended, list) or not isinstance(no_data, list)):
        return None
    if not all(isinstance(value, str) for value in (*symbols, *finished, *suspended, *no_data)):
        return None
    universe = set(symbols)
    periods = {'d1', 'm1', 'm5'}
    if data.get('archive_tick') is True:
        periods.add('tick')
    done, skipped, empty, failures = set(finished), set(suspended), set(no_data), set(data['failures'])
    for key in done | failures | skipped | empty:
        symbol, _, period = key.partition('/')
        if symbol not in universe or period not in periods:
            return None
    if done & failures or (done | failures) & skipped or (done | failures | skipped) & empty:
        return None
    total = len(universe) * len(periods)
    if state == 'complete' and len(done) + len(skipped) + len(empty) != total:
        return None
    return dict(trading_day=day, retry=retry, in_progress=state == 'running', total_count=total,
                history_only=data.get('history_only') is True,
                completed_count=len(done), pending_count=len(failures), suspended_count=len(skipped), no_data_count=len(empty),
                updated_at=datetime.fromtimestamp(mtime_ns / 1_000_000_000, timezone.utc).isoformat())


def archive_summary(folder):
    summary = dict(enabled=bool(folder), status='unknown' if folder else 'disabled',
                   trading_day=None, missing_count=None, first_gap_day=None, in_progress=False,
                   unverified=False, progress=None)
    if not folder:
        return summary
    folder = Path(folder)
    active_run = active_archive_run(folder)
    latest, first_gap, count = '', '', 0
    progress_rank = None
    for pattern in ('qmt-archive-????????.json', 'qmt-retry-????????.json'):
        for path in folder.glob(pattern):
            try:
                stat = path.stat()
                day, state, missing, progress, run = _receipt(path, stat.st_ino, stat.st_mtime_ns, stat.st_size)
            except (OSError, TypeError, ValueError, KeyError, RecursionError):
                summary['unverified'] = True
                continue
            latest = max(latest, day)
            if state == 'running' and (active_run is None or run != active_run):
                state = 'interrupted'
                if progress is not None:
                    progress = dict(progress, in_progress=False, interrupted=True)
            if state == 'partial':
                first_gap = min(first_gap or day, day)
                count += missing
            elif state == 'running':
                summary['in_progress'] = True
            elif state in ('unknown', 'interrupted'):
                summary['unverified'] = True
            if progress is not None:
                rank = state == 'running', day, state != 'interrupted', stat.st_mtime_ns
                if progress_rank is None or rank > progress_rank:
                    summary['progress'], progress_rank = progress, rank
    summary['trading_day'] = latest or None
    if count:
        summary.update(status='partial', first_gap_day=first_gap, missing_count=count)
    elif latest and not summary['in_progress'] and not summary['unverified']:
        summary.update(status='complete', missing_count=0)
    return summary


def _attribution_records(path, run, day, digest):
    if path.resolve() != path or path.stat().st_size > 16 << 20:
        return []
    data = json.loads(path.read_bytes())
    if (data['version'] != 1 or data['identity_digest'] != digest or data['run_id'] != run
            or data['trading_day'] != day or not isinstance(data['records'], list)
            or data['sequence'] != len(data['records'])):
        return []
    # 整份文件通过验证后才参与冲突判定，避免坏文件仅贡献前几条。
    result = []
    for record in data['records']:
        symbol, broker, execution = record['symbol'], record['broker_order_id'], record['execution_id']
        command = record['command_digest']
        if (not re.fullmatch(r'[0-9]{6}\.(SH|SZ|BJ)', symbol) or not re.fullmatch(r'[!-~]{1,128}', broker)
                or execution is not None and not re.fullmatch(r'[!-~]{1,128}', execution)
                or not re.fullmatch('[a-f0-9]{64}', command)):
            return []
        result.append(((symbol, broker, execution), (run, command)))
    return result


def attribution_files(root, day, digest, selected):
    matches = {}
    if not root:
        return []
    folder = Path(root).resolve()
    date = day.replace('-', '')
    for path in folder.glob('*/attribution/' + date + '.json'):
        run = path.parent.parent.name
        if not re.fullmatch('[a-f0-9]{32}', run):
            continue
        try:
            for key, owner in _attribution_records(path, run, date, digest):
                matches.setdefault(key, set()).add(owner)
        except (OSError, TypeError, ValueError, KeyError, RecursionError, RuntimeError):
            continue
    result = []
    for (symbol, broker, execution), owners in matches.items():
        if len(owners) == 1:
            run, _ = next(iter(owners))
            if selected is None or run == selected:
                result.append(dict(run_id=run, symbol=symbol, broker_order_id=broker, execution_id=execution))
    return result
