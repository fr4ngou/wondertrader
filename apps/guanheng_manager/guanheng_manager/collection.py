"""独占 QuoteFactory 工作区并按固化日清单持续归档。"""

from configparser import Error as IniError
from contextlib import closing, suppress
from datetime import datetime, time as Time, timedelta
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
from struct import Struct
from threading import Event
from time import monotonic, time
from uuid import uuid4
from zoneinfo import ZoneInfo

from .configuration import COLLECTION, LEGACY_WRITER_CLOSE_TIME
from .connections import adapter_imports, runtime, verify_runtime_role
from .guardian import process_identity
from .state import ROOT, WT_SESSIONS, absolute, encode, lease, read, write
from .writer import Writer


HISTORY_TURN_SECONDS = 25
STATE_MONITOR_TEMPLATE = ROOT / 'dist/QuoteFactory/statemonitor.yaml'
MINUTE_BLOCK_HEADER = Struct('<8sHHIII')  # RTDayBlockHeader，见 WtDataStorage/DataDefine.h。
MINUTE_BAR_BYTES = Struct('<IIQ9d').size  # WTSBarStruct。
TICK_BYTES = Struct('<16s32s13d4I43d').size  # WTSTickStruct。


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


def _calendar(cfg, day=None):
    if not cfg['calendar_file']:
        raise ValueError('未登记统一交易日历')
    from proxy.exchange_calendar import load_calendar
    calendar = load_calendar(cfg['calendar_file'])
    closures = calendar['calendar_weekday_closures']
    if not calendar.get('version') or (day is not None and not _calendar_covers(calendar, day)):
        raise ValueError('统一交易日历尚未覆盖此次采集日期')
    if set(closures['SH']) != set(closures['SZ']):
        raise ValueError('沪深采集必须使用同一份休市日历')
    return calendar


def _calendar_covers(calendar, day):
    coverage = calendar['calendar_coverage']
    return all(coverage[market][0] <= day <= coverage[market][1] for market in ('SH', 'SZ'))


