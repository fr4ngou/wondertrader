"""八 ETF 在线 CTA 启动器，账户及端点来自本机私有配置。"""
from argparse import ArgumentParser
from contextlib import ExitStack, closing
import ctypes
from datetime import datetime, time, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import sys
from threading import Event

from launch_settings import HERE, effective_settings


class Journal:
    def __init__(self, db):
        self.db = db
        db.execute('CREATE TABLE IF NOT EXISTS state (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')

    def read(self, key='plan'):
        row = self.db.execute('SELECT payload FROM state WHERE id=?', (key,)).fetchone()
        return json.loads(row[0]) if row else {}

    def save(self, value, key='plan'):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO state VALUES (?,?)', (key, json.dumps(value)))


def run(deployment, settings):
    cfg = json.loads(deployment.read_bytes())
    home = deployment.resolve().parent

    def locate(key):
        return (home/cfg[key]).resolve(strict=True)

    # Windows 会按名称复用已加载的 DLL。先解析本次部署的原生依赖，再导入 wtpy 和 gRPC。
    with ExitStack() as libraries:
        sdk_library = locate('sdk_library')
        if sys.platform == 'win32':
            libraries.enter_context(os.add_dll_directory(str(sdk_library.parent)))
            if cfg.get('dependency_dir'):
                libraries.enter_context(os.add_dll_directory(str(locate('dependency_dir'))))
        sdk_handle = ctypes.CDLL(str(sdk_library))
        return run_engine(cfg, home, locate, settings)


def run_engine(cfg, home, locate, settings):
    from wtpy import EngineType, WtEngine
    from online import Online, SHANGHAI, check_recovery
    from online_account import Account
    sys.path[:0] = [str(HERE.parents[1]/'src/QmtAdapters'), str(locate('stubs'))]
    from sdk.python_client import Client
    from history.bars import HistorySource
    from history.wtpy_loader import QmtHistoryLoader
    private = home/'.online'
    private.mkdir(exist_ok=True)
    demo = HERE.parent/'wtpy_demos'
    proxy_file = locate('client')
    proxy = json.loads(proxy_file.read_bytes())
    for key in ('ca_file','cert_file','key_file','client_id_file'):
        proxy[key] = str((proxy_file.parent/proxy[key]).resolve(strict=True))
    if not cfg.get('binding_id') or not cfg.get('source_id'):
        raise ValueError('需要本机配对的账户绑定与来源标识')
    with ExitStack() as stack:
        lock = stack.enter_context(closing(sqlite3.connect(private/'owner.sqlite', timeout=0)))
        lock.execute('BEGIN IMMEDIATE')
        db = stack.enter_context(closing(sqlite3.connect(private/'state.sqlite', check_same_thread=False)))
        journal = Journal(db)
        identity = dict(binding=cfg['binding_id'], source=cfg['source_id'],
                        ca=sha256(Path(proxy['ca_file']).read_bytes()).hexdigest())
        if journal.read('identity') not in ({}, identity):
            raise ValueError('已有 WT 状态属于其他配对或账户，请使用独立运行目录')
        journal.save(identity, 'identity')
        client = private/'client.json'
        client.write_text(json.dumps(proxy), encoding='utf8')
        sdk = stack.enter_context(closing(Client(client)))
        source = HistorySource(sdk)
        account = Account(sdk, cfg['binding_id'], cfg['source_id'], 30)
        clock = lambda: datetime.now(SHANGHAI)
        check_recovery(home, journal.read(), account.snapshot(int(clock().strftime('%Y%m%d'))))
        os.chdir(private)
        for key, sub in [('parser_library', 'parsers'), ('trader_library','traders')]:
            lib = locate(key)
            Path(sub).mkdir(exist_ok=True)
            shutil.copy2(lib, Path(sub)/lib.name)
        base = HERE/'basefiles'
        files = dict(session=str(base/'sessions.json'), commodity=str(base/'commodities.json'),
                     contract=str(base/'contracts.json'), holiday=str(locate('holidays')))
        executor = dict(id='exec', active=True, local=True, scale=1, trader='qmt',
                        policy=dict(default=dict(name='WtExeFact.WtMinImpactExeUnit', offset=0, expire=5,
                                         pricemode=1, span=500, byrate=False, lots=100, rate=0)))
        writable = cfg.get('enable_execution', False)
        if type(writable) is not bool:
            raise ValueError('enable_execution 必须为布尔值')
        store = dict(module='WtDataStorage', path=str(private/'storage'))
        if cfg.get('market_data_root'):
            store['path'] = str(locate('market_data_root'))
        if cfg.get('market_history_root'):
            store['his_path'] = str(locate('market_history_root') / 'his')
        native = dict(basefiles=files, env=dict(name='cta',mode='product',product=dict(session='SD0930')),
                      data=dict(store=store),
                      bspolicy=str(demo/'cta/actpolicy.yaml'),
                      parsers=[dict(active=True,id='qmt',module='ParserQmtProxy',proxy=proxy)],
                      traders=[dict(active=True,id='qmt',module='TraderQmtProxy',proxy=proxy,
                               binding_id=cfg['binding_id'],state_db=str(private/'commands.sqlite'),writes_enabled=writable)],
                      executers=[executor] if writable else [])
        config = private/'wt.json'
        config.write_text(json.dumps(native), encoding='ascii')
        shutil.copy2(HERE.parents[1]/'dist/WtRunnerCta/logcfg.yaml', private/'logcfg.yaml')
        engine = WtEngine(EngineType.ET_CTA, logCfg='logcfg.yaml', genDir=str(home/'generated'))
        engine.init(str(base), str(config))

        class EtfLoader(QmtHistoryLoader):
            def _load_series(self, code, source_code, period, feeder, **kwargs):
                day = clock().date()
                self.start = datetime.combine(day-timedelta(days=365 if period=='d1' else 1), time.min, SHANGHAI)
                self.end = datetime.combine(day+timedelta(days=1), time.min, SHANGHAI)
                if code.endswith('-'):
                    source_code, kwargs['adjustment'] = code[:-1], 'front_ratio'
                return super()._load_series(code, source_code, period, feeder, **kwargs)

        loader = EtfLoader(source, clock(), clock(), as_of=clock)
        strategy = Online(settings['parameters'], account, source, journal, clock)
        strategy.execution_enabled = writable
        engine.set_extended_data_loader(loader)
        engine.add_cta_strategy(strategy)
        engine.commitConfig()
        # WT 在 run 时恢复旧目标。提交配置后再用最新券商快照核验一次。
        check_recovery(home, journal.read(), account.snapshot(int(clock().strftime('%Y%m%d'))))
        engine.run(True)
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        Event().wait()


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--settings', type=Path)
    parser.add_argument('--deployment', type=Path, default=HERE/'online.local.json')
    args = parser.parse_args()
    run(args.deployment.resolve(strict=True), effective_settings(args.settings))
