"""配对的交易模式与命令受理共用交易日志，未设置时只读。"""
from contextlib import closing
import getpass
from pathlib import Path
import sqlite3


WRITE_OPERATIONS = ('PlaceLimitOrder', 'CancelOrder')


def unavailable_reason(profile):
    """指出该配对缺少的首项交易能力，空字符串表示可以切换读写。"""
    binding = profile.get('trade_binding')
    if not binding:
        return '未绑定资金账户。请在「账户与能力」填写资金账号并保存。'
    if profile.get('writes_enabled') is not True or not all(op in profile['operations'] for op in WRITE_OPERATIONS):
        return '此配对的 Agent 缺少交易入口。请在「账户与能力」保存配置生成新配对，再安装更新 Agent。'
    return ''


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS trade_mode_changes (id INTEGER PRIMARY KEY, '
               'route TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), '
               'actor TEXT NOT NULL, changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
    db.execute('CREATE INDEX IF NOT EXISTS trade_mode_route ON trade_mode_changes(route,id)')


def enabled(db, route):
    row = db.execute('SELECT enabled FROM trade_mode_changes WHERE route=? ORDER BY id DESC LIMIT 1',
                     (route,)).fetchone()
    return row is not None and row[0] == 1


def current(pair, route):
    path = Path(pair)/'trade.sqlite3'
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trade_mode_changes'").fetchone():
            return False
        return enabled(db, route)


def change(pair, route, expected, requested):
    """用界面确认过的旧模式比较并提交，和 Proxy 的新命令准入串行。"""
    with closing(sqlite3.connect(Path(pair)/'trade.sqlite3')) as db, db:
        db.execute('BEGIN IMMEDIATE')
        initialize(db)
        if enabled(db, route) != expected:
            raise ValueError('交易模式已被修改，请刷新后重试')
        db.execute('INSERT INTO trade_mode_changes(route,enabled,actor) VALUES(?,?,?)',
                   (route, int(requested), getpass.getuser()))
