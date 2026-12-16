"""八 ETF 在线 CTA 启动器，账户及端点来自本机私有配置。"""
from argparse import ArgumentParser
from contextlib import ExitStack, closing
import ctypes
from datetime import datetime, time, timedelta
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

if sys.platform == 'win32':
    # online_runtime 导入 hashlib 会先加载 Python 的 libcrypto。让同版本的
    # libssl 一起加载，避免 Windows 将其与 SDK 目录中另一版本的 libssl 混用。
    import ssl  # noqa: F401

from launch_settings import HERE, effective_settings, native_config

sys.path.insert(0, str(HERE.parent))
from online_runtime import Heartbeat, Launch, cta_filters
from market_data import market_config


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
    launch = Launch(HERE, deployment, settings, Path(__file__).resolve())
    cfg = launch.cfg
    market = market_config(launch.manifest, 'online', cfg, launch.shared)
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
        return run_engine(launch, locate, settings, market)


def run_engine(launch, locate, settings, market):
    cfg = launch.cfg
    from wtpy import EngineType, WtEngine
    from online import Online, SHANGHAI
    from online_account import Account
    from online_guard import ExecutionGuard, check_recovery
    sys.path[:0] = [str(HERE.parents[1]/'src/QmtAdapters'), str(locate('stubs'))]
    from sdk.python_client import Client
    from history.bars import day_number
    from native_history import FactorHistoryLoader, FactorInput, RawDaily, factor_archive, saved_calendar
    private = launch.runtime_dir
    private.mkdir(parents=True, exist_ok=True)
    demo = HERE.parent/'wtpy_demos'
    proxy = launch.proxy
    if not cfg.get('binding_id') or not cfg.get('source_id'):
        raise ValueError('需要本机配对的账户绑定与来源标识')
    with ExitStack() as stack:
        heartbeat = Heartbeat(launch, private/'commands.sqlite')
        stack.push(heartbeat.exit_after_cleanup)
        lock = stack.enter_context(closing(sqlite3.connect(private.parent/'owner.sqlite', timeout=0)))
        lock.execute('BEGIN IMMEDIATE')
        client = private/'client.json'
        client.write_text(json.dumps(proxy), encoding='utf8')
        sdk = stack.enter_context(closing(Client(client)))
        launch.check(sdk)
        launch.claim_account(stack)
        generated = launch.bind_generated()
        db = stack.enter_context(closing(sqlite3.connect(private/'state.sqlite', check_same_thread=False)))
        stack.enter_context(heartbeat)
        from runtime_paths import ledger_identity
        journal = Journal(db)
        identity = dict(**(ledger_identity(launch.expected) if launch.allocation else launch.expected),
                        recovery_id=launch.recovery_id)
        saved = journal.read('identity')
        if saved != identity and (saved or journal.read() or (private/'commands.sqlite').exists()):
            raise ValueError('已有 WT 状态属于其他配对、路由或账本，请使用独立运行目录')
        journal.save(identity, 'identity')
        account = Account(sdk, launch, 30)
        clock = lambda: datetime.now(SHANGHAI)
        storage = market['storage_root']
        archive = factor_archive(storage)
        days, first_day = saved_calendar(market['calendar_file'])

        def calendar(first, last):
            return days(max(first_day, first), last)

        today = clock().date()
        sessions = calendar(today - timedelta(days=30), today)
        if not sessions:
            raise ValueError('本地交易日历缺少近期交易日')
        factors = FactorInput(archive, launch.manifest['instruments'], day_number(sessions[-1]))
        source = RawDaily(storage/'history', calendar)

        def verify_positions():
            check_recovery(private, journal.read(), account.snapshot(int(clock().strftime('%Y%m%d'))))

        channel = None
        if launch.allocation:
            from paper_allocation import PaperChannel
            channel = stack.enter_context(closing(PaperChannel(launch, sdk, dict(launch.allocation))))
        else:
            verify_positions()
        os.chdir(private)
        # WT 以当前工作目录解析相对路径。避免将中文运行目录传进原生文件接口。
        wt_dir = Path('.') if sys.platform == 'win32' and not str(private).isascii() else private
        for key, sub in [('parser_library', 'parsers'), ('trader_library','traders')]:
            lib = locate(key)
            Path(sub).mkdir(exist_ok=True)
            shutil.copy2(lib, Path(sub)/lib.name)
        base = native_config(HERE/'basefiles', wt_dir)
        files = dict(session=str(base/'sessions.json'), commodity=str(base/'commodities.json'),
                     contract=str(base/'contracts.json'), holiday=str(native_config(locate('holidays'), wt_dir)))
        executor = dict(id='exec', active=True, local=True, scale=1, trader='qmt',
                        policy=dict(default=dict(name='WtExeFact.WtMinImpactExeUnit', offset=0, expire=5,
                                         pricemode=1, span=500, byrate=False, lots=100, rate=0)))
        writable = launch.enabled
        store = dict(module='WtDataStorage', path=str(storage/'work/market'),
                     his_path=str(storage/'history/his'), adjfactor=factors.write(wt_dir/'adjfactors.json'))
        native = dict(basefiles=files, env=dict(name='cta', mode='product', filters=cta_filters(private), product=dict(session='SD0930')),
                      data=dict(store=store),
                      bspolicy=str(native_config(demo/'cta/actpolicy.yaml', wt_dir)),
                      parsers=[dict(active=True,id='qmt',module='ParserQmtProxy',proxy=proxy)],
                      traders=[dict(active=True,id='qmt',module='TraderQmtProxy', **launch.trader())],
                      executers=[executor] if writable else [])
        if channel:
            native.update(traders=[], executers=[])
        config = private/'wt.json'
        config.write_text(json.dumps(native), encoding='ascii')
        shutil.copy2(HERE.parents[1]/'dist/WtRunnerCta/logcfg.yaml', private/'logcfg.yaml')
        engine = WtEngine(EngineType.ET_CTA, logCfg='logcfg.yaml', genDir=str(wt_dir/generated.name))
        factors.check_porter(engine, 'online')
        engine.init(str(base), str(config))

        class EtfLoader(FactorHistoryLoader):
            def _load_series(self, *args, **kwargs):
                day = clock().date()
                self.start = datetime.combine(max(first_day, day-timedelta(days=365)), time.min, SHANGHAI)
                self.end = datetime.combine(day+timedelta(days=1), time.min, SHANGHAI)
                return super()._load_series(*args, **kwargs)

        loader = EtfLoader(source, clock(), clock(), as_of=clock, document=factors.document)
        strategy = Online(settings['parameters'], ExecutionGuard(account, calendar=calendar), journal, clock)
        if channel:
            strategy.allocation = channel
            strategy.member_id = launch.allocation[0][0]
        strategy.factor_check = factors.check_session
        strategy.execution_enabled = writable
        strategy.heartbeat = heartbeat
        engine.set_extended_data_loader(loader)
        engine.add_cta_strategy(strategy)
        # WT 在 run 时恢复旧目标。提交配置后再用最新券商快照核验一次。
        heartbeat.run(sdk, engine, private/'traders'/locate('trader_library').name, None if channel else verify_positions, channel=channel)


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--settings', type=Path, required=True)
    parser.add_argument('--deployment', type=Path, default=HERE/'online.local.json')
    args = parser.parse_args()
    run(args.deployment.resolve(strict=True), effective_settings(args.settings))
