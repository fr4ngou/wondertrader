"""配置第二套只读配对，组装原生采集进程及其收盘任务。"""
import argparse
from configparser import Error as MarkerError
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

from manager.runtime import ProxyRuntime, _lease, _load, _save
from manager.setup import ROOT
from proxy.collection_profile import STOCK_OR_ETF, collection_symbols
from proxy.manifest import verify_manifest


EXCHANGE = {'SH': 'SSE', 'SZ': 'SZSE'}
FIELDS = {'pair', 'model', 'work', 'archive', 'adapters', 'data_helper', 'contracts'}
OPTIONAL_FIELDS = {'storage_root', 'archive_time'}
DEFAULT_ARCHIVE_TIME = '16:00'


def parse_archive_time(value=DEFAULT_ARCHIVE_TIME):
    text = (value or DEFAULT_ARCHIVE_TIME).strip()
    match = re.fullmatch(r'([01][0-9]|2[0-3]):([0-5][0-9])', text)
    if not match:
        raise ValueError('盘后归档时间格式必须为 HH:MM（例如 16:00）')
    hour, minute = int(match.group(1)), int(match.group(2))
    hhmm = hour * 100 + minute
    if not (1530 <= hhmm <= 2359):
        raise ValueError('盘后归档时间必须设在 15:30–23:59 之间（避开交易时段及收盘刷盘窗口）')
    return f'{hour:02d}:{minute:02d}', hour, minute, hhmm


def normalize_config(raw):
    if not isinstance(raw, dict):
        raise ValueError('采集配置格式无效')
    data = dict(raw)
    storage_root = str(data.get('storage_root') or '').strip()
    if storage_root:
        root_path = Path(storage_root)
        if not root_path.is_absolute():
            raise ValueError('历史行情根目录必须使用绝对路径')
        resolved_root = root_path.resolve()
        data['storage_root'] = str(resolved_root)
        data['work'] = str(resolved_root / 'work')
        data['archive'] = str(resolved_root / 'history')
    elif data.get('work') and data.get('archive'):
        work_p, arch_p = Path(data['work']), Path(data['archive'])
        if work_p.parent == arch_p.parent and work_p.name == 'work' and arch_p.name == 'history':
            data['storage_root'] = str(work_p.parent)
    archive_hhmm, _, _, _ = parse_archive_time(str(data.get('archive_time') or DEFAULT_ARCHIVE_TIME))
    data['archive_time'] = archive_hhmm
    return data


def defaults(root, state_root):
    collection = state_root / 'collection'
    # 安装目录可以在 build 的任意子目录里。
    project = next((path for path in (root, *root.parents) if (path / 'scripts/qmt_build.py').is_file()), root)
    helper = project / 'build/wtpy/Lib/site-packages/wtpy/wrapper/x64/WtDtHelper.dll'
    contracts = project / 'build/contracts.json'
    return dict(pair=collection / 'pair', model='WT_QMT_COLLECTION', storage_root=collection,
                work=collection / 'work', archive=collection / 'history', archive_time=DEFAULT_ARCHIVE_TIME,
                adapters=project / 'build/qmt-adapters/runtime',
                data_helper=str(helper) if helper.is_file() else '',
                contracts=str(contracts) if contracts.is_file() else '')


def read_contracts(path):
    data = path.read_bytes()
    try:
        return json.loads(data)
    except UnicodeDecodeError:
        return json.loads(data.decode('gb18030'))


def stock_scope(contracts):
    return sorted(f'{code}.{suffix}' for suffix, market in EXCHANGE.items()
                  for code, row in contracts[market].items()
                  if row.get('product') in {'STK', 'ETF'} and STOCK_OR_ETF.fullmatch(f'{code}.{suffix}'))