def _native(cfg, *, writer=False):
    spec = read(Path(cfg['quote_factory_config']))
    if not isinstance(spec, dict) or spec.keys() - COLLECTION.keys() - {'binaries', 'data_helper', LEGACY_WRITER_CLOSE_TIME}:
        raise ValueError('QuoteFactory 部署参数无效')
    spec.pop(LEGACY_WRITER_CLOSE_TIME, None)
    # 旧版配置可能启用了 Tick 归档。共用历史目录时必须禁止原生转存。
    spec['archive_tick'] = False
    for key in ('binaries', 'data_helper'):
        spec[key] = Path(absolute(spec[key], key))
    if spec.get('contracts'):
        spec['contracts'] = Path(absolute(spec['contracts'], 'contracts'))
    from manager.collection import parse_archive_time
    _, hour, minute, _ = parse_archive_time(spec.get('archive_time') or COLLECTION['archive_time'], label='QMT 正式归档时间')
    spec['archive_after'] = Time(hour, minute)
    if not writer:
        return spec

    # 只有采集进程使用 wtpy 环境中的 YAML 依赖。观衡服务的归档接口仅校验归档时间。
    import yaml

    # 运行日程与启动时写入使用同一份原生配置。
    spec['state_monitor'] = STATE_MONITOR_TEMPLATE.read_bytes()
    try:
        monitor = yaml.safe_load(spec['state_monitor'])['SD0930']
        close, process = monitor['closetime'], monitor['proctime']
        if (type(close) is not int or type(process) is not int
                or process < close or not 0 <= process < 2400 or process % 100 >= 60):
            raise ValueError()
    except (KeyError, TypeError, ValueError, yaml.YAMLError) as error:
        raise ValueError('QuoteFactory 原生 SD0930 盘后时段无效') from error
    spec['writer_close_after'] = Time(process // 100, process % 100)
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


def _readers_clear(gate):
    # Reader 先登记再检查入口。先关入口再扫描，晚到的 Reader 不能打开映射。
    # 采集器只判断文件占用，不替 Web 签发组合排空或重启凭证。
    from guanheng_app.process_evidence import readers_stopped

    try:
        if gate.is_symlink():
            return False
        gate.touch()
        return gate.is_file() and readers_stopped(gate.parent)
    except (OSError, ValueError, RuntimeError, OverflowError) as error:
        print(f'无法核实 Reader 登记 ({type(error).__name__})', flush=True)
        return False


def _isolate_stale_minutes(work, archive, day):
    rt = archive / 'rt'
    isolated = work / 'stale-minute-cache' / uuid4().hex
    required = work / f'strategy-recovery-required-{day}'
    recovered = work / f'strategy-recovered-{day}'
    damaged = False
    cleared = False

    def check_link(path):
        if path.is_symlink() or path.is_junction():
            raise ValueError(f'盘中分钟缓存目录或文件不能使用链接：{path}')

    for path in (rt.parent, rt, isolated.parent):
        check_link(path)
    for period, expected_type, item_bytes in (('min1', 1, MINUTE_BAR_BYTES), ('min5', 2, MINUTE_BAR_BYTES),
                                              ('ticks', 3, TICK_BYTES)):
        minute_dir = rt / period
        check_link(minute_dir)
        for exchange in ('SSE', 'SZSE'):
            directory = minute_dir / exchange
            check_link(directory)
            for path in directory.glob('*.dmb'):
                check_link(path)
                if not path.is_file():
                    raise ValueError(f'盘中分钟缓存必须是普通文件：{path}')
                with path.open('rb') as stream:
                    header = stream.read(MINUTE_BLOCK_HEADER.size)
                    flag, kind, version, size, capacity, date = MINUTE_BLOCK_HEADER.unpack(
                        header.ljust(MINUTE_BLOCK_HEADER.size, b'\0'))
                    length = os.fstat(stream.fileno()).st_size
                if (flag == b'&^%$#@!\0' and kind == expected_type and version in (1, 3)
                        and 0 < capacity and size <= capacity and 19900101 <= date <= day
                        and len(header) == MINUTE_BLOCK_HEADER.size):
                    if date == day:
                        if version == 3 and length >= MINUTE_BLOCK_HEADER.size + capacity * item_bytes:
                            continue
                        damaged, group = True, 'invalid'
                    else:
                        group = str(date)
                else:
                    damaged = True
                    group = 'invalid'
                # 异常退出后，策略可能仍映射旧文件。须等策略进程排空后才可移动。
                if not cleared:
                    if not required.is_file():
                        recovered.unlink(missing_ok=True)
                    if not _readers_clear(required):
                        raise RuntimeError('盘中缓存待隔离，等待策略停止确认')
                    cleared = True
                target = isolated / group / path.relative_to(rt)
                target.parent.mkdir(parents=True, exist_ok=True)
                path.rename(target)
    recovered.unlink(missing_ok=True)
    required.unlink(missing_ok=True)
    if isolated.exists():
        print(f'{day} 已隔离旧的或损坏的分钟缓存：{isolated}', flush=True)
    return damaged


def _prepare(cfg, native, manifest, calendar):
    from manager.collection import read_contracts

    work, job, archive = locations(cfg)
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
    shutil.copy2(ROOT / 'dist/QuoteFactory/logcfgdt.yaml', job / 'logcfgdt.yaml')
    (job / 'statemonitor.yaml').write_bytes(native['state_monitor'])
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
                      'session': str(WT_SESSIONS), 'holiday': 'holidays.json', 'utf-8': True},
        'statemonitor': 'statemonitor.yaml',
        'writer': {'path': str(archive), 'module': 'WtDataStorage', 'async': True, 'groupsize': 1000,
                   'disablehis': True, 'disabletick': True, 'disablemin1': False,
                   'disablemin5': False, 'disableday': False},
        'parsers': [{'active': True, 'id': 'qmt-collection', 'module': 'ParserQmtProxy', **subscription,
                     'proxy': read(Path(cfg['client_config'])), 'capture_status_dir': str(capture)}],
    }, private=True)
    return job / binary


