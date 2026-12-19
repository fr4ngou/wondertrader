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


def changed_days(state_db, after):
    # broker_links 仅追加，重放可能补入早于当前基线交易日的归属。
    with closing(sqlite3.connect(Path(state_db).resolve(strict=True).as_uri()+'?mode=ro', uri=True, timeout=.2)) as db:
        rows = db.execute('SELECT day, MAX(rowid) FROM broker_links WHERE rowid>? GROUP BY day', (after,))
        return [(_text(day), cursor) for day, cursor in rows]


def _descriptor_path(run_folder):
    for name in ('run.json', 'expected.json'):
        candidate = run_folder / name
        if candidate.exists():
            if candidate.resolve(strict=True) != candidate:
                raise ValueError('运行目录与描述路径不符')
            return candidate
    raise FileNotFoundError('缺少运行描述文件')


def _publish_run(root, run, identity_digest, day, rows):
    folder = root / run / 'attribution'
    if folder.resolve() != folder:
        raise ValueError('运行目录与描述路径不符')
    descriptor_file = _descriptor_path(folder.parent)
    descriptor = json.loads(descriptor_file.read_bytes())
    if (not isinstance(descriptor, dict) or descriptor.get('identity_digest') != identity_digest
            or descriptor.get('run_id') != run):
        raise ValueError('运行与本次账户身份不符')
    folder.mkdir(exist_ok=True)
    target = folder / (day + '.json')
    payload = json.dumps(dict(version=1, run_id=run, trading_day=day, identity_digest=identity_digest,
                              sequence=len(rows), records=rows), separators=(',', ':')).encode()
    if target.exists() and target.read_bytes() == payload:
        return
    stream = NamedTemporaryFile(dir=folder, delete=False)
    try:
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, target)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def publish(state_db, runs_root, identity_digest, trading_day, *, only_runs=None, failed_runs=None):
    """返回已核验的记录数。某次运行的描述或目标文件异常，只重试该运行。"""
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
            if not re.fullmatch('[a-f0-9]{32}', run) or (only_runs is not None and run not in only_runs):
                continue
            by_run.setdefault(run, []).append(dict(symbol=_text(symbol), broker_order_id=_text(broker),
                command_digest=sha256(_text(command).encode()).hexdigest(), execution_id=None))
    verified = 0
    for run, rows in by_run.items():
        try:
            _publish_run(root, run, identity_digest, day, rows)
        except (OSError, ValueError, RuntimeError) as error:
            if failed_runs is not None:
                failed_runs.add(run)
            else:
                print('单次运行归属待重试', day, type(error).__name__, flush=True)
            continue
        verified += len(rows)
    return verified
