"""归属账本持久行。同一个 SQLite 事务按原身份读取、修改及提交相关记录。"""
import hashlib
import json
from collections import Counter
from decimal import Decimal, InvalidOperation

from .allocation_money import restore_record


KINDS = ('plans', 'groups', 'children', 'commands', 'fills')


def finite_fee_value(value):
    """仅供收件去重比较；非法来源保持原件，由金融事实入口决定拒绝原因。"""
    if type(value) is not str or not 0 < len(value) <= 128:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def digest(raw):
    return hashlib.sha256(raw.encode('ascii')).hexdigest()


def decode(raw, sha256, wire):
    if digest(raw) != sha256:
        raise ValueError('storage_invalid')
    value = json.loads(raw)
    if wire(value) != raw:
        raise ValueError('storage_invalid')
    return value


def schema(db):
    db.execute('CREATE TABLE IF NOT EXISTS asa_record ('
               'kind TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, sha256 TEXT NOT NULL, '
               'active INTEGER NOT NULL, PRIMARY KEY(kind,id))')
    db.execute('CREATE INDEX IF NOT EXISTS asa_record_active ON asa_record(kind,active,id)')
    db.execute('CREATE TABLE IF NOT EXISTS asa_source_proof ('
               'kind TEXT NOT NULL, id TEXT NOT NULL, proof_id TEXT NOT NULL, payload TEXT NOT NULL, '
               'sha256 TEXT NOT NULL, PRIMARY KEY(kind,id,proof_id))')
    db.execute("""CREATE INDEX IF NOT EXISTS asa_inbox_pending_order ON asa_inbox(
        json_extract(CAST(raw_json AS TEXT), '$.user_tag'), sequence)
        WHERE applied=0 AND kind IN ('8','9')""")
    db.execute("""CREATE INDEX IF NOT EXISTS asa_inbox_pending_local ON asa_inbox(sequence)
        WHERE applied=0 AND kind NOT IN ('8','9')""")


def ensure_broker_receipt_index(db):
    # 老库保留原收件，离线归并在副本中补齐键。
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='asa_inbox_receipt'").fetchone() is None:
        db.execute('ALTER TABLE asa_inbox ADD COLUMN receipt_key TEXT')
        db.execute('CREATE UNIQUE INDEX asa_inbox_receipt ON asa_inbox(receipt_key) WHERE receipt_key IS NOT NULL')


FILL_STRATEGY_TRIGGERS = {
    'asa_fill_strategy_insert': """CREATE TRIGGER asa_fill_strategy_insert AFTER INSERT ON asa_record
        WHEN NEW.kind='fills' BEGIN
        INSERT INTO asa_fill_strategy
        SELECT DISTINCT json_extract(value, '$.strategy'), NEW.id, NEW.active
        FROM json_each(NEW.payload, '$.allocations');
        END""",
    'asa_fill_strategy_fee': """CREATE TRIGGER asa_fill_strategy_fee AFTER UPDATE OF active ON asa_record
        WHEN NEW.kind='fills' AND NEW.active<>OLD.active BEGIN
        UPDATE asa_fill_strategy SET fee_pending=NEW.active WHERE fill_id=NEW.id;
        END""",
}

PENDING_FEE_GROUP_TRIGGERS = {
    'asa_pending_fee_group_insert': """CREATE TRIGGER asa_pending_fee_group_insert AFTER INSERT ON asa_record
        WHEN NEW.kind='fills' AND NEW.active=1 BEGIN
        INSERT INTO asa_pending_fee_group VALUES (json_extract(NEW.payload, '$.group'), 1)
        ON CONFLICT(group_id) DO UPDATE SET pending_count=pending_count+1;
        END""",
    'asa_pending_fee_group_update': """CREATE TRIGGER asa_pending_fee_group_update AFTER UPDATE OF active ON asa_record
        WHEN NEW.kind='fills' AND OLD.active=1 AND NEW.active=0 BEGIN
        UPDATE asa_pending_fee_group SET pending_count=pending_count-1
        WHERE group_id=json_extract(OLD.payload, '$.group');
        SELECT CASE WHEN changes()<>1 THEN RAISE(ABORT,'pending fee group missing') END;
        DELETE FROM asa_pending_fee_group WHERE group_id=json_extract(OLD.payload, '$.group') AND pending_count=0;
        END""",
}


