"""两个在线示例共用的 WT 启动配置，私有连接参数相对于部署文件解析。"""
from argparse import ArgumentParser
from contextlib import ExitStack, closing
import ctypes
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import sys
from threading import Event

import yaml

DEMOS = Path(__file__).resolve().parent
COMMON = DEMOS / 'common'


def run(folder):
    parser = ArgumentParser()
    parser.add_argument('--settings', type=Path)
    parser.add_argument('--deployment', type=Path, default=folder/'online.local.json')
    args = parser.parse_args()
    deployment = args.deployment.resolve(strict=True)
    cfg = json.loads(deployment.read_bytes())
    manifest = json.loads((folder/'strategy.json').read_bytes())
    values = json.loads(args.settings.read_bytes()) if args.settings else {
        'instruments': manifest['online'].get('instruments', manifest['instruments']),
        'parameters': {k: v['default'] for k, v in manifest['parameters'].items()},
    }

    def locate(key):
        return (deployment.parent/cfg[key]).resolve(strict=True)

    client_file = locate('client')
    proxy = json.loads(client_file.read_bytes())
    for key in ('ca_file', 'cert_file', 'key_file', 'client_id_file'):
        proxy[key] = str((client_file.parent/proxy[key]).resolve(strict=True))
    binding = cfg['binding_id']
    writable = cfg.get('enable_execution', False)
    if not isinstance(binding, str) or not binding.strip() or type(writable) is not bool:
        raise ValueError('请核对 binding_id 和 enable_execution')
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
    ca = Path(proxy['ca_file']).read_bytes()
    identity = hashlib.sha256(ca + b'\0' + binding.encode() + b'\0' +
                              Path(proxy['client_id_file']).read_bytes()).hexdigest()
    private = folder/'.online'/identity
    private.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        owner = stack.enter_context(closing(sqlite3.connect(private.parent/'owner.sqlite', timeout=0)))
        owner.execute('BEGIN IMMEDIATE')
        # WtMonSvr 从策略目录的 generated 读取结果，WT 也从这里恢复目标仓位。
        generated = folder/'generated'
        generated.mkdir(exist_ok=True)
        marker = generated/'qmt-identity'
        if marker.exists():
            if marker.read_text(encoding='ascii') != identity:
                raise ValueError('generated 属于其他账户，请先归档该目录')
        elif any(generated.iterdir()):
            raise ValueError('请先归档原交易通道的 generated 目录，再启动 QMT 示例')
        else:
            marker.write_text(identity, encoding='ascii')
        sdk_lib = locate('sdk_library')
        if os.name == 'nt':
            stack.enter_context(os.add_dll_directory(str(sdk_lib.parent)))
            if cfg.get('dependency_dir'):
                stack.enter_context(os.add_dll_directory(str(locate('dependency_dir'))))
        sdk_handle = ctypes.CDLL(str(sdk_lib))
        from wtpy import EngineType, WtEngine
        from strategy import create_strategy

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
        if cfg.get('market_data_root'):
            store['path'] = str(locate('market_data_root'))
        if cfg.get('market_history_root'):
            store['his_path'] = str(locate('market_history_root') / 'his')
        config['parsers'][0]['proxy'] = proxy
        config['traders'][0].update(proxy=proxy, binding_id=binding, state_db=str(private/'commands.sqlite'),
                                    writes_enabled=writable)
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
            sys.path[:0] = [str(DEMOS.parents[1]/'src/QmtAdapters'), str(locate('stubs'))]
            from history.bars import HistorySource, SHANGHAI
            from history.wtpy_loader import QmtHistoryLoader
            from sdk.python_client import Client

            normalized = private/'client.json'
            normalized.write_text(json.dumps(proxy), encoding='utf-8')
            client = stack.enter_context(closing(Client(normalized)))
            clock = lambda: datetime.now(SHANGHAI)
            # 每次 WT 请求时移动窗口，长期运行跨周、跨交易日仍可预热。
            class OnlineLoader(QmtHistoryLoader):
                def _load_series(self, *args, **kwargs):
                    self.end = clock()
                    self.start = self.end - timedelta(days=cfg.get('history_days', 30))
                    return super()._load_series(*args, **kwargs)

            loader = OnlineLoader(HistorySource(client), clock(), clock(), as_of=clock)
            engine.set_extended_data_loader(loader)
            engine.add_cta_strategy(create_strategy(values, lot=lot))
        else:
            engine.add_hft_strategy(create_strategy(values, stock_lot=lot, observe_only=not writable), trader='qmt')
        engine.commitConfig()
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        engine.run(True)
        Event().wait()
