"""在线示例共用的 WT 启动配置，私有连接参数相对于部署文件解析。"""
from argparse import ArgumentParser
from contextlib import ExitStack, closing
from datetime import datetime, timedelta
import ctypes
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

import yaml

DEMOS = Path(__file__).resolve().parent
COMMON = DEMOS / 'common'
sys.path.insert(0, str(DEMOS.parent))
from market_data import SHANGHAI, cta_session_file, local_days, market_config, online_bars
from online_runtime import Heartbeat, Launch, cta_filters


def run(folder, *, runtime_assets=None, read_only=False):
    assets = runtime_assets or folder
    parser = ArgumentParser()
    parser.add_argument('--settings', type=Path, required=True)
    parser.add_argument('--deployment', type=Path, default=folder/'online.local.json')
    args = parser.parse_args()
    deployment = args.deployment.resolve(strict=True)
    values = json.loads(args.settings.read_bytes())
    launch = Launch(folder, deployment, values, Path(sys.argv[0]).resolve())
    cfg, manifest = launch.cfg, launch.manifest
    cta = manifest['engine'] == 'cta'
    market = market_config(manifest, 'online', cfg, launch.shared, shared_calendar=True)
    sessions = cta_session_file(launch.shared, required=True)
    if cta:
        history_days = cfg.get('history_days', 30)
        if type(history_days) is not int or not 1 <= history_days <= 3660:
            raise ValueError('须指定有效的预热天数')
        # WT 的休市表没有覆盖范围，主周期首次预热前先核对观衡日历。
        today = datetime.now(SHANGHAI).date()
        local_days(market['calendar'], today - timedelta(days=history_days), today)
    writable = launch.enabled
    if read_only and writable:
        raise ValueError('此示例只用于观察，请关闭在线交易执行')

    launch.check_native()
    locate = launch.locate

    contracts = locate('contracts') if 'contracts' in cfg else COMMON/'qmt_contracts.json'
    commodities = locate('commodities') if 'commodities' in cfg else COMMON/'qmt_commodities.json'
    members = [values, *values.get('members', [])]
    lots = set()
    catalogue = json.loads(contracts.read_text(encoding='utf-8'))
    products = json.loads(commodities.read_text(encoding='utf-8'))
    for member in members:
        code, = member['instruments']
        exchange, product, symbol = code.split('.')
        if (exchange not in ('SSE', 'SZSE') or product not in ('STK', 'ETF')
                or catalogue.get(exchange, {}).get(symbol, {}).get('product') != product):
            raise ValueError(f'{code} 不在本机股票或 ETF 合约资料内')
        lot = products[exchange][product]['minlots']
        if type(lot) is not int or lot <= 0:
            raise ValueError('品种资料的 minlots 需要为正整数')
        lots.add(lot)
    if len(lots) != 1:
        raise ValueError('同组使用同一执行器，最小交易单位必须一致')
    lot, = lots

    # 策略命令与 WT 持仓按运行身份隔离，行情从共享目录读取。
    private = launch.runtime_dir
    private.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        heartbeat = Heartbeat(launch, private/'commands.sqlite', keep_market_on_day_change=cta)
        stack.push(heartbeat.exit_after_cleanup)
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

        sys.path.insert(0, str(locate('stubs')))
        from sdk.python_client import Client

        normalized = private/'client.json'
        normalized.write_text(json.dumps(launch.proxy), encoding='utf-8')
        client = stack.enter_context(closing(Client(normalized)))
        launch.check(client)
        launch.claim_account(stack)
        channel = batch = None
        if launch.allocation:
            from paper_allocation import PaperChannel, DualBatch
            seeds = dict(launch.allocation)
            if not writable or len(seeds) != len(members) or lot != 100:
                raise ValueError("分账要求本地仿真写入和百股申报单位")
            channel = stack.enter_context(closing(PaperChannel(launch, client, seeds)))
            batch = DualBatch(channel, list(seeds), values["instruments"][0], heartbeat)
        generated = launch.bind_generated()
        stack.enter_context(heartbeat)
        os.chdir(private)
        # 原版 Porter 会在日志配置前拼接工作目录。
        shutil.copy2(COMMON/'logcfg.yaml', 'logcfg.yaml')
        for key, sub in [('parser_library','parsers'), ('trader_library','traders')]:
            library = locate(key)
            Path(sub).mkdir(exist_ok=True)
            shutil.copy2(library, Path(sub)/library.name)
        config = yaml.safe_load((assets/'config.yaml').read_text(encoding='utf-8'))
        config['basefiles'] = dict(commodity=str(commodities), contract=str(contracts),
                                   session=str(sessions))
        config['bspolicy'] = str(assets/'actpolicy.yaml')
        config['data']['store'].update(path=str(market['storage_root']/'work/market'),
                                       his_path=str(market['storage_root']/'history/his'))
        config['parsers'][0]['proxy'] = launch.proxy
        config['traders'][0].update(launch.trader())
        if cta:
            config['traders'][0]['keep_market_on_day_change'] = True
            if any(m['parameters'].get('isForStk') is not True for m in members):
                raise ValueError('在线 CTA 股票和 ETF 需要启用 isForStk')
            executors = yaml.safe_load((assets/'executers.yaml').read_text(encoding='utf-8'))['executers']
            executors[0]['policy']['default']['lots'] = lot
            config['executers'] = executors if writable and not batch else []
            if batch:
                config['traders'] = []
        if cta:
            config['env']['filters'] = cta_filters(private)
        config['env']['product']['rollover'] = True
        native = private/'wt.json'
        engine = WtEngine(EngineType.ET_CTA if cta else EngineType.ET_HFT,
                          logCfg='logcfg.yaml', genDir=str(generated))
        from history.bars import HistorySource
        from history.wtpy_loader import QmtHistoryLoader, prepare_live_history
        loader = QmtHistoryLoader(HistorySource(client), as_of=lambda: datetime.now(SHANGHAI), calendar=market['calendar'])
        prepare_live_history(engine, config, market['calendar'], locate('parser_library').parent)
        engine.set_extended_data_loader(loader)
        native.write_text(json.dumps(config), encoding='ascii')
        engine.init(str(COMMON), str(native))
        if cta:
            for index, member in enumerate(members):
                strategy = create_strategy(member, lot=lot)
                if batch:
                    strategy.allocation = batch
                    strategy.member_id = batch.names[index]
                strategy.history = lambda ctx, code, period, count: online_bars(
                    market, ctx, code, period, count, history_days)
                strategy.heartbeat = heartbeat
                strategy.observe_only = not writable
                engine.add_cta_strategy(strategy)

        def bind_hft_strategies():
            # WT resolves the Trader when it creates each HFT context.
            for member in members:
                strategy = create_strategy(member, stock_lot=lot, observe_only=not writable)
                strategy.heartbeat = heartbeat
                engine.add_hft_strategy(strategy, trader='qmt')

        heartbeat.run(client, engine, private/'traders'/locate('trader_library').name,
                      before_run=None if cta else bind_hft_strategies, channel=channel)
