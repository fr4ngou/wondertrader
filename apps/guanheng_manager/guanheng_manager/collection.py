"""独占 QuoteFactory 工作区并按固化日清单持续归档。"""

from concurrent.futures import ThreadPoolExecutor
from configparser import Error as IniError
from contextlib import closing, suppress
from datetime import datetime, time as Time
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
from threading import Event
from time import monotonic, time
from uuid import uuid4
from zoneinfo import ZoneInfo

from .connections import adapter_imports, runtime, verify_runtime_role
from .guardian import process_identity
from .state import ROOT, absolute, encode, lease, read, write
from .writer import Writer


def locations(cfg):
    work = Path(cfg['storage_root']) / 'work'
    # 旧版本的进程仍由旧配置定位，切换目录后可正常停止。
    job = Path(cfg['runtime_dir']) if 'runtime_dir' in cfg else work / 'quote-factory'
    return work, job, Path(cfg['receipts_dir'] or work.parent / 'history')


def _capture_directory(work, job):
    return (job if job == work / 'quote-factory' else work) / 'capture-status'


def archive_request_path(cfg):
    work, _, _ = locations(cfg)
    legacy = work / 'quote-factory/archive-retry.json'
    return legacy if 'runtime_dir' not in cfg or legacy.is_file() else work / 'archive-retry.json'


def _clock():
    return datetime.now(ZoneInfo('Asia/Shanghai'))


def _today(now):
    return int(now.strftime('%Y%m%d'))


def _calendar(cfg, day):
    if not cfg['calendar_file']:
        raise ValueError('未登记统一交易日历')
    from proxy.exchange_calendar import load_calendar
    calendar = load_calendar(cfg['calendar_file'])
    coverage, closures = calendar['calendar_coverage'], calendar['calendar_weekday_closures']
    if not calendar.get('version') or any(not coverage[market][0] <= day <= coverage[market][1]
                                          for market in ('SH', 'SZ')):
        raise ValueError('统一交易日历尚未覆盖此次采集日期')
    if set(closures['SH']) != set(closures['SZ']):
        raise ValueError('沪深采集必须使用同一份休市日历')
    return calendar


def _native(cfg):
    spec = read(Path(cfg['quote_factory_config']))
    if not isinstance(spec, dict) or spec.keys() - {'binaries', 'contracts', 'data_helper', 'archive_time', 'archive_tick'}:
        raise ValueError('QuoteFactory 部署参数无效')
    for key in ('binaries', 'data_helper'):
        spec[key] = Path(absolute(spec[key], key))
    if spec.get('contracts'):
        spec['contracts'] = Path(absolute(spec['contracts'], 'contracts'))
    from manager.collection import parse_archive_time
    _, hour, minute, _ = parse_archive_time(spec.get('archive_time'))
    spec['archive_after'] = Time(hour, minute)
    return spec


def _manifest(cfg, native, day, calendar):
    from manager.collection import read_contracts, stock_scope

    work, _job, _archive = locations(cfg)
    directory = work / 'manifests'
    directory.mkdir(exist_ok=True)
    path = directory / f'{day}.json'
    if path.exists():
        manifest = _read_manifest(path, day)
        if manifest['calendar_version'] != calendar['version']:
            raise ValueError('当日清单与当前日历版本不符')
        return manifest
    from .instrument_scope import verified_scope
    contracts, version, skipped = verified_scope(cfg, day, calendar)
    if native.get('contracts'):
        allowed = set(stock_scope(read_contracts(native['contracts'])))
        for exchange, suffix in (('SSE','SH'),('SZSE','SZ')):
            contracts[exchange] = {code: row for code, row in contracts[exchange].items()
                                   if f'{code}.{suffix}' in allowed}
    symbols = stock_scope(contracts)
    if not symbols:
        raise ValueError('当前采集目录未提供沪深股票或 ETF')
    catalogue = {market: contracts[market] for market in ('SSE', 'SZSE')}
    manifest = {'day': day, 'calendar_version': calendar['version'], 'symbols': symbols, 'contracts': catalogue,
                'instrument_version': version, 'excluded': skipped}
    manifest['version'] = _manifest_version(manifest)
    write(path, manifest)
    return manifest