def _archive_calendar(cfg, now):
    try:
        return _calendar(cfg, _today(now))
    except (OSError, ValueError, KeyError, TypeError):
        return {}  # 日历无效时保留平日保护窗口。


def _archive_window(now, native, calendar):
    from proxy.exchange_calendar import market_closed

    return now.time() < Time(9) or now.time() >= native['archive_after'] or market_closed(now.date(), calendar)


def archive_allowed(day, now, native, calendar, *, manual=False):
    today = _today(now)
    if manual and day < today:
        return True
    return (day <= today and (day < today or now.time() >= native['archive_after'])
            and _archive_window(now, native, calendar))


def _previous_trading_day(now, calendar):
    from proxy.exchange_calendar import market_closed

    first = max(calendar['calendar_coverage'][market][0] for market in ('SH', 'SZ'))
    day = now - timedelta(days=1)
    while (code := _today(day)) >= first:
        if not market_closed(day, calendar):
            return code
        day -= timedelta(days=1)
    return None


def _remaining(guard, timeout):
    if guard is None:
        return timeout
    left = (guard - _clock()).total_seconds()
    if left <= 0:
        from history.bars import HistoryDeadline
        raise HistoryDeadline('已到 Writer 收盘保护时间')
    return min(timeout, left)


class _GuardedHistory:
    """所有查询共用同一个绝对截止时间，包括预取、停牌和复权分页。"""

    def __init__(self, sdk, guard):
        self.sdk, self.guard = sdk, guard
        self.history = sdk.history

    @property
    def timeout(self):
        return _remaining(self.guard, self.sdk.timeout)

    def close(self):
        self.sdk.close()


def _history_client(cfg, guard):
    from sdk.python_client import Client
    sdk = Client(cfg['client_config'])
    return _GuardedHistory(sdk, guard) if guard is not None else sdk


def _collection_runtime(cfg, calendar_version, guard=None):
    info = runtime(cfg['client_config'], cfg['client_stubs'], timeout=_remaining(guard, 1.25))
    verify_runtime_role(info, 'fullpush')
    if not info['agent_ready'] or info['calendar_version'] != calendar_version:
        raise ValueError('全推 Agent 或交易日历尚未就绪')
    return info


def _sync_factors(cfg, archive, manifest, calendar_version, stop, guard=None):
    from history.bars import from_day
    from history.factors import SNAPSHOT, WT_FILE, read_snapshot, revisions, wt_document

    info = _collection_runtime(cfg, calendar_version, guard)
    if 'QueryAdjustmentFactors' not in info['operations']:
        print('全推配对尚未启用复权因子查询', flush=True)
        return True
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

    with closing(_history_client(cfg, guard)) as sdk:
        records, errors = revisions(sdk, codes, previous, from_day(day), stop)
    if (records or not current) and (records != previous or not (archive / WT_FILE).is_file()
                                     or not (archive / SNAPSHOT).is_file()):
        write(archive / WT_FILE, wt_document(records))
        write(archive / SNAPSHOT, {'schema': 1, 'source_id': source, 'records': records})
    missing = sum(records.get(code, {}).get('through', 0) < day for code in codes)
    print(f'{day} 复权因子同步，完成 {len(codes) - missing}/{len(codes)}，待重试 {missing}'
          f'（{", ".join(sorted(set(errors.values()))) or "无 RPC 错误"}）', flush=True)
    return not missing


