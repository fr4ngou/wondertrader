"""Durable job evidence shared by the web process, worker and native report reader."""
import csv
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import UUID

if __package__:
    from .strategy_manifest import JOINT_CTA_STRATEGY, PORTFOLIO_FILE
else:
    from strategies.backtest_paths import JOINT_CTA_STRATEGY, PORTFOLIO_FILE

RUNNING = '.wtpy-running'
OWNER = '.guanheng-job.json'


def now():
    return datetime.now(timezone.utc).isoformat()


def read(path):
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if not isinstance(value, dict):
        raise ValueError(f'Invalid record: {path.name}')
    return value


def atomic(path, value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name == 'posix':
            descriptor = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                             allow_nan=False).encode()).hexdigest()


def owned_output(root, directory, *, allow_quarantine=False):
    output = read(directory/'output.json')
    if output is None:
        return None
    relative = Path(output['relative'])
    target = root/relative
    if (relative.is_absolute() or len(relative.parts) != 2 or any(part.startswith('.') for part in relative.parts)
            or target.resolve() != target):
        raise ValueError('Output is outside the task archive')
    owner = read(target/OWNER)
    if owner is None and allow_quarantine and not target.exists():
        isolated = directory/'incomplete'/target.name
        if isolated.resolve() == isolated and read(isolated/OWNER) == {
                'key': directory.name, 'relative': relative.as_posix()} and (isolated/RUNNING).is_file():
            return None
    if owner != {'key': directory.name, 'relative': relative.as_posix()}:
        raise ValueError('Output ownership cannot be verified')
    return target


def result_files(target):
    result = {}
    definitions = {
        'funds.csv': {('date', 'closeprofit', 'positionprofit', 'dynbalance', 'fee')},
        'trades.csv': {
            ('code', 'time', 'direct', 'action', 'price', 'qty', 'tag', 'fee', 'barno'),
            ('code', 'time', 'direct', 'action', 'price', 'qty', 'fee', 'usertag'),
        },
    }
    for name, headers in definitions.items():
        path = target/name
        if path.resolve() != path or not path.is_file():
            raise ValueError('WT original is missing or is not a regular file')
        with path.open(encoding='utf-8-sig', newline='') as stream:
            rows = csv.reader(stream, skipinitialspace=True, strict=True)
            header = tuple(next(rows, ()))
            if header not in headers:
                raise ValueError('WT original has invalid columns')
            if name == 'funds.csv':
                first = next(rows, None)
                if first is None or len(first) != len(header) or len(first[0]) != 8 or not first[0].isdigit():
                    raise ValueError('WT original has no settled funds')
            status = os.fstat(stream.fileno())
        result[name] = [status.st_size, status.st_mtime_ns]
    if target.parent.name == JOINT_CTA_STRATEGY:
        portfolio = target/PORTFOLIO_FILE
        if portfolio.resolve() != portfolio or not portfolio.is_file():
            raise ValueError('联合回测缺少组合明细')
        with portfolio.open(encoding='utf-8') as stream:
            report = json.load(stream)
            status = os.fstat(stream.fileno())
        if (not isinstance(report, dict)
                or not all(isinstance(report.get(key), dict) for key in ('snapshot', 'members', 'reconciliation'))
                or not all(type(report.get(key)) is int for key in ('initial', 'equity'))
                or not isinstance(report.get('orders'), list)):
            raise ValueError('联合回测组合明细格式无效')
        result[portfolio.name] = [status.st_size, status.st_mtime_ns]
    return result


def successful_exit(evidence):
    return (evidence is not None and evidence.get('launched') is True
            and evidence.get('tree_exited') is True and type(evidence.get('exit_code')) is int
            and evidence['exit_code'] == 0)


def completed(root, directory, target):
    if (target/RUNNING).exists() or not successful_exit(read(directory/'engine_exit.json')):
        return None
    files = result_files(target)
    return dict(state='completed', relative=target.relative_to(root).as_posix(), files=files, finished_at=now())


def visible(root, target):
    if (target/RUNNING).exists():
        return False
    try:
        owner = read(target/OWNER)
        if owner is None:
            return True
        key = UUID(hex=owner['key']).hex
        if key != owner['key']:
            return False
        directory = root/'.jobs'/key
        if directory.resolve() != directory or owned_output(root, directory) != target:
            return False
        receipt = read(directory/'finished.json')
        return (receipt is not None and receipt.get('state') == 'completed'
                and successful_exit(read(directory/'engine_exit.json'))
                and receipt.get('relative') == target.relative_to(root).as_posix()
                and receipt.get('files') == result_files(target))
    except (OSError, ValueError, KeyError, TypeError):
        return False