def _manifest_version(manifest):
    return sha256(encode({key: value for key, value in manifest.items() if key != 'version'})).hexdigest()


def _read_manifest(path, day):
    from manager.collection import stock_scope

    manifest = read(path)
    if (not isinstance(manifest, dict) or manifest.get('day') != day or not manifest.get('symbols')
            or not manifest.get('calendar_version') or not manifest.get('instrument_version')
            or manifest.get('version') != _manifest_version(manifest)
            or manifest['symbols'] != stock_scope(manifest['contracts'])):
        raise ValueError('按日固化的历史采集清单已损坏')
    return manifest


def _prepare(cfg, native, manifest, calendar):
    from manager.collection import read_contracts

    work, job, archive = locations(cfg)
    (work / 'market').mkdir(exist_ok=True)
    archive.mkdir(parents=True, exist_ok=True)
    (job / 'parsers').mkdir(exist_ok=True)
    capture = _capture_directory(work, job)
    capture.mkdir(exist_ok=True)
    common = ROOT / 'dist/common'
    binaries = native['binaries']
    binary = 'QuoteFactory.exe' if os.name == 'nt' else 'QuoteFactory'
    parser = 'ParserQmtProxy.dll' if os.name == 'nt' else 'libParserQmtProxy.so'
    ext = '*.dll' if os.name == 'nt' else '*.so*'
    if any(not (binaries / name).is_file() for name in (binary, parser)) or not native['data_helper'].is_file():
        raise ValueError('未找到同一版本的 QuoteFactory、Parser 或 WtDtHelper')
    shutil.copy2(binaries / binary, job / binary)
    for item in binaries.glob(ext):
        if item.is_file() and item.name != parser and 'traderqmtproxy' not in item.name.lower():
            shutil.copy2(item, job / item.name)
    shutil.copy2(binaries / parser, job / 'parsers' / parser)
    for name in ('logcfgdt.yaml', 'statemonitor.yaml'):
        source = ROOT / 'dist/QuoteFactory' / name
        shutil.copy2(source, job / name)
    monitor = job / 'statemonitor.yaml'
    timing = native['archive_after']
    value, count = re.subn(rb'(^SD0930:[ \t]*\r?\n(?:[ \t]+[^\r\n]*\r?\n)*?[ \t]+proctime:[ \t]*)\d+',
                           rb'\g<1>' + str(timing.hour * 100 + timing.minute).encode('ascii'),
                           monitor.read_bytes(), count=1, flags=re.MULTILINE)
    if count != 1:
        raise ValueError('缺少原生盘后归档时段')
    monitor.write_bytes(value)
    contracts = manifest['contracts']
    products = read_contracts(common / 'stk_comms.json')
    for market in ('SSE', 'SZSE'):
        if 'ETF' not in products[market]:
            products[market]['ETF'] = dict(products[market]['STK'], precision=3, pricetick=0.001)
    holidays = read_contracts(common / 'holidays.json')
    holidays['CHINA'] = sorted(map(str, calendar['calendar_weekday_closures']['SH']))
    write(job / 'contracts.json', contracts)
    write(job / 'commodities.json', products)
    write(job / 'holidays.json', holidays)
    subscription = {'full_market': True}
    if native.get('contracts'):
        codes = (f'{"SSE" if code.endswith(".SH") else "SZSE"}.{code[:6]}' for code in manifest['symbols'])
        subscription = {'code': ','.join(codes)}
    path = job / 'dtcfg.json'
    write(path, {
        'basefiles': {'contract': 'contracts.json', 'commodity': 'commodities.json',
                      'session': str(common / 'sessions.json'), 'holiday': 'holidays.json', 'utf-8': True},
        'statemonitor': 'statemonitor.yaml',
        'writer': {'path': str(work / 'market'), 'module': 'WtDataStorage', 'async': True, 'groupsize': 1000,
                   'disabletick': native.get('archive_tick') is not True, 'disablemin1': False,
                   'disablemin5': False, 'disableday': False},
        'parsers': [{'active': True, 'id': 'qmt-collection', 'module': 'ParserQmtProxy', **subscription,
                     'proxy': read(Path(cfg['client_config'])), 'capture_status_dir': str(capture)}],
    }, private=True)
    return job / binary