def settings_from_dict(raw):
    cfg = normalize_config(raw)
    unknown = set(cfg) - FIELDS - OPTIONAL_FIELDS
    if unknown or not FIELDS <= set(cfg) or any(not isinstance(cfg[k], str) or not cfg[k] for k in FIELDS):
        raise ValueError('采集配置需要配对、模型、工作目录、正式归档及三个来源路径')
    archive_time, archive_hour, archive_minute, archive_proctime = parse_archive_time(
        cfg.get('archive_time', DEFAULT_ARCHIVE_TIME)
    )
    for key in FIELDS - {'model'}:
        item = Path(cfg[key])
        if not item.is_absolute():
            raise ValueError('采集配置使用绝对路径')
        cfg[key] = item.resolve()
    if cfg.get('storage_root'):
        cfg['storage_root'] = Path(cfg['storage_root']).resolve()
    cfg['archive_time'] = archive_time
    cfg['archive_hour'] = archive_hour
    cfg['archive_minute'] = archive_minute
    cfg['archive_proctime'] = archive_proctime
    verify_manifest(cfg['pair'])
    profile = _load(cfg['pair'] / 'proxy.json')['channel']['profile']
    scope = collection_symbols(profile)
    if scope is None:
        raise ValueError('请输入全推采集配对目录')
    for root in (cfg['archive'], cfg['pair'], cfg['work']):
        if sum(root.is_relative_to(cfg[key]) for key in ('archive', 'pair', 'work')) != 1:
            raise ValueError('配对、行情工作区和正式归档目录必须分开')
    cfg['symbols'] = scope
    calendars = profile['calendar_weekday_closures']
    if set(calendars['SH']) != set(calendars['SZ']):
        raise ValueError('沪深采集需使用同一份休市日历')
    cfg['holidays'] = calendars['SH']
    return cfg


def settings(path):
    return settings_from_dict(_load(path))