def _publish_manifest(cfg, native, path, day, history_only, refresh, should_stop, *,
                      recover_exhausted=False, request_id=None, guard=None):
    from history.bars import HistorySource
    from proxy.collection_archive import Dsb, archive_retry_plan, has_legacy_suspensions, publish_day

    work, _, archive = locations(cfg)
    manifest = _read_manifest(path, day)
    receipt = archive / f'qmt-archive-{day}.json'
    old = read(receipt) if receipt.is_file() else {}
    retry = archive / f'qmt-retry-{day}.json'
    # 旧版已完成的归档也包含全部正式 K 线，无需因关闭 Tick 而重新拉取。
    same_scope = old.get('manifest_version') == manifest['version']
    if (old.get('state') == 'published' and same_scope and not refresh and not retry.is_file()
            and not has_legacy_suspensions(old)):
        return
    progress_file = retry if retry.is_file() else receipt
    progress = read(retry) if progress_file == retry else old
    legacy_suspensions = has_legacy_suspensions(progress)
    # 已发布回执用于展示。手工复核以单独的回执记录新一轮进度与重试次数。
    same_progress_scope = (not legacy_suspensions and progress.get('manifest_version') == manifest['version']
                           and not progress.get('archive_tick')
                           and progress.get('state') == 'pending' and progress.get('reconcile') is True)

    def clock_ms():
        return int(_clock().timestamp() * 1000)

    retry_plan = archive_retry_plan(progress if same_progress_scope else {}, now_ms=clock_ms(), manual=refresh,
                                    recover_exhausted=recover_exhausted,
                                    mtime_ms=progress_file.stat().st_mtime_ns // 1_000_000 if same_progress_scope else 0)
    if retry_plan is None:
        return
    # 正式 K 线始终从 QMT 核验。staging 仅用于识别断点，不读写 Writer 临时历史。
    staging = work
    if same_progress_scope and progress.get('staging') == str(work / 'market'):
        staging = work / 'market'  # 兼容升级前未完成的 K 线回执
    with closing(_history_client(cfg, guard)) as sdk:
        result = publish_day(Dsb(native['data_helper']), HistorySource(sdk), staging, archive, day,
                             manifest['symbols'], reconcile=True, refresh=refresh, history_only=history_only,
                             should_stop=should_stop, manifest_version=manifest['version'],
                             marker_root=archive, retry_plan=retry_plan,
                             clock_ms=clock_ms, request_id=request_id)
    print(f'{day} 归档 {result["state"]}，停牌 {len(result.get("suspended", ()))} 项，无数据 {len(result.get("no_data", ()))} 项，待补 {len(result["failures"])} 项',
          flush=True)
    return result


def archived(cfg, native, requested=None, should_stop=None, *, writer_idle=False, automatic=False, calendar=None,
             recovery_day=None, request_id=None, should_yield=None, guard=None):
    """按日归档，手工补历史时可直接查询 QMT，无需等待当天 Writer。"""
    from grpc import RpcError
    from proxy.collection_archive import archived_through

    now = _clock()
    if calendar is None:
        calendar = _archive_calendar(cfg, now)

    today = _today(now)
    work, _job, archive = locations(cfg)
    manifests = work / 'manifests'
    if _archive_window(now, native, calendar):
        paths = sorted(manifests.glob('????????.json'), reverse=True)
    else:
        paths = [path for day in dict.fromkeys((recovery_day, requested))
                 if day is not None and day < today and (path := manifests / f'{day}.json').is_file()]
        if not paths:
            return False
    try:
        through = archived_through(archive)
    except (OSError, ValueError, IniError) as error:
        # 无法核实 Writer 收盘进度时，仍可按清单独立核验 QMT 正式 K 线。
        through = 0
        print(f'无法核实 Writer 收盘标记（{type(error).__name__}），仅核验 QMT 历史 K 线', flush=True)
    processed = False
    # 当日优先。手工请求只影响对应日期，旧清单损坏或尚未就绪不阻塞其他日期。
    for path in paths:
        if (should_stop and should_stop()) or (should_yield and should_yield()):
            break
        if not path.stem.isdecimal():
            continue
        day = int(path.stem)
        refresh = requested == day
        if requested is not None and not refresh and not automatic:
            continue
        current = _clock()
        prior_catchup = (refresh or day == recovery_day) and day < _today(current)
        deadline = monotonic() + HISTORY_TURN_SECONDS if prior_catchup else None
        before_automatic = prior_catchup and not _archive_window(current, native, calendar)
        def paused():
            current = _clock()
            return (bool(should_stop and should_stop())
                    or not archive_allowed(day, current, native, calendar, manual=refresh or prior_catchup)
                    or (before_automatic and _archive_window(current, native, calendar))
                    or bool(should_yield and should_yield())
                    or (deadline is not None and monotonic() >= deadline))

        if paused():
            continue
        history_only = day > through
        if history_only and not writer_idle and not prior_catchup:
            continue
        try:
            result = _publish_manifest(cfg, native, path, day, history_only, refresh, paused,
                                       recover_exhausted=day == recovery_day,
                                       request_id=request_id if refresh else None, guard=guard)
            if result and (requested is None or refresh):
                processed = not result.get('pending_attempt')
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, sqlite3.Error, RpcError) as error:
            print(f'{day} 归档待重试 ({type(error).__name__})', flush=True)
    return processed