def _archive_window(now, native):
    # 全推 Proxy 在工作日 09:00–15:00 拒绝补数（即使当天是节假日）。
    return now.weekday() >= 5 or now.time() < Time(9) or now.time() >= native['archive_after']


def _factor_window(now):
    return now.weekday() < 5 and Time(8) <= now.time() < Time(9, 25)


def _sync_factors(cfg, archive, manifest, stop):
    from history.bars import from_day
    from history.factors import SNAPSHOT, WT_FILE, read_snapshot, revisions, wt_document
    from sdk.python_client import Client

    info = runtime(cfg['client_config'], cfg['client_stubs'])
    verify_runtime_role(info, 'fullpush')
    if 'QueryAdjustmentFactors' not in info['operations']:
        print('全推配对尚未启用复权因子查询', flush=True)
        return True
    if not info['agent_ready'] or info['calendar_version'] != manifest['calendar_version']:
        raise ValueError('全推 Agent 或交易日历尚未就绪')
    day, source = manifest['day'], info['source_id']
    if not source:
        raise ValueError('无法核实复权事件来源')
    archive.mkdir(parents=True, exist_ok=True)
    current = read_snapshot(archive) if (archive / SNAPSHOT).is_file() else {}
    previous = current.get('records', {}) if current.get('source_id') == source else {}
    # ETF 优先发布，首次全量期间的其余股票按证券进度续跑。
    codes = []
    for exchange, entries in manifest['contracts'].items():
        codes.extend(f"{exchange}.{row['product']}.{symbol}" for symbol, row in entries.items())
    if not codes:
        raise ValueError('复权因子缺少当日证券范围')
    codes.sort(key=lambda code: ('.ETF.' not in code, code))

    def paused():
        now = _clock()
        return stop() or _today(now) != day or not _factor_window(now)

    with closing(Client(cfg['client_config'])) as sdk:
        records, errors = revisions(sdk, codes, previous, from_day(day), paused)
    if (records or not current) and (records != previous or not (archive / WT_FILE).is_file()
                                     or not (archive / SNAPSHOT).is_file()):
        write(archive / WT_FILE, wt_document(records))
        write(archive / SNAPSHOT, {'schema': 1, 'source_id': source, 'records': records})
    missing = sum(records.get(code, {}).get('through', 0) < day for code in codes)
    print(f'{day} 复权因子同步，完成 {len(codes) - missing}/{len(codes)}，待重试 {missing}'
          f'（{", ".join(sorted(set(errors.values()))) or "无 RPC 错误"}）', flush=True)
    return not missing


