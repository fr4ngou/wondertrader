"""从 Trader 已确认的券商关联生成只读记录。重放不改变原始运行归属。"""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile


def _text(value):
    return value.decode('utf-8') if isinstance(value, bytes) else value


def publish(state_db, runs_root, identity_digest, trading_day):
    if not re.fullmatch('[a-f0-9]{64}', identity_digest):
        raise ValueError('缺少账户来源摘要')
    day = str(trading_day).replace('-', '')
    if not re.fullmatch('[0-9]{8}', day):
        raise ValueError('无效归属交易日')
    root = Path(runs_root).resolve(strict=True)
    by_run = {}
    with closing(sqlite3.connect(Path(state_db).resolve(strict=True).as_uri()+'?mode=ro', uri=True, timeout=.2)) as db:
        rows = db.execute('''SELECT r.run, b.symbol, b.broker, b.command FROM broker_links b
                             JOIN command_runs r ON r.command=b.command WHERE b.day=? ORDER BY b.rowid''',
                          (day.encode(),))
        for run, symbol, broker, command in rows:
            run = _text(run)
            if not re.fullmatch('[a-f0-9]{32}', run):
                continue
            by_run.setdefault(run, []).append(dict(symbol=_text(symbol), broker_order_id=_text(broker),
                command_digest=sha256(_text(command).encode()).hexdigest(), execution_id=None))
    for run, rows in by_run.items():
        folder = root/run/'attribution'
        if folder.resolve() != folder or not folder.parent.is_dir():
            continue
        descriptor = json.loads((folder.parent/'expected.json').read_bytes())
        if descriptor.get('identity_digest') != identity_digest or descriptor.get('run_id') != run:
            raise ValueError('运行与本次账户身份不符')
        folder.mkdir(exist_ok=True)
        target = folder/(day+'.json')
        payload = json.dumps(dict(version=1, run_id=run, trading_day=day, identity_digest=identity_digest,
                                  sequence=len(rows), records=rows), separators=(',', ':')).encode()
        if target.exists() and target.read_bytes() == payload:
            continue
        with NamedTemporaryFile(dir=folder, delete=False) as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.replace(stream.name, target)
        finally:
            Path(stream.name).unlink(missing_ok=True)
    return sum(map(len, by_run.values()))