def verify_triggers(db, expected):
    """核对触发器名称、目标表与规范化定义 SQL，防止外部 DDL 同名篡改。"""
    placeholders = ','.join('?' for _ in expected)
    rows = db.execute(
        f"SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name='asa_record' AND name IN ({placeholders})",
        tuple(expected),
    ).fetchall()
    actual = {
        name: ' '.join((sql or '').split()).rstrip(';')
        for name, sql in rows
    }
    return set(actual) == set(expected) and all(
        actual[name] == ' '.join(sql.split()).rstrip(';')
        for name, sql in expected.items()
    )


def ensure_fill_strategy_index(db):
    """在原账事务内从成交事实重建一次归属索引，后续随原行同步。"""
    db.execute("""CREATE TABLE asa_fill_strategy (
        strategy_id TEXT NOT NULL, fill_id TEXT NOT NULL, fee_pending INTEGER NOT NULL,
        PRIMARY KEY(strategy_id, fill_id)
    ) WITHOUT ROWID""")
    db.execute("""INSERT INTO asa_fill_strategy
        SELECT DISTINCT json_extract(part.value, '$.strategy'), record.id, record.active
        FROM asa_record AS record, json_each(record.payload, '$.allocations') AS part
        WHERE record.kind='fills'""")
    db.execute(FILL_STRATEGY_TRIGGERS['asa_fill_strategy_insert'])
    db.execute('CREATE INDEX asa_fill_strategy_pending ON asa_fill_strategy(strategy_id) WHERE fee_pending=1')
    db.execute('CREATE INDEX asa_fill_strategy_by_fill ON asa_fill_strategy(fill_id)')
    db.execute(FILL_STRATEGY_TRIGGERS['asa_fill_strategy_fee'])


def pending_fee_group_counts(db, wire, check_deadline):
    """从原待确认成交核算每组笔数，供首次恢复与迁移核验。"""
    counts = Counter()
    for raw, sha256 in db.execute("SELECT payload,sha256 FROM asa_record WHERE kind='fills' AND active=1"):
        check_deadline()
        fill = decode(raw, sha256, wire)
        if fill['fee'] is not None:
            raise ValueError('storage_invalid')
        counts[fill['group']] += 1
    return counts


def create_pending_fee_groups(db, counts, check_deadline):
    """创建派生计数，写入和费用补记随原事务提交。"""
    db.execute("""CREATE TABLE asa_pending_fee_group (
        group_id TEXT PRIMARY KEY, pending_count INTEGER NOT NULL CHECK(pending_count>=0)
    ) WITHOUT ROWID""")
    for group, count in counts.items():
        check_deadline()
        db.execute('INSERT INTO asa_pending_fee_group VALUES (?,?)', (group, count))
    db.execute(PENDING_FEE_GROUP_TRIGGERS['asa_pending_fee_group_insert'])
    db.execute(PENDING_FEE_GROUP_TRIGGERS['asa_pending_fee_group_update'])


def broker_receipt_key(kind, payload, wire):
    """以柜台业务状态去重，保留不同来源类型、经济变化和原始证据。"""
    identity = payload.get('trade_id' if kind == '8' else 'order_id')
    if (kind not in ('8', '9') or type(identity) is not str or not identity
            or type(payload.get('trading_date')) is not int
            or payload.get('source_kind') not in ('query-result', 'derived-facts')):
        return None
    transport = {
        'instance_id', 'native_generation', 'group_id', 'source_sha256', 'output_index', 'request_id',
        'result_sha256', 'lookup_sha256', 'sequence', 'derived_page_sha256', 'derived_event_sha256',
        'canonical_key_sha256',
    }
    # 实时独立来源以柜台的稳定证据键区分，查询批次身份仍不参与比较。
    if payload['source_kind'] == 'derived-facts':
        transport.remove('canonical_key_sha256')
    fact = {key: value for key, value in payload.items() if key not in transport}
    for key in ('quantity', 'filled_quantity', 'remaining_quantity'):
        value = fact.get(key)
        if type(value) is float and value.is_integer():
            fact[key] = int(value)
    if kind == '8':
        fact.setdefault('fee_cny', None)
    # 仅合并精确相等的十进制文本。离档价格与非法值继续进入原校验。
    for key in ('price_cny', 'amount_cny', 'fee_cny'):
        value = fact.get(key)
        if type(value) is not str or not 0 < len(value) <= 128:
            continue
        try:
            number = Decimal(value)
        except InvalidOperation:
            continue
        if not number.is_finite():
            continue
        sign, digits, exponent = number.as_tuple()
        if not number:
            fact[key] = '0'
            continue
        end = len(digits)
        while digits[end-1] == 0:
            end -= 1
        coefficient = ''.join(map(str, digits[:end]))
        fact[key] = f'{"-" if sign else ""}{coefficient}e{exponent+len(digits)-end}'
    return digest(wire([kind, fact]))