def _publish_manifest(cfg, native, path, day, history_only, refresh, should_stop):
    from sdk.python_client import Client
    from history.bars import HistorySource
    from proxy.collection_archive import Dsb, archive_retry_plan, publish_day

    work, job, archive = locations(cfg)
    manifest = _read_manifest(path, day)
    receipt = archive / f'qmt-archive-{day}.json'
    old = read(receipt) if receipt.is_file() else {}
    retry = archive / f'qmt-retry-{day}.json'
    same_scope = (old.get('manifest_version') == manifest['version']
                  and old.get('archive_tick', False) == native.get('archive_tick', False))
    if old.get('state') == 'published' and same_scope and not refresh and not retry.is_file():
        return
    progress_file = retry if retry.is_file() else receipt
    progress = read(retry) if progress_file == retry else old
    # 没有新的 Writer 证据时，不循环重做仅剩 Tick 缺口的全市场归档。
    if (history_only and not refresh and progress.get('manifest_version') == manifest['version']
            and native.get('archive_tick') and progress.get('history_only') and progress.get('failures')
            and set(progress['failures'].values()) == {'missing_writer_archive'}
            and (len(progress.get('finished', ())) + len(progress.get('suspended', ()))
                 == len(manifest['symbols']) * 3)):
        return
    # 已发布回执用于展示。手工复核以单独的回执记录新一轮进度与重试次数。
    same_progress_scope = (progress.get('manifest_version') == manifest['version']
                           and progress.get('archive_tick', False) == native.get('archive_tick', False)
                           and progress.get('state') == 'pending')

    def clock_ms():
        return int(_clock().timestamp() * 1000)

    retry_plan = archive_retry_plan(progress if same_progress_scope else {}, now_ms=clock_ms(), manual=refresh,
                                    mtime_ms=progress_file.stat().st_mtime_ns // 1_000_000 if same_progress_scope else 0)
    if retry_plan is None:
        return
    # 升级前后分开的记录都对应同一数据集。保留原始缺口证据供补跑使用。
    logs = {_capture_directory(work, job), work / 'quote-factory/capture-status'}
    recorded = []
    for directory in logs:
        capture = directory / f'{day}.log'
        if capture.is_file():
            recorded.extend(capture.read_text(encoding='ascii').splitlines())
    reconcile = (history_only or refresh or retry.is_file() or progress.get('reconcile') is True or 'gap' in recorded
                 or not any(line.startswith('data ') for line in recorded))
    with closing(Client(cfg['client_config'])) as sdk:
        result = publish_day(Dsb(native['data_helper']), HistorySource(sdk), work / 'market', archive, day,
                             manifest['symbols'], reconcile=reconcile, refresh=refresh, history_only=history_only,
                             should_stop=should_stop, manifest_version=manifest['version'],
                             archive_tick=native.get('archive_tick', False), retry_plan=retry_plan, clock_ms=clock_ms)
    print(f'{day} 归档 {result["state"]}，停牌 {len(result.get("suspended", ()))} 项，待补 {len(result["failures"])} 项',
          flush=True)
    return result


def archived(cfg, native, requested=None, should_stop=None, *, writer_idle=False, automatic=False):
    """调用方持有工作区锁且确认无活动 Writer 时，才允许脱离原生收盘标记补线。"""
    from proxy.collection_archive import archived_through

    def paused():
        return (should_stop and should_stop()) or not _archive_window(_clock(), native)

    now = _clock()
    if not _archive_window(now, native):
        return False
    work, _job, _archive = locations(cfg)
    through = archived_through(work / 'market')
    today = _today(now)
    processed = False
    # 当日优先。手工请求只影响对应日期，旧清单损坏或尚未就绪不阻塞其他日期。
    for path in sorted((work / 'manifests').glob('????????.json'), reverse=True):
        if paused():
            break
        if not path.stem.isdecimal():
            continue
        day = int(path.stem)
        refresh = requested == day
        if requested is not None and not refresh and not automatic:
            continue
        if day > today or (day == today and now.time() < native['archive_after']):
            continue
        history_only = day > through
        if history_only and not writer_idle:
            continue
        try:
            result = _publish_manifest(cfg, native, path, day, history_only, refresh, paused)
            if result and (requested is None or refresh):
                processed = not paused()
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, sqlite3.Error) as error:
            print(f'{day} 归档待重试 ({type(error).__name__})', flush=True)
    return processed


def _archive_cycle(cfg, native, stop, writer_idle):
    request = archive_request_path(cfg)
    requested = None
    if request.is_file():
        try:
            day = read(request)['day']
            if type(day) is not int or not 19900101 <= day <= 29991231:
                raise ValueError('交易日格式错误')
            datetime.strptime(str(day), '%Y%m%d')
            requested = day
        except (ValueError, KeyError, TypeError):
            rejected = request.with_name(f'{request.stem}-invalid-{uuid4().hex}.json')
            os.replace(request, rejected)
            print(f'归档补跑请求无效，已保留为 {rejected.name}，可以重新提交', flush=True)
        except OSError:
            print('归档补跑请求暂时无法读取', flush=True)
    done = archived(cfg, native, requested, stop, writer_idle=writer_idle, automatic=True)
    if requested is not None and done:
        request.unlink(missing_ok=True)
    if (locations(cfg)[0] / 'archive-range.json').is_file():
        from .archive_range import process
        process(cfg, native, stop)


