"""Bounded history of actual account equity observations, isolated by source scope."""

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from time import time


_BUCKET_SECONDS = 15 * 60
_RETENTION_SECONDS = 35 * 86400


class AccountEquityHistory:
    def __init__(self, path):
        self.path = Path(path) if path else None

    def observe(self, overview, days, *, scope_key=None):
        """Store one observation per window. An unavailable cache never replaces the account result."""
        if self.path is None:
            return {'points': [], 'reason': '当前部署未启用账户估值历史'}
        group = overview.groups.get('account')
        source = group.source if group else None
        publication = getattr(overview, 'publication', None)
        scope = (getattr(source, 'scope_id', None) or getattr(publication, 'scope_id', None))
        if (not scope or source is None or group.status != 'complete' or len(group.rows) != 1
                or getattr(group, 'freshness', None) in ('stale', 'unavailable')
                or publication is not None and publication.state not in ('ready', 'refreshing')):
            return {'points': [], 'reason': '当前账户缺少可核实的估值来源'}
        field = group.rows[0].fields.get('total_asset')
        stamp = (getattr(group, 'observed_at', None) or getattr(group, 'received_at', None)
                 or group.execution_finished_at)
        if field is None or field.availability != 'present' or not stamp:
            return {'points': [], 'reason': '本次未取得账户总资产与观察时间'}
        try:
            instant = datetime.fromisoformat(stamp)
            equity = Decimal(str(field.value))
            clock = int(time())
            if instant.utcoffset() is None or not equity.is_finite():
                raise ValueError
            observed = int(instant.timestamp())
            if not clock - _RETENTION_SECONDS <= observed <= clock + 5:
                return {'points': [], 'reason': '账户估值时间超出历史范围'}
            # Hash the source identity before storing. No account identifiers or credentials enter this cache.
            scope_key = scope_key or getattr(overview, '_history_scope', None)
            identity = ([scope_key, source.kind, source.environment] if scope_key else
                        [scope, getattr(publication, 'scope_id', None), source.model_dump(mode='json')])
            key = sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            points = self._record(key, observed, str(equity), clock, days)
        except (ValueError, OverflowError, InvalidOperation, sqlite3.Error):
            return {'points': [], 'reason': '账户估值历史暂不可读取'}
        return {'points': points, 'reason': None if len(points) >= 2 else '至少两笔不同时间的账户观察后可绘制资产走势'}

    def _record(self, key, stamp, equity, clock, days):
        with closing(sqlite3.connect(self.path, timeout=0.25)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS account_equity (
                scope TEXT NOT NULL, bucket INTEGER NOT NULL, stamp INTEGER NOT NULL, equity TEXT NOT NULL,
                PRIMARY KEY(scope, bucket))''')
            db.execute('CREATE INDEX IF NOT EXISTS account_equity_stamp ON account_equity(stamp)')
            db.execute('DELETE FROM account_equity WHERE stamp < ?', (clock - _RETENTION_SECONDS,))
            db.execute('''INSERT INTO account_equity VALUES (?, ?, ?, ?)
                          ON CONFLICT(scope, bucket) DO UPDATE SET stamp=excluded.stamp, equity=excluded.equity
                          WHERE excluded.stamp > account_equity.stamp''', (key, stamp // _BUCKET_SECONDS, stamp, equity))
            if days is None:
                return []
            records = db.execute('SELECT stamp, equity FROM account_equity WHERE scope=? AND stamp>=? ORDER BY bucket',
                                 (key, clock - days * 86400)).fetchall()
        return [dict(occurred_at=datetime.fromtimestamp(at, timezone.utc).isoformat(), total_equity=value)
                for at, value in records]
