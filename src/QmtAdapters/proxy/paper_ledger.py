"""仿真账本的当前参数、旧账归档和离线重置。配对材料不参与账本事务。"""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import uuid

from account_ledger import initial_mills
from proxy import paper_config, trade_route


def ledger_state(db, initial):
    """旧版本和未运行过的配对使用初始配置。每次重置才更换代号。"""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_ledger'").fetchone():
        row = db.execute('SELECT generation, settings FROM paper_ledger WHERE singleton=1').fetchone()
        if row is None:
            raise ValueError('仿真账本缺少当前参数')
        return row[0], paper_config.settings(json.loads(row[1]))
    return '', paper_config.settings(initial)


def read_state(pair, initial, profile=None):
    pair_path = Path(pair)
    route = None if trade_route.is_legacy_paper_only(profile) else trade_route.read_route(pair_path)
    if route is not None:
        initial = route['paper_broker']
    file = trade_route.paper_ledger_path(pair_path, profile)
    if not file.exists():
        return '', paper_config.settings(initial)
    with closing(sqlite3.connect(file.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        return ledger_state(db, initial)


def _set_state(db, generation, parameters):
    db.execute('CREATE TABLE IF NOT EXISTS paper_ledger(singleton INTEGER PRIMARY KEY CHECK(singleton=1), '
               'generation TEXT NOT NULL, settings TEXT NOT NULL)')
    db.execute('INSERT OR REPLACE INTO paper_ledger VALUES(1,?,?)', (generation, json.dumps(parameters)))


def _archive(file, archive, generation, parameters):
    # 主连接持有写事务。独立只读连接通过 backup 读取含 WAL 的一致快照。
    with closing(sqlite3.connect(file.resolve().as_uri() + '?mode=ro', uri=True)) as source:
        with closing(sqlite3.connect(archive)) as dest:
            source.backup(dest)
            dest.execute('PRAGMA journal_mode=DELETE')
            with dest:
                _set_state(dest, generation, parameters)
            if dest.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise ValueError('旧账本归档校验失败')


def reset_offline(pair, profile, requested, expected_generation, archive_dir):
    """调用方持有管理器启停锁和 Proxy 进程所有权锁。本函数再锁交易所有者和账本。"""
    pair_path = Path(pair)
    legacy_paper = 'paper_broker' in (profile or {})
    route = None if trade_route.is_legacy_paper_only(profile) else trade_route.read_route(pair_path)
    if route is not None:
        requested = paper_config.validate_runtime_paper(profile, requested)
        initial_settings = route['paper_broker']
    elif legacy_paper:
        paper_config.market_profile(profile)
        requested = paper_config.settings(requested)
        initial_settings = profile['paper_broker']
    else:
        raise ValueError('只能重置本地仿真账户')
    generation = str(uuid.uuid4())
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    file = trade_route.paper_ledger_path(pair_path, profile)
    with closing(sqlite3.connect(pair_path / 'trade.owner.sqlite3', timeout=0)) as owner:
        try:
            owner.execute('BEGIN EXCLUSIVE')
        except sqlite3.OperationalError as exc:
            raise RuntimeError('请先停止使用此账本的 Proxy') from exc
        with closing(sqlite3.connect(file)) as db, db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            prior, parameters = ledger_state(db, initial_settings)
            if prior != expected_generation:
                raise ValueError('仿真账本已被重置，请刷新后核对')
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            archive = None
            if 'paper_cash' in tables or prior:
                archive = Path(archive_dir) / f'paper-{stamp}-{generation}.sqlite3'
                archive.touch(mode=0o600, exist_ok=False)
                try:
                    _archive(file, archive, prior, parameters)
                except BaseException:
                    archive.unlink(missing_ok=True)
                    raise
            if 'paper_cash' in tables:
                for table in ('paper_positions','paper_orders','paper_fills','paper_book'):
                    db.execute('DELETE FROM ' + table)
                if 'paper_costs' in tables:
                    db.execute('DELETE FROM paper_costs')
                cash = initial_mills(requested['initial_cash'])
                db.execute('INSERT OR REPLACE INTO paper_cash VALUES(1,?)', (cash,))
            binding = profile['trade_binding']['binding_id']
            for table in ('events','checkpoints'):
                if table in tables:
                    db.execute('DELETE FROM ' + table + ' WHERE binding=?', (binding,))
            # 命令收据和业务号去重索引继续用于核对旧重试。新账本没有旧委托可供撤单。
            _set_state(db, generation, requested)
    if route is not None:
        trade_route.write_route(pair_path, route['mode'], paper_broker=requested)
    return archive