def collection_status(cfg):
    work, job, _archive = locations(cfg)
    path = job / 'quotefactory.status.json'
    if not path.is_file():
        return 'waiting', '等待 Writer 启动'
    status = read(path)
    if not isinstance(status, dict):
        return 'unknown', 'Writer 进程待核实'
    state = status.get('state')
    if state == 'closed':
        return 'ready', '采集调度已就绪，等待交易时段'
    if state == 'retrying':
        reason = status.get('catalog_rpc')
        if isinstance(reason, str) and re.fullmatch('[A-Z_]{1,40}', reason):
            return 'degraded', f'证券目录 ListInstruments 查询失败（{reason}），等待重试'
        return 'degraded', '等待重试，请检查统一日历、全推网关与采集清单'
    created = status.get('created_at')
    if state != 'running' or not created or process_identity(status.get('pid'), expected_created=created) != created:
        return 'unknown', 'Writer 进程待核实'
    now = _clock()
    if Time(9, 30) <= now.time() <= Time(11, 30):
        start = Time(9, 30)
    elif Time(13) <= now.time() <= Time(15):
        start = Time(13)
    else:
        return 'ready', '等待开市'
    capture = _capture_directory(work, job) / f'{status["day"]}.log'
    reference = max(datetime.combine(now.date(), start, now.tzinfo).timestamp(),
                    status.get('started_at', 0), capture.stat().st_mtime if capture.is_file() else 0)
    if now.timestamp() - reference > 180:
        return 'degraded', '盘中长时间未见采集心跳，检查订阅与捕获缺口'
    return 'ready', ''