def _archive_cycle(cfg, native, stop, writer_idle, *, calendar=None, recovery_day=None, manual_only=False,
                   should_yield=None, guard=None):
    now = _clock()
    if calendar is None:
        calendar = _archive_calendar(cfg, now)
    request = archive_request_path(cfg)
    requested = None
    request_id = None
    if request.is_file():
        try:
            record = read(request)
            day = record['day']
            if type(day) is not int or not 19900101 <= day <= 29991231:
                raise ValueError('交易日格式错误')
            datetime.strptime(str(day), '%Y%m%d')
            request_id = record.get('id') or f'{day}-{request.stat().st_mtime_ns}'
            requested = day
        except (ValueError, KeyError, TypeError):
            rejected = request.with_name(f'{request.stem}-invalid-{uuid4().hex}.json')
            os.replace(request, rejected)
            print(f'归档补跑请求无效，已保留为 {rejected.name}，可以重新提交', flush=True)
        except OSError:
            print('归档补跑请求暂时无法读取', flush=True)
    done = False
    if not manual_only or (requested is not None and requested < _today(now) and _calendar_covers(calendar, requested)):
        done = archived(cfg, native, requested, stop, writer_idle=writer_idle, automatic=not manual_only,
                        calendar=calendar, recovery_day=recovery_day, request_id=request_id, should_yield=should_yield, guard=guard)
    if requested is not None and done:
        request.unlink(missing_ok=True)
    if not _archive_window(now, native, calendar) and _archive_window(_clock(), native, calendar):
        return  # 先在下一轮处理刚到时间的自动归档。
    if (locations(cfg)[0] / 'archive-range.json').is_file():
        from .archive_range import process
        process(cfg, native, stop, calendar=calendar, should_yield=should_yield, guard=guard)


