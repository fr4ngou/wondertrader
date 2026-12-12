"""独占 QuoteFactory 工作区并按固化日清单持续归档。"""

from contextlib import closing
from datetime import datetime, time as Time
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import signal
from threading import Event
from time import monotonic, time
from uuid import uuid4
from zoneinfo import ZoneInfo

from .connections import adapter_imports
from .guardian import process_identity
from .state import ROOT, absolute, encode, lease, read, write
from .writer import Writer


def locations(cfg):
    work = Path(cfg['storage_root']) / 'work'
    return work, work / 'quote-factory', Path(cfg['receipts_dir'] or Path(cfg['storage_root']) / 'history')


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
        manifest = read(path)
        if (manifest['day'] != day or not manifest['symbols'] or manifest['version'] != _manifest_version(manifest)):
            raise ValueError('按日固化的历史采集清单已损坏')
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


def _prepare(cfg, native, manifest, calendar):
    from manager.collection import read_contracts

    work, job, archive = locations(cfg)
    (work / 'market').mkdir(exist_ok=True)
    archive.mkdir(parents=True, exist_ok=True)
    (job / 'parsers').mkdir(exist_ok=True)
    (job / 'capture-status').mkdir(exist_ok=True)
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
    codes = ','.join(f'{"SSE" if code[-2:] == "SH" else "SZSE"}.{code[:6]}' for code in manifest['symbols'])
    path = job / 'dtcfg.json'
    write(path, {
        'basefiles': {'contract': 'contracts.json', 'commodity': 'commodities.json',
                      'session': str(common / 'sessions.json'), 'holiday': 'holidays.json', 'utf-8': True},
        'statemonitor': 'statemonitor.yaml',
        'writer': {'path': str(work / 'market'), 'module': 'WtDataStorage', 'async': True, 'groupsize': 1000,
                   'disabletick': native.get('archive_tick') is not True, 'disablemin1': False,
                   'disablemin5': False, 'disableday': False},
        'parsers': [{'active': True, 'id': 'qmt-collection', 'module': 'ParserQmtProxy', 'code': codes,
                     'proxy': read(Path(cfg['client_config'])), 'capture_status_dir': str(job / 'capture-status')}],
    }, private=True)
    return job / binary


def archived(cfg, native, requested=None, should_stop=None):
    from sdk.python_client import Client
    from history.bars import HistorySource
    from proxy.collection_archive import Dsb, archived_through, publish_day

    work, job, archive = locations(cfg)
    staging = work / 'market'
    through = archived_through(staging)
    processed = False
    for path in sorted((work / 'manifests').glob('*.json')):
        day = int(path.stem)
        if requested is not None and day != requested:
            continue
        if day > through or (should_stop and should_stop()):
            continue
        manifest = read(path)
        if manifest['day'] != day or manifest['version'] != _manifest_version(manifest):
            raise ValueError('历史交易日采集清单损坏')
        receipt = archive / f'qmt-archive-{day}.json'
        old = read(receipt) if receipt.is_file() else {}
        if (old.get('state') == 'published' and old.get('manifest_version') == manifest['version']
                and old.get('archive_tick', False) == native.get('archive_tick', False) and requested is None):
            continue
        gap = job / 'capture-status' / f'{day}.log'
        recorded = gap.read_text(encoding='ascii').splitlines() if gap.is_file() else []
        reconcile = requested is not None or 'gap' in recorded or not any(line.startswith('data ') for line in recorded)
        with closing(Client(cfg['client_config'])) as sdk:
            result = publish_day(Dsb(native['data_helper']), HistorySource(sdk), staging, archive, day,
                                 manifest['symbols'], reconcile=reconcile, refresh=requested is not None,
                                 should_stop=should_stop, manifest_version=manifest['version'],
                                 archive_tick=native.get('archive_tick', False))
        print(f'{day} 归档 {result["state"]}，待补 {len(result["failures"])} 项', flush=True)
        processed = True
    return processed