def prepare(cfg):
    """在已有独占采集锁内准备 QuoteFactory 的私有工作目录。"""
    native = ROOT / 'dist/QuoteFactory'
    common = ROOT / 'dist/common'
    job = cfg['work'] / 'quote-factory'
    (job / 'parsers').mkdir(parents=True, exist_ok=True)
    (job / 'capture-status').mkdir(exist_ok=True)
    staging = cfg['work'] / 'market'
    staging.mkdir(exist_ok=True)
    cfg['archive'].mkdir(parents=True, exist_ok=True)
    workspace = cfg['work'] / 'scope.json'
    scope = {'symbols': sorted(cfg['symbols'])}
    previous = _load(workspace)
    if previous and previous != scope:
        raise ValueError('该工作区已有不同的证券范围，请使用新工作区')
    _save(workspace, scope)
    # 只使用明确选择的原生依赖。原版示例中的 CTP 配置和广播端口不进入采集进程。
    runtime = cfg['adapters']
    parser = runtime / 'ParserQmtProxy.dll'
    if not parser.is_file() or not (runtime / 'QmtProxySdk.dll').is_file():
        raise ValueError('请选择 build/qmt-adapters/runtime 或包含 Parser 和 SDK 的运行目录')
    binaries = ('QuoteFactory.exe', 'WtDataStorage.dll')
    if any(not (runtime / name).is_file() for name in binaries):
        raise ValueError('全推采集需要同版本的 QuoteFactory 和 WT Writer。请使用 adapters --collection 构建')
    if not cfg['data_helper'].is_file():
        raise ValueError('请选择原版 WT 的 WtDtHelper.dll')
    contracts = read_contracts(cfg['contracts'])
    known = set(stock_scope(contracts))
    if not cfg['symbols'] <= known:
        raise ValueError('采集配对里的证券须全部出现在股票和 ETF 合约资料中')
    products = read_contracts(common / 'stk_comms.json')
    for symbol in cfg['symbols']:
        market = EXCHANGE[symbol[-2:]]
        contract = contracts[market][symbol[:6]]
        if contract['product'] == 'ETF' and 'ETF' not in products[market]:
            products[market]['ETF'] = dict(products[market]['STK'], precision=3, pricetick=0.001)
    for name in ('logcfgdt.yaml', 'statemonitor.yaml'):
        shutil.copy2(native / name, job / name)
    proctime = cfg.get('archive_proctime', 1600)
    monitor_file = job / 'statemonitor.yaml'
    monitor_bytes = monitor_file.read_bytes()
    pattern = rb'(^SD0930:[ \t]*\r?\n(?:[ \t]+[^\r\n]*\r?\n)*?[ \t]+proctime:[ \t]*)\d+'
    updated_bytes, count = re.subn(
        pattern, rb'\g<1>' + str(proctime).encode('ascii'), monitor_bytes, count=1, flags=re.MULTILINE
    )
    if count != 1:
        raise ValueError('statemonitor.yaml 缺少 SD0930 proctime 配置段')
    monitor_file.write_bytes(updated_bytes)
    for name in binaries:
        shutil.copy2(runtime / name, job / name)
    for dll in runtime.glob('*.dll'):
        if dll.name not in {'ParserQmtProxy.dll', 'TraderQmtProxy.dll', 'WtDataStorage.dll'}:
            shutil.copy2(dll, job / dll.name)
    shutil.copy2(parser, job / 'parsers' / parser.name)
    _save(job / 'contracts.json', contracts)
    _save(job / 'commodities.json', products)
    holidays = read_contracts(common / 'holidays.json')
    holidays['CHINA'] = sorted(set(holidays['CHINA']).union(map(str, cfg['holidays'])))
    _save(job / 'holidays.json', holidays)
    proxy = _load(cfg['pair'] / 'client.json')
    for name in ('ca_file', 'cert_file', 'key_file', 'client_id_file'):
        proxy[name] = str((cfg['pair'] / proxy[name]).resolve(strict=True))
    # Windows 下改过监听端口后，CA 和身份仍取原配对，客户端目标取本次有效地址。
    from manager.network import settings as network_settings
    from proxy.identity import address
    network = network_settings(cfg['pair'])
    proxy['endpoint'] = address(network['server'], network['port'])
    codes = ','.join(f'{EXCHANGE[code[-2:]]}.{code[:6]}' for code in sorted(cfg['symbols']))
    _save(job / 'dtcfg.json', dict(
        basefiles={'contract': 'contracts.json', 'commodity': 'commodities.json',
                   'session': str(common / 'sessions.json'), 'holiday': 'holidays.json',
                   'utf-8': True}, statemonitor='statemonitor.yaml',
        writer={
            'path': str(staging), 'module': 'WtDataStorage', 'async': True, 'groupsize': 1000,
            'disabletick': True, 'disablemin1': False, 'disablemin5': False, 'disableday': False},
        parsers=[dict(active=True, id='qmt-collection', module='ParserQmtProxy', code=codes, proxy=proxy,
                      capture_status_dir=str(job / 'capture-status'))]))
    return job


def _ensure_sdk_on_path(pair):
    sdk_dir = str(Path(pair) / 'sdk')
    if sdk_dir not in sys.path:
        sys.path.insert(0, sdk_dir)


def _publish(cfg, day, reconcile=False, *, refresh=False, should_stop=None):
    _ensure_sdk_on_path(cfg['pair'])
    from history.bars import HistorySource
    from proxy.collection_archive import Dsb, publish_day
    from sdk.python_client import Client
    # 采集与收盘共用同一个只读客户端地址和证书。
    job = cfg['work'] / 'quote-factory'
    status = job / 'capture-status' / f'{day}.log'
    entries = status.read_text(encoding='ascii').splitlines() if status.exists() else []
    reconcile = reconcile or not any(line.startswith('data ') for line in entries) or 'gap' in entries
    proxy = _load(job / 'dtcfg.json')['parsers'][0]['proxy']
    client_file = job / 'archive-client.json'
    _save(client_file, proxy)
    with closing(Client(client_file)) as sdk:
        return publish_day(Dsb(cfg['data_helper']), HistorySource(sdk), cfg['work'] / 'market',
                           cfg['archive'], day, cfg['symbols'],
                           reconcile=reconcile, refresh=refresh, should_stop=should_stop)


