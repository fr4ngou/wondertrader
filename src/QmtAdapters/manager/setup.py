"""管理器的本机目录清单和沿原配对入口执行的安装向导。"""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from proxy.manifest import verify_manifest

ADAPTER = Path(__file__).resolve().parents[1]
ROOT = ADAPTER.parents[1]
BASE_PROFILE = ADAPTER / 'proxy' / 'readonly.example.json'


class Instances:
    """用户偏好仅包含配对、QMT 安装路径和模型名称；配对与权限由原实现持有。"""
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.file = directory/'instances.sqlite3'
        with self._connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS instances(pair TEXT PRIMARY KEY, qmt TEXT, model TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS handshakes(route_id TEXT PRIMARY KEY, first_seen_ms INTEGER NOT NULL)')

    def _connect(self):
        import contextlib
        return contextlib.closing(sqlite3.connect(self.file, isolation_level=None))

    def save(self, pair, qmt, model):
        pair = Path(pair).resolve(strict=True)
        verify_manifest(pair)
        with self._connect() as db:
            db.execute('INSERT OR REPLACE INTO instances VALUES (?,?,?)',
                       (os.path.normcase(str(pair)), str(qmt), model))

    def first_handshake(self, route_id, observed_at_ms=None):
        """首次看到本代真实 Agent 链路时完成向导验收，既有验收不替代当前握手。"""
        with self._connect() as db:
            if observed_at_ms is not None:
                db.execute('INSERT OR IGNORE INTO handshakes VALUES(?,?)', (route_id,observed_at_ms))
            row = db.execute('SELECT first_seen_ms FROM handshakes WHERE route_id=?',(route_id,)).fetchone()
            return row[0] if row else None

    def rows(self):
        with self._connect() as db:
            return db.execute('SELECT pair,qmt,model FROM instances ORDER BY pair').fetchall()


def account_profile(profile, account_id, environment):
    """使用同一份账户只读样例组合授权，既有交易配置须由部署者单独提供。"""
    if environment not in ('simulation', 'live') or not account_id:
        raise ValueError('请选择账户环境并填写完整账户标识')
    base = json.loads(profile.read_text(encoding='utf-8-sig'))
    if any(key in base for key in ('account_binding', 'trade_binding')) or base.get('writes_enabled'):
        raise ValueError('自定义交易配置已经指定账户，请清空附加只读账户')
    extra = json.loads((ADAPTER/'proxy/account-reports.readonly.example.json').read_bytes())
    for key in ('trade_binding', 'account_binding'):
        extra[key].update(account_id=account_id, account_environment=environment)
    ops = list(dict.fromkeys(base['operations'] + extra.pop('operations')))
    base.update(extra, operations=ops)
    return base


def new_pair(pair, sdk_python, license_file, profile, listen, server_name, port, account_id='', environment='simulation', *, approved_profile=None):
    """使用现场解释器采集 SDK；输出路径由 pair 冻结，所以在最终私有目录中生成。"""
    if pair.exists() or not pair.is_absolute() or not pair.parent.is_dir():
        raise ValueError('请选择已有父目录下全新的绝对配对路径')
    if not sdk_python.is_file() or not license_file.is_file() or not profile.is_file():
        raise ValueError('请填写实际的 QMT 解释器、许可证和配置文件')
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    with TemporaryDirectory() as tmp:
        from proxy.identity import new_file
        # 向导显示过的能力配置作为本次输入快照，避免慢速 SDK 采集期间权限发生变化。
        raw = approved_profile if approved_profile is not None else profile.read_bytes()
        profile = Path(tmp)/'selected-profile.json'
        new_file(profile, raw)
        sdk = Path(tmp)/'sdk.json'
        subprocess.run([str(sdk_python), '-I', '-B', str(ROOT/'scripts/qmt_sdk_manifest.py'),
                        '--output', str(sdk)], check=True, creationflags=flags)
        if account_id:
            value = account_profile(profile, account_id, environment)
            profile = Path(tmp)/'profile.json'
            new_file(profile,json.dumps(value,ensure_ascii=True).encode())
        result = subprocess.run([sys.executable, '-B', str(ADAPTER/'qmt_proxy.py'), 'pair',
                                 '--sdk', str(sdk), '--license', str(license_file), '--profile', str(profile),
                                 '--out', str(pair), '--listen-host', listen, '--server-name', server_name,
                                 '--port', str(port), '--interactive-logon'], capture_output=True, creationflags=flags)
        if result.returncode:
            # 用户配置可能包含账户等私有值，不将整个子进程输出送入公共状态。
            diagnostic = result.stderr.decode('utf-8', 'replace').strip().splitlines()
            raise ValueError('配对失败：' + (diagnostic[-1] if diagnostic else str(result.returncode)))
    verify_manifest(pair)


def summary(pair):
    config = json.loads((pair/'proxy.json').read_bytes())
    channel = config['channel']
    return {'route_id': config['source_id'],
            'binding': (channel['profile'].get('trade_binding') or {}).get('binding_id'),
            'writes': channel['profile'].get('writes_enabled', False),
            'operations': channel['profile']['operations']}
