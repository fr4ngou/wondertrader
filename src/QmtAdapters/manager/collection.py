"""配置第二套只读配对，组装原生采集进程及其收盘任务。"""
import argparse
from configparser import Error as MarkerError
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from manager.runtime import ProxyRuntime, _lease, _load, _save
from manager.setup import ROOT
from proxy.collection_profile import STOCK_OR_ETF, collection_symbols
from proxy.manifest import verify_manifest


EXCHANGE = {'SH': 'SSE', 'SZ': 'SZSE'}
FIELDS = {'pair', 'model', 'work', 'archive', 'adapters', 'data_helper', 'contracts'}


def defaults(root, state_root):
    collection = state_root / 'collection'
    # 安装目录可以在 build 的任意子目录里。
    project = next((path for path in (root, *root.parents) if (path / 'scripts/qmt_build.py').is_file()), root)
    return dict(pair=collection / 'pair', model='WT_QMT_COLLECTION', work=collection / 'work',
                archive=collection / 'history', adapters=project / 'build/qmt-adapters/runtime',
                data_helper='', contracts='')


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


def settings(path):
    cfg = _load(path)
    if set(cfg) != FIELDS or any(not isinstance(value, str) or not value for value in cfg.values()):
        raise ValueError('采集配置需要配对、模型、工作目录、正式归档及三个来源路径')
    for key in FIELDS - {'model'}:
        item = Path(cfg[key])
        if not item.is_absolute():
            raise ValueError('采集配置使用绝对路径')
        cfg[key] = item.resolve()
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


def _publish(cfg, day, reconcile=False, *, refresh=False):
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
                           cfg['archive'], day, cfg['symbols'], reconcile=reconcile, refresh=refresh)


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
        child = subprocess.Popen([str(job / 'QuoteFactory.exe'), '-c', 'dtcfg.json'], cwd=job)
        next_check = 0.0
        try:
            while child.poll() is None:
                now = datetime.now(SHANGHAI)
                if (now.hour >= 16 or now.hour < 9 or now.weekday() >= 5) and time.monotonic() >= next_check:
                    next_check = time.monotonic() + 30
                    try:
                        through = archived_through(cfg['work'] / 'market')
                        for day in pending_days(cfg, job, through):
                            receipt = _publish(cfg, day)
                            print(f'{day} 收盘归档 {receipt["state"]}，待补 {len(receipt["failures"])} 项', flush=True)
                            next_check = time.monotonic() + 300
                    except (OSError, ValueError, RuntimeError, MarkerError) as error:
                        print(f'收盘任务等待重试：{type(error).__name__}', flush=True)
                time.sleep(5)
            return child.returncode
        finally:
            # Windows 控制台关闭会通知原生程序刷盘。异常退出路径也必须回收子进程。
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=10)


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