def pending_days(cfg, job, through):
    """收盘标记只记最近一天，同时从文件恢复上次退出前的待补日期。"""
    candidates = {through} if through else set()
    for file in (job / 'capture-status').glob('*.log'):
        if file.stem.isdecimal():
            candidates.add(int(file.stem))
    for file in cfg['archive'].glob('qmt-archive-*.json'):
        raw = file.stem.removeprefix('qmt-archive-')
        if raw.isdecimal():
            candidates.add(int(raw))
    return [day for day in sorted(candidates, reverse=True) if day <= through and
            _load(cfg['archive'] / f'qmt-archive-{day}.json').get('state') != 'published']


def _normalize_failures(raw_failures):
    if isinstance(raw_failures, dict):
        items = []
        for target, reason in sorted(raw_failures.items()):
            sym, _, period = str(target).partition('/')
            items.append({'symbol': sym, 'period': period, 'target': str(target), 'reason': str(reason)})
        return items
    if isinstance(raw_failures, list):
        items = []
        for item in raw_failures:
            if isinstance(item, dict):
                items.append(item)
            else:
                items.append({'symbol': str(item), 'reason': str(item)})
        return items
    return []


def list_archive_receipts(work_dir, archive_dir):
    work_path = Path(work_dir)
    archive_path = Path(archive_dir)
    capture_dir = work_path / 'quote-factory' / 'capture-status'
    receipts = []
    if archive_path.is_dir():
        files = sorted(archive_path.glob('qmt-archive-*.json'), reverse=True)
        for file in files:
            raw_day = file.stem.removeprefix('qmt-archive-')
            if not raw_day.isdecimal():
                continue
            data = _load(file)
            if not data:
                continue
            failures = _normalize_failures(data.get('failures'))
            symbols_count = data.get('symbol_count') or data.get('total_symbols')
            if symbols_count is None and isinstance(data.get('symbols'), list):
                symbols_count = len(data['symbols'])
            raw_state = data.get('state')
            receipts.append({
                'day': int(raw_day),
                'state': 'published' if raw_state == 'published' else 'pending',
                'symbol_count': symbols_count,
                'failure_count': len(failures),
                'failures': failures,
                'updated_at': data.get('updated_at') or data.get('published_at'),
                'path': str(file),
            })
    latest_capture = None
    if capture_dir.is_dir():
        logs = sorted((f for f in capture_dir.glob('*.log') if f.stem.isdecimal()), reverse=True)
        if logs:
            lines = logs[0].read_text(encoding='ascii', errors='replace').splitlines()
            latest_capture = {'day': int(logs[0].stem), 'entries': lines[-10:]}
    return {'receipts': receipts, 'latest_capture': latest_capture}


def retry_archive(cfg, *, day=None, reconcile=False, publisher=None):
    _ensure_sdk_on_path(cfg['pair'])
    job = cfg['work'] / 'quote-factory'
    pub = publisher or _publish
    if day is not None:
        days = [int(day)]
    else:
        from proxy.collection_archive import archived_through
        through = archived_through(cfg['work'] / 'market') if (cfg['work'] / 'market').exists() else 0
        if not through:
            receipt_days = [
                int(p.stem.removeprefix('qmt-archive-'))
                for p in cfg['archive'].glob('qmt-archive-*.json')
                if p.stem.removeprefix('qmt-archive-').isdecimal()
            ]
            through = max(receipt_days, default=0)
        days = pending_days(cfg, job, through) if through else []
    results = []
    for item_day in days:
        receipt = pub(cfg, item_day, reconcile=reconcile) if publisher else pub(cfg, item_day, reconcile, refresh=reconcile)
        results.append(receipt)
    return {'days': days, 'results': results}


