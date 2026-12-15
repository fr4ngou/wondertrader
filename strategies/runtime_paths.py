"""Manager and strategy must select the same WT recovery tree before opening any files."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3


def recovery_id(identity_digest: str, proxy: dict) -> str:
    values = [identity_digest, *(sha256(Path(proxy[key]).read_bytes()).hexdigest()
                                  for key in ('ca_file', 'client_id_file'))]
    return sha256(json.dumps(values, separators=(',', ':')).encode()).hexdigest()


def check_recovery_dir(folder: Path, runtime_dir: Path, key: str) -> None:
    if (not re.fullmatch('[0-9a-f]{64}', key) or runtime_dir.name != key
            or not runtime_dir.is_absolute() or runtime_dir.resolve() != runtime_dir):
        raise ValueError('策略恢复目录与账户身份不一致')
    # Never silently start flat when an earlier deployment has unresolved WT positions.
    if any(path.exists() and any(path.iterdir()) for path in (folder/'generated', folder/'.online')):
        raise ValueError('旧策略目录仍有运行数据，请停止旧进程并核对、归档后再启动')
    generated = runtime_dir/'generated'
    marker = generated/'qmt-identity'
    state = runtime_dir/'state.sqlite'
    commands = runtime_dir/'commands.sqlite'
    if any(p.resolve() != p for p in (generated, marker, state, commands)):
        raise ValueError('恢复文件不能跨目录引用')
    if marker.exists():
        if marker.read_text(encoding='ascii') != key:
            raise ValueError('WT 恢复标识与当前账户身份不一致')
    elif (generated.exists() and any(generated.iterdir())) or state.exists() or commands.exists():
        raise ValueError('WT 恢复标识缺失，请先核查原持仓及命令')
    if state.exists():
        try:
            with closing(sqlite3.connect(state.as_uri()+'?mode=ro', uri=True, timeout=.5)) as db:
                row = db.execute("SELECT payload FROM state WHERE id='identity'").fetchone()
                if not row or json.loads(row[0]).get('recovery_id') != key:
                    raise ValueError('策略恢复库与当前身份不一致')
        except (sqlite3.Error, AttributeError) as error:
            raise ValueError('无法核实策略恢复库，请检查后再启动') from error