def run(cfg):
    import grpc

    adapter_imports(cfg['client_stubs'])
    work, job, _archive = locations(cfg)
    work.mkdir(parents=True, exist_ok=True)
    job.mkdir(parents=True, exist_ok=True)
    capture_dir = _capture_directory(work, job)
    status = job / 'quotefactory.status.json'
    stop_file = job / 'quotefactory.stop'
    stopped = Event()
    for signum in (signal.SIGTERM, signal.SIGINT, *([signal.SIGBREAK] if os.name == 'nt' else [])):
        signal.signal(signum, lambda _signum, _frame: stopped.set())
    with (lease(work / 'collection.lock') as lock, lease(job / 'writer.lock') as runtime_lock,
          ThreadPoolExecutor(max_workers=1, thread_name_prefix='factor-sync') as factor_worker):
        if lock is None:
            raise RuntimeError('该工作目录已有采集 Writer')
        if runtime_lock is None:
            raise RuntimeError('QuoteFactory 程序目录已被占用')
        legacy = work / 'quote-factory/quotefactory.status.json'
        for record in dict.fromkeys((status, legacy)):
            previous = read(record) if record.is_file() else {}
            created = previous.get('created_at') or None
            birth = process_identity(previous.get('pid'), expected_created=created)
            if birth and (created is None or birth == created):
                raise RuntimeError('上次登记的原生 Writer 尚未退出')
            if ((record == status or not status.exists()) and previous.get('state') == 'running'
                    and previous.get('storage_root', str(work.parent)) == str(work.parent)):
                _gap(capture_dir, previous.get('day') or _today(_clock()))
        stop_file.unlink(missing_ok=True)
        def stop():
            return stopped.is_set() or stop_file.exists()
        native = _native(cfg)
        writer = None
        captured_day = None
        flagged_day = None
        next_archive = 0.0
        next_attempt = 0.0
        next_factor = 0.0
        factor_job = None
        factor_day = None
        calendar_day = None
        idle_status = None
        catalog_rpc = None
        last_idle = None
        try:
            while not stop():
                now = _clock()
                day = _today(now)
                if writer is not None and (captured_day != day or not writer.alive()):
                    writer.stop()
                    writer = None
                    if captured_day == day:
                        _gap(capture_dir, captured_day)
                        if now.time() < native['archive_after']:
                            raise RuntimeError('采集 Writer 异常退出')
                # 盘前 09:00 开始准备，15:00 之后首次启动只等盘后补线。
                capture = Time(9) <= now.time() < Time(15)
                after_close = now.time() >= native['archive_after']
                factor_window = _factor_window(now)
                manifest = None
                if writer is None and (capture or after_close or factor_window) and monotonic() >= next_attempt:
                    catalog_rpc = None
                    try:
                        if calendar_day != day:
                            calendar = _calendar(cfg, day)
                            calendar_day = day
                        if now.weekday() < 5 and day not in calendar['calendar_weekday_closures']['SH']:
                            manifest = _manifest(cfg, native, day, calendar)
                        idle_status = 'closed'
                    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError,
                            sqlite3.Error, grpc.RpcError) as error:
                        idle_status = 'retrying'
                        if isinstance(error, grpc.RpcError):
                            code = getattr(error, 'code', lambda: None)()
                            catalog_rpc = code.name if isinstance(code, grpc.StatusCode) else 'UNKNOWN'
                        reason = f'ListInstruments {catalog_rpc}' if catalog_rpc else type(error).__name__
                        print(f'{day} 采集清单待重试 ({reason})', flush=True)
                    next_attempt = monotonic() + 30
                if factor_job and factor_job[1].done():
                    scheduled, result = factor_job
                    try:
                        if result.result():
                            factor_day = scheduled
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError, grpc.RpcError) as error:
                        print(f'{scheduled} 复权因子待重试（{type(error).__name__}）', flush=True)
                    factor_job = None
                if (factor_window and not factor_job and factor_day != day and monotonic() >= next_factor
                        and (work / 'manifests' / f'{day}.json').is_file()):
                    try:
                        factor_manifest = _read_manifest(work / 'manifests' / f'{day}.json', day)
                        factor_job = (day, factor_worker.submit(_sync_factors, cfg, work.parent / 'factors',
                                                                factor_manifest, stop))
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        print(f'{day} 复权清单待重试（{type(error).__name__}）', flush=True)
                    next_factor = monotonic() + 60
                if manifest and capture and not stop() and _clock().time() < Time(15):
                    binary = _prepare(cfg, native, manifest, calendar)
                    generation = uuid4().hex

                    def register(pid):
                        birth = process_identity(pid)
                        if not birth:
                            raise RuntimeError('无法核实原生 Writer 创建时间')
                        write(status, {'state': 'running', 'day': day, 'pid': pid, 'created_at': birth,
                                       'capture_generation': generation, 'started_at': time(),
                                       'storage_root': str(work.parent)})

                    writer = Writer([str(binary), '-c', 'dtcfg.json'], job, lock, register)
                    captured_day = day
                    idle_status = last_idle = None
                if writer is None:
                    current_idle = {'state': idle_status or 'closed', 'day': day}
                    if catalog_rpc:
                        current_idle['catalog_rpc'] = catalog_rpc
                    if current_idle != last_idle:
                        write(status, current_idle)
                        last_idle = current_idle
                elif flagged_day != day:
                    try:
                        state, _ = collection_status(cfg)
                    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                        print(f'Writer 状态待重读 ({type(error).__name__})', flush=True)
                    else:
                        if state == 'degraded':
                            _gap(capture_dir, day)
                            flagged_day = day
                if (work / 'archive-range-stop.json').is_file():
                    from .archive_range import check_cancel
                    try:
                        check_cancel(work)
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        print(f'区间任务停止请求异常 ({type(error).__name__})', flush=True)
                if _archive_window(now, native) and monotonic() >= next_archive:
                    next_archive = monotonic() + 30
                    try:
                        _archive_cycle(cfg, native, stop, writer_idle=writer is None)
                    except (OSError, ValueError, RuntimeError, IniError, KeyError, TypeError, AttributeError, grpc.RpcError) as error:
                        print(f'归档待重试 ({type(error).__name__})', flush=True)
                stopped.wait(1)
        finally:
            stopped.set()
            if writer is not None:
                with suppress(OSError):
                    stop_file.touch()
                writer.stop()
            with suppress(OSError):
                write(status, {'state': 'stopped'})
            with suppress(OSError):
                stop_file.unlink(missing_ok=True)


def _gap(capture, day):
    path = capture / f'{day}.log'
    path.parent.mkdir(exist_ok=True)
    with path.open('a', encoding='ascii') as log:
        log.write('gap\n')