def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _stop_quotefactory_child(child):
    if child.poll() is not None:
        return
    if os.name == 'nt':
        try:
            child.send_signal(signal.CTRL_BREAK_EVENT)
            child.wait(timeout=10)
            return
        except Exception:
            pass
    child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=5)


def run(cfg):
    """独立控制台中运行 QuoteFactory，按 Writer 收盘标记触发归档。"""
    if os.name != 'nt':
        raise RuntimeError('原版 QuoteFactory Windows 发行需要在 QMT 所在机器运行')
    cfg['work'].mkdir(parents=True, exist_ok=True)
    with _lease(cfg['work'] / 'collection.lock') as acquired:
        if not acquired:
            raise RuntimeError('该工作目录已经在采集')
        job = prepare(cfg)
        from history.bars import SHANGHAI
        from proxy.collection_archive import archived_through
        stop_marker = job / 'quotefactory.stop'
        status_file = job / 'quotefactory.status.json'
        stop_marker.unlink(missing_ok=True)
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0
        child = subprocess.Popen(
            [str(job / 'QuoteFactory.exe'), '-c', 'dtcfg.json'], cwd=job, creationflags=flags
        )
        _save(status_file, {
            'pid': child.pid,
            'runner_pid': os.getpid(),
            'state': 'running',
            'archive_time': cfg.get('archive_time', DEFAULT_ARCHIVE_TIME),
        })
        archive_hour = cfg.get('archive_hour', 16)
        archive_minute = cfg.get('archive_minute', 0)
        next_check = 0.0
        try:
            while child.poll() is None:
                if stop_marker.is_file():
                    _stop_quotefactory_child(child)
                    break
                now = datetime.now(SHANGHAI)
                after_close = (now.hour, now.minute) >= (archive_hour, archive_minute)
                if (after_close or now.hour < 9 or now.weekday() >= 5) and time.monotonic() >= next_check:
                    next_check = time.monotonic() + 30
                    try:
                        through = archived_through(cfg['work'] / 'market')
                        for day in pending_days(cfg, job, through):
                            if stop_marker.is_file():
                                break
                            receipt = _publish(cfg, day, should_stop=stop_marker.is_file)
                            print(f'{day} 收盘归档 {receipt["state"]}，待补 {len(receipt["failures"])} 项', flush=True)
                            next_check = time.monotonic() + 300
                    except (OSError, ValueError, RuntimeError, MarkerError) as error:
                        print(f'收盘任务等待重试：{type(error).__name__}', flush=True)
                time.sleep(0.5)
            return child.returncode if child.returncode is not None else 0
        finally:
            _save(status_file, {'pid': None, 'runner_pid': None, 'state': 'stopped'})
            stop_marker.unlink(missing_ok=True)
            _stop_quotefactory_child(child)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action', choices=('run', 'publish', 'start-proxy', 'stop-proxy'))
    cli.add_argument('--settings', required=True, type=Path)
    cli.add_argument('--day', type=int, help='需要补数的交易日 YYYYMMDD')
    cli.add_argument('--reconcile', action='store_true', help='对本日所有标的用来源全日重新核对')
    args = cli.parse_args()
    cfg = settings(args.settings)
    sys.path.insert(0, str(cfg['pair'] / 'sdk'))
    if args.action == 'run':
        return run(cfg)
    if args.action == 'publish':
        if args.day is None:
            cli.error('publish 需要 --day')
        result = _publish(cfg, args.day, args.reconcile, refresh=args.reconcile)
        print(json.dumps(result, ensure_ascii=False))
        return int(result['state'] != 'published')
    runtime = ProxyRuntime(cfg['pair'])
    print(json.dumps((runtime.start if args.action == 'start-proxy' else runtime.stop)(), ensure_ascii=False))
