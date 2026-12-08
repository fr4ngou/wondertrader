"""仿真账本的当前参数、旧账归档和离线重置。配对材料不参与账本事务。"""
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import uuid

from proxy import paper_config


def ledger_state(db, initial):
    """旧版本和未运行过的配对使用初始配置。每次重置才更换代号。"""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_ledger'").fetchone():
        row = db.execute('SELECT generation, settings FROM paper_ledger WHERE singleton=1').fetchone()
        if row is None:
            raise ValueError('仿真账本缺少当前参数')
        return row[0], paper_config.settings(json.loads(row[1]))
    return '', paper_config.settings(initial)


def read_state(pair, initial):
    file = Path(pair) / 'trade.sqlite3'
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
    if 'paper_broker' not in profile:
        raise ValueError('只能重置本地仿真账户')
    paper_config.market_profile(profile)
    requested = paper_config.settings(requested)
    generation = str(uuid.uuid4())
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    file = pair / 'trade.sqlite3'
    with closing(sqlite3.connect(pair/'trade.owner.sqlite3', timeout=0)) as owner:
        try:
            owner.execute('BEGIN EXCLUSIVE')
        except sqlite3.OperationalError as exc:
            raise RuntimeError('请先停止使用此账本的 Proxy') from exc
        with closing(sqlite3.connect(file)) as db, db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            prior, parameters = ledger_state(db, profile['paper_broker'])
            if prior != expected_generation:
                raise ValueError('仿真账本已被重置，请刷新后核对')
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            archive = None
            if 'paper_cash' in tables or prior:
                archive = archive_dir / f'paper-{stamp}-{generation}.sqlite3'
                archive.touch(mode=0o600, exist_ok=False)
                try:
                    _archive(file, archive, prior, parameters)
                except BaseException:
                    archive.unlink(missing_ok=True)
                    raise
            if 'paper_cash' in tables:
                for table in ('paper_positions','paper_orders','paper_fills','paper_book'):
                    db.execute('DELETE FROM ' + table)
                cash = int(Decimal(requested['initial_cash']) * 1000)
                db.execute('INSERT OR REPLACE INTO paper_cash VALUES(1,?)', (cash,))
            binding = profile['trade_binding']['binding_id']
            for table in ('events','checkpoints'):
                if table in tables:
                    db.execute('DELETE FROM ' + table + ' WHERE binding=?', (binding,))
            # 命令收据和业务号去重索引继续用于核对旧重试。新账本没有旧委托可供撤单。
            _set_state(db, generation, requested)
    return archive
