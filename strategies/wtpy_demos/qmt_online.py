"""两个在线示例共用的 WT 启动配置，私有连接参数相对于部署文件解析。"""
from argparse import ArgumentParser
from contextlib import ExitStack, closing
import ctypes
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import sys

import yaml

DEMOS = Path(__file__).resolve().parent
COMMON = DEMOS / 'common'
sys.path.insert(0, str(DEMOS.parent))
from market_data import market_config, online_bars
from online_runtime import Heartbeat, Launch


def run(folder):
    parser = ArgumentParser()
    parser.add_argument('--settings', type=Path, required=True)
    parser.add_argument('--deployment', type=Path, default=folder/'online.local.json')
    args = parser.parse_args()
    deployment = args.deployment.resolve(strict=True)
    values = json.loads(args.settings.read_bytes())
    launch = Launch(folder, deployment, values, Path(sys.argv[0]).resolve())
    cfg, manifest = launch.cfg, launch.manifest
    market = market_config(manifest, 'online', cfg, launch.shared)
    writable = launch.enabled

    def locate(key):
        return (deployment.parent/cfg[key]).resolve(strict=True)

    contracts = locate('contracts') if 'contracts' in cfg else COMMON/'qmt_contracts.json'
    commodities = locate('commodities') if 'commodities' in cfg else COMMON/'qmt_commodities.json'
    code, = values['instruments']
    parts = code.split('.')
    if len(parts) != 3 or parts[0] not in ('SSE','SZSE') or parts[1] not in ('STK','ETF'):
        raise ValueError('在线标的请填写沪深股票或 ETF 的 WT 代码')
    exchange, product, symbol = parts
    contract = json.loads(contracts.read_text(encoding='utf-8')).get(exchange, {}).get(symbol, {})
    if contract.get('product') != product:
        raise ValueError(f'{code} 不在本机合约资料内')
    lot = json.loads(commodities.read_text(encoding='utf-8'))[exchange][product]['minlots']
    if type(lot) is not int or lot <= 0:
        raise ValueError('品种资料的 minlots 需要为正整数')

    # 同一部署下 CTA 和 HFT 的命令、WT 持仓及存储分开，换账户也使用独立目录。
    private = folder/'.online'/launch.recovery_id
    private.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        owner = stack.enter_context(closing(sqlite3.connect(private.parent/'owner.sqlite', timeout=0)))
        owner.execute('BEGIN IMMEDIATE')
        sdk_lib = locate('sdk_library')
        if os.name == 'nt':
            stack.enter_context(os.add_dll_directory(str(sdk_lib.parent)))
            if cfg.get('dependency_dir'):
                stack.enter_context(os.add_dll_directory(str(locate('dependency_dir'))))
        sdk_handle = ctypes.CDLL(str(sdk_lib))
        from wtpy import EngineType, WtEngine
        from strategy import create_strategy

        sys.path[:0] = [str(DEMOS.parents[1]/'src/QmtAdapters'), str(locate('stubs'))]
        from sdk.python_client import Client

        normalized = private/'client.json'
        normalized.write_text(json.dumps(launch.proxy), encoding='utf-8')
        client = stack.enter_context(closing(Client(normalized)))
        launch.check(client)
        generated = launch.bind_generated(folder)
        heartbeat = stack.enter_context(Heartbeat(launch, private/'commands.sqlite'))
        os.chdir(private)
        # 原版 Porter 会在日志配置前拼接工作目录。
        shutil.copy2(COMMON/'logcfg.yaml', 'logcfg.yaml')
        for key, sub in [('parser_library','parsers'), ('trader_library','traders')]:
            library = locate(key)
            Path(sub).mkdir(exist_ok=True)
            shutil.copy2(library, Path(sub)/library.name)
        config = yaml.safe_load((folder/'config.yaml').read_text(encoding='utf-8'))
        config['basefiles'] = dict(commodity=str(commodities), contract=str(contracts),
                                   session=str(COMMON/'sessions.json'), holiday=str(locate('holidays')))
        config['bspolicy'] = str(folder/'actpolicy.yaml')
        store = config['data']['store']
        if market['mode'] == 'qmt_proxy':
            store['path'] = str(private/'realtime'/launch.run_id)
        else:
            store.update(path=str(market['storage_root']/'work/market'),
                         his_path=str(market['storage_root']/'history/his'))
        config['parsers'][0]['proxy'] = launch.proxy
        config['traders'][0].update(launch.trader(private))
        cta = manifest['engine'] == 'cta'
        if cta:
            if values['parameters'].get('isForStk') is not True:
                raise ValueError('在线 CTA 股票和 ETF 需要启用 isForStk')
            executors = yaml.safe_load((folder/'executers.yaml').read_text(encoding='utf-8'))['executers']
            executors[0]['policy']['default']['lots'] = lot
            config['executers'] = executors if writable else []
        native = private/'wt.json'
        native.write_text(json.dumps(config), encoding='ascii')
        engine = WtEngine(EngineType.ET_CTA if cta else EngineType.ET_HFT,
                          logCfg='logcfg.yaml', genDir=str(generated))
        engine.init(str(COMMON), str(native))
        if cta:
            from history.bars import HistorySource, SHANGHAI
            from history.wtpy_loader import QmtHistoryLoader

            source = HistorySource(client)
            clock = lambda: datetime.now(SHANGHAI)
            history_days = cfg.get('history_days', 30)
            if type(history_days) is not int or not 1 <= history_days <= 3660:
                raise ValueError('须指定有效的预热天数')

            class OnlineLoader(QmtHistoryLoader):
                def _load_series(self, *args, **kwargs):
                    self.end = clock()
                    self.start = self.end - timedelta(days=history_days)
                    return super()._load_series(*args, **kwargs)

            if market['mode'] != 'wt_local':
                loader = OnlineLoader(source, clock(), clock(), as_of=clock)
                engine.set_extended_data_loader(loader)
            strategy = create_strategy(values, lot=lot)
            strategy.history = lambda ctx, code, period, count: online_bars(
                market, source, ctx, code, period, count, history_days)
            strategy.heartbeat = heartbeat
            strategy.observe_only = not writable
            engine.add_cta_strategy(strategy)
        else:
            strategy = create_strategy(values, stock_lot=lot, observe_only=not writable)
            strategy.heartbeat = heartbeat
            engine.add_hft_strategy(strategy, trader='qmt')
        engine.commitConfig()
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        heartbeat.run(client, engine)