def _writer_close_complete(market, day):
    from proxy.collection_archive import archived_through

    try:
        if archived_through(market) != day:
            return False
        # CMD_CLEAR_CACHE writes the snapshot before deleting these directories.
        snapshot = market / 'his/snapshot' / f'{day}.csv'
        return snapshot.stat().st_size > 0 and not any(
            (market / 'rt' / name).exists() for name in ('min1', 'min5', 'ticks', 'orders', 'queue', 'trans'))
    except (OSError, ValueError, IniError):
        return False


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
    work, job, archive = locations(cfg)
    work.mkdir(parents=True, exist_ok=True)
    job.mkdir(parents=True, exist_ok=True)
    capture_dir = _capture_directory(work, job)
    status = job / 'quotefactory.status.json'
    stop_file = job / 'quotefactory.stop'
    stopped = Event()
    for signum in (signal.SIGTERM, signal.SIGINT, *([signal.SIGBREAK] if os.name == 'nt' else [])):
        signal.signal(signum, lambda _signum, _frame: stopped.set())
    with lease(work / 'collection.lock') as lock, lease(job / 'writer.lock') as runtime_lock:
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
        native = _native(cfg, writer=True)
        from native_runtime import check_collection
        check_collection(native)
        writer = None
        captured_day = None
        flagged_day = None
        cleared_day = None
        next_archive = 0.0
        next_attempt = 0.0
        next_calendar = 0.0
        next_storage = 0.0
        storage_day = None
        next_factor = 0.0
        factor_days = set()
        calendar_day = None
        calendar_ready = False
        calendar = {}
        previous_day = None
        idle_status = None
        catalog_rpc = None
        last_idle = None
        in_capture_window = False
        try:
            while not stop():
                now = _clock()
                day = _today(now)
                guard = None
                if writer is not None:
                    # 原生 Writer 到 proctime 自动转存、清理，不认识观衡的排空标记。
                    # 提前停止未排空的采集，遗留映射由下次启动的恢复流程处理。
                    close = datetime.combine(now.date(), native['writer_close_after'], tzinfo=now.tzinfo)
                    if captured_day == day and cleared_day != day:
                        guard = close - timedelta(minutes=5)
                        if now >= guard and _readers_clear(work / f'strategy-drain-request-{day}'):
                            cleared_day = day
                            guard = None
                    if guard is not None and now >= guard:
                        writer.stop()
                        writer = None
                        guard = None
                        idle_status = 'degraded'
                        _gap(capture_dir, day)
                        print(f'{day} 未确认策略排空，已提前停止 Writer，保留盘中缓存', flush=True)
                    elif (captured_day == day and now >= close
                            and _writer_close_complete(archive, day)):
                        writer.stop()
                        writer = None
                        idle_status = 'closed'
                    elif captured_day != day or not writer.alive():
                        writer.stop()
                        writer = None
                        if captured_day == day:
                            _gap(capture_dir, captured_day)
                            if now.time() < native['writer_close_after']:
                                raise RuntimeError('采集 Writer 异常退出')
                # 首次启动、跨日先核对本地缓存，不依赖 QMT 上线或交易日历。
                if storage_day != day and monotonic() >= next_storage:
                    try:
                        ready = work / f'strategy-data-ready-{day}'
                        ready.unlink(missing_ok=True)
                        if _isolate_stale_minutes(work, archive, day):
                            _gap(capture_dir, day)
                        for marker in work.glob('strategy-*-????????'):
                            match = re.fullmatch(
                                r'strategy-(data-ready|drain-request|drained|recovery-required|recovered)-(\d{8})',
                                marker.name)
                            if match and int(match[2]) < day:
                                marker.unlink(missing_ok=True)
                        ready.touch()
                        storage_day = day
                        next_attempt = 0.0
                    except (OSError, ValueError, RuntimeError) as error:
                        next_storage = monotonic() + 5
                        print(f'{day} 盘中缓存待核对：{error}', flush=True)
                if (calendar_day != day or not calendar_ready) and monotonic() >= next_calendar:
                    next_calendar = monotonic() + 30
                    try:
                        calendar = _calendar(cfg)
                        _collection_runtime(cfg, calendar['version'], guard)
                        calendar_ready = _calendar_covers(calendar, day)
                        previous_day = _previous_trading_day(now.date(), calendar) if calendar_ready else None
                        calendar_day = day
                        factor_days.clear()
                        next_factor = 0.0
                        idle_status, catalog_rpc = ('closed' if calendar_ready else 'retrying'), None
                        if not calendar_ready:
                            print(f'{day} 统一交易日历尚未覆盖当天', flush=True)
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError, grpc.RpcError) as error:
                        calendar, previous_day = {}, None
                        calendar_day, calendar_ready = None, False
                        idle_status, catalog_rpc = 'retrying', None
                        print(f'{day} 交易日历待核对 ({type(error).__name__})', flush=True)
                trading_day = (calendar_day == day and calendar_ready and now.weekday() < 5
                               and day not in calendar['calendar_weekday_closures']['SH'])
                capture = trading_day and Time(9) <= now.time() < Time(15)
                if capture and not in_capture_window:
                    next_attempt = 0.0
                in_capture_window = capture
                manifest = None
                binary = None
                if writer is None and trading_day and now.time() >= Time(8) and monotonic() >= next_attempt:
                    catalog_rpc = None
                    try:
                        manifest = _manifest(cfg, native, day, calendar)
                        if capture and storage_day == day:
                            _collection_runtime(cfg, calendar['version'])
                            if not stop() and _today(_clock()) == day and _clock().time() < Time(15):
                                binary = _prepare(cfg, native, manifest, calendar)
                        idle_status = 'retrying' if capture and storage_day != day else 'closed'
                    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError,
                            sqlite3.Error, grpc.RpcError) as error:
                        idle_status = 'retrying'
                        if isinstance(error, grpc.RpcError):
                            code = getattr(error, 'code', lambda: None)()
                            catalog_rpc = code.name if isinstance(code, grpc.StatusCode) else 'UNKNOWN'
                        reason = f'ListInstruments {catalog_rpc}' if catalog_rpc else type(error).__name__
                        print(f'{day} 采集清单待重试 ({reason})', flush=True)
                    next_attempt = monotonic() + 30
                if binary:
                    generation = uuid4().hex

                    def register(pid):
                        birth = process_identity(pid)
                        if not birth:
                            raise RuntimeError('无法核实原生 Writer 创建时间')
                        write(status, {'state': 'running', 'day': day, 'pid': pid, 'created_at': birth,
                                       'capture_generation': generation, 'started_at': time(),
                                       'storage_root': str(work.parent)})

                    current = _clock()
                    if not stop() and _today(current) == day and Time(9) <= current.time() < Time(15):
                        writer = Writer([str(binary), '-c', 'dtcfg.json'], job, lock, register)
                        captured_day = day
                        guard = datetime.combine(current.date(), native['writer_close_after'],
                                                 tzinfo=current.tzinfo) - timedelta(minutes=5)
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
                        if state == 'degraded':
                            _gap(capture_dir, day)
                            flagged_day = day
                    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
                        print(f'Writer 状态或采集缺口待重试 ({type(error).__name__})', flush=True)
                if (work / 'archive-range-stop.json').is_file():
                    from .archive_range import check_cancel
                    try:
                        check_cancel(work)
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        print(f'区间任务停止请求异常 ({type(error).__name__})', flush=True)
                def yield_to_capture():
                    current = _clock()
                    return stop() or _today(current) != day or (guard is not None and current >= guard) or (
                        trading_day and writer is None and Time(9) <= current.time() < Time(15)
                        and (now.time() < Time(9) or monotonic() >= next_attempt))

                current_factor_day = day if trading_day and now.time() >= Time(8) else None
                factor_targets = [target for target in (previous_day, current_factor_day)
                                  if target is not None and target not in factor_days
                                  and (work / 'manifests' / f'{target}.json').is_file()]
                if calendar_day == day and monotonic() >= next_archive:
                    started = monotonic()
                    next_archive = started + 30

                    def yield_archive():
                        return bool(factor_targets) and monotonic() >= started + HISTORY_TURN_SECONDS

                    try:
                        # 即使 Writer 尚未清理完成，QMT 正式 K 线归档仍须按时执行。
                        allow_history_only = writer is None or now.time() >= native['writer_close_after']
                        _archive_cycle(cfg, native, yield_to_capture, writer_idle=allow_history_only,
                                       calendar=calendar, recovery_day=previous_day, manual_only=not calendar_ready,
                                       should_yield=yield_archive, guard=guard)
                    except (OSError, ValueError, RuntimeError, IniError, KeyError, TypeError, AttributeError, grpc.RpcError) as error:
                        print(f'归档待重试 ({type(error).__name__})', flush=True)
                if calendar_day == day and monotonic() >= next_factor and not yield_to_capture():
                    for target in factor_targets:
                        if yield_to_capture():
                            break
                        deadline = monotonic() + HISTORY_TURN_SECONDS

                        def yield_factor():
                            current = _clock()
                            return (yield_to_capture() or monotonic() >= deadline
                                    or now.time() < native['archive_after'] <= current.time())

                        try:
                            factor_manifest = _read_manifest(work / 'manifests' / f'{target}.json', target)
                            if _sync_factors(cfg, work.parent / 'factors', factor_manifest, calendar['version'], yield_factor, guard):
                                factor_days.add(target)
                        except (OSError, ValueError, KeyError, TypeError, RuntimeError, grpc.RpcError) as error:
                            print(f'{target} 复权因子待重试（{type(error).__name__}）', flush=True)
                    if factor_targets:
                        next_factor = monotonic() + 60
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