def save_proof(db, kind, identity, proof_id, payload, wire):
    raw = wire(payload)
    row = db.execute('SELECT payload,sha256 FROM asa_source_proof WHERE kind=? AND id=? AND proof_id=?',
                     (kind, identity, proof_id)).fetchone()
    if row is not None:
        if row != (raw, digest(raw)):
            raise ValueError('storage_invalid')
        return False
    db.execute('INSERT INTO asa_source_proof VALUES (?,?,?,?,?)',
               (kind, identity, proof_id, raw, digest(raw)))
    return True


def active(kind, value):
    if kind == 'groups':
        return int(not value['closed'])
    if kind == 'children':
        return int(value['command'] is not None)
    if kind == 'fills':
        return int(value['fee'] is None)
    return 0


class Records:
    """一次归属操作的原身份缓存。写入只比较已经访问的行。"""
    def __init__(self, db, kind, wire):
        self.db = db  # 借用当前线程 SQLite 事务。
        self.kind = kind  # 原归属实体类型。
        self.wire = wire  # 账本原有规范编码。
        self.loaded = {}  # 访问过的实体，按原 ID 复用。
        self.original = {}  # 同一行初次读取的原编码。

    def __getitem__(self, identity):
        if identity not in self.loaded:
            row = self.db.execute('SELECT payload,sha256 FROM asa_record WHERE kind=? AND id=?',
                                  (self.kind, identity)).fetchone()
            if row is None:
                raise KeyError(identity)
            self.loaded[identity] = restore_record(self.kind, decode(*row, self.wire))
            self.original[identity] = row[0]
        return self.loaded[identity]

    def get(self, identity, default=None):
        try:
            return self[identity]
        except KeyError:
            return default

    def __contains__(self, identity):
        return identity in self.loaded or self.db.execute(
            'SELECT 1 FROM asa_record WHERE kind=? AND id=?', (self.kind, identity)).fetchone() is not None

    def __setitem__(self, identity, value):
        self.loaded[identity] = value

    def items(self, *, active_only=False):
        query = 'SELECT id FROM asa_record WHERE kind=?'
        if active_only:
            query += ' AND active=1'
        keys = {row[0] for row in self.db.execute(query, (self.kind,))}
        keys.update(key for key, value in self.loaded.items() if not active_only or active(self.kind, value))
        for key in sorted(keys):
            value = self[key]
            if not active_only or active(self.kind, value):
                yield key, value

    def pending_fee_groups(self):
        """合并已落库计数和本次尚未保存的成交变化。"""
        counts = dict(self.db.execute('SELECT group_id,pending_count FROM asa_pending_fee_group'))
        for identity, value in self.loaded.items():
            original = self.original.get(identity)
            prior = None if original is None else json.loads(original)
            before = prior is not None and prior['fee'] is None
            after = value['fee'] is None
            if before != after:
                group = value['group']
                count = counts.get(group, 0) + int(after) - int(before)
                if count < 0:
                    raise ValueError('storage_invalid')
                counts[group] = count
        return {group for group, count in counts.items() if count}

    def save(self):
        for key, value in self.loaded.items():
            raw = self.wire(value)
            if raw == self.original.get(key):
                continue
            self.db.execute('INSERT INTO asa_record VALUES (?,?,?,?,?) '
                            'ON CONFLICT(kind,id) DO UPDATE SET payload=excluded.payload,'
                            'sha256=excluded.sha256,active=excluded.active',
                            (self.kind, key, raw, digest(raw), active(self.kind, value)))
            self.original[key] = raw