def collection_status(cfg):
    _work, job, _archive = locations(cfg)
    path = job / 'quotefactory.status.json'
    if not path.is_file():
        return 'waiting', '等待 Writer 启动'
    status = read(path)
    state = status.get('state')
    if state == 'closed':
        return 'waiting', '等待开市'
    if state != 'running' or not status.get('created_at') or process_identity(status.get('pid')) != status.get('created_at'):
        return 'unknown', 'Writer 进程待核实'
    now = _clock().time()
    if not (Time(9, 30) <= now <= Time(11, 30) or Time(13) <= now <= Time(15)):
        return 'ready', '等待开市'
    capture = job / 'capture-status' / f'{status["day"]}.log'
    reference = capture.stat().st_mtime if capture.is_file() else status.get('started_at', 0)
    if time() - reference > 180:
        return 'degraded', '盘中长时间未见采集心跳，检查订阅与捕获缺口'
    return 'ready', ''


def run(cfg):
    adapter_imports(cfg['client_stubs'])
    work, job, _archive = locations(cfg)
    job.mkdir(parents=True, exist_ok=True)
    status = job / 'quotefactory.status.json'
    stop_file = job / 'quotefactory.stop'
    stopped = Event()
    for signum in (signal.SIGTERM, signal.SIGINT, *([signal.SIGBREAK] if os.name == 'nt' else [])):
        signal.signal(signum, lambda _signum, _frame: stopped.set())
    with lease(work / 'collection.lock') as lock:
        if lock is None:
            raise RuntimeError('该工作目录已有采集 Writer')
        previous = read(status) if status.is_file() else {}
        birth = process_identity(previous.get('pid'))
        if birth and (not previous.get('created_at') or birth == previous['created_at']):
            raise RuntimeError('上次登记的原生 Writer 尚未退出')
        if previous.get('state') == 'running':
            _gap(job, previous.get('day') or _today(_clock()))
        stop_file.unlink(missing_ok=True)
        def stop():
            return stopped.is_set() or stop_file.exists()
        native = _native(cfg)
        writer = None
        captured_day = None
        flagged_day = None
        next_archive = 0.0
        calendar_day = None
        try:
            while not stop():
                now = _clock()
                day = _today(now)
                if calendar_day != day:
                    calendar = _calendar(cfg, day)
                    calendar_day = day
                session = now.weekday() < 5 and day not in set(calendar['calendar_weekday_closures']['SH'])
                if writer is not None and (captured_day != day or not writer.alive()):
                    writer.stop()
                    writer = None
                    if captured_day == day:
                        _gap(job, captured_day)
                        raise RuntimeError('采集 Writer 异常退出')
                if session and now.time() < native['archive_after'] and writer is None:
                    manifest = _manifest(cfg, native, day, calendar)
                    binary = _prepare(cfg, native, manifest, calendar)
                    generation = uuid4().hex

                    def register(pid):
                        birth = process_identity(pid)
                        if not birth:
                            raise RuntimeError('无法核实原生 Writer 创建时间')
                        write(status, {'state': 'running', 'day': day, 'pid': pid, 'created_at': birth,
                                       'capture_generation': generation, 'started_at': time()})

                    writer = Writer([str(binary), '-c', 'dtcfg.json'], job, lock, register)
                    captured_day = day
                if writer is None:
                    write(status, {'state': 'closed', 'day': day})
                elif flagged_day != day and collection_status(cfg)[0] == 'degraded':
                    _gap(job, day)
                    flagged_day = day
                if monotonic() >= next_archive:
                    request = job / 'archive-retry.json'
                    try:
                        if request.is_file():
                            if archived(cfg, native, read(request)['day'], stop):
                                request.unlink(missing_ok=True)
                        elif now.time() >= native['archive_after'] or now.hour < 9 or not session:
                            archived(cfg, native, should_stop=stop)
                    except (OSError, ValueError, RuntimeError) as error:
                        print(f'归档待重试 ({type(error).__name__})', flush=True)
                    next_archive = monotonic() + 30
                stopped.wait(1)
        finally:
            if writer is not None:
                stop_file.touch()
                writer.stop()
            write(status, {'state': 'stopped'})
            stop_file.unlink(missing_ok=True)


def _gap(job, day):
    path = job / 'capture-status' / f'{day}.log'
    path.parent.mkdir(exist_ok=True)
    with path.open('a', encoding='ascii') as log:
        log.write('gap\n')
