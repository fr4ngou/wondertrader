"""管理器的本机目录清单和沿原配对入口执行的安装向导。"""
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from proxy import trade_mode
from proxy.manifest import verify_manifest

ADAPTER = Path(__file__).resolve().parents[1]
ROOT = ADAPTER.parents[1]
BASE_PROFILE = ADAPTER / 'proxy' / 'readonly.example.json'


def working_root(root):
    """发行包沿用就地配置，从源码启动时把状态放进工程 build。"""
    return root if (root / 'SHA256.json').is_file() else root / 'build/qmt-proxy-local'


class Instances:
    """每份程序独立登记已核验的配对及其安装信息。"""
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.file = directory/'instances.sqlite3'
        with self._connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS instances(pair TEXT PRIMARY KEY, qmt TEXT, model TEXT, manifest_sha256 TEXT NOT NULL)')
            if 'manifest_sha256' not in {r[1] for r in db.execute('PRAGMA table_info(instances)')}:
                db.execute('ALTER TABLE instances ADD COLUMN manifest_sha256 TEXT')
            db.execute('CREATE TABLE IF NOT EXISTS default_instance(slot INTEGER PRIMARY KEY CHECK(slot=1), pair TEXT NOT NULL, '
                       'sdk TEXT NOT NULL, license TEXT NOT NULL, revision INTEGER NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS paper_defaults(manifest TEXT PRIMARY KEY, settings TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS handshakes(route_id TEXT PRIMARY KEY, first_seen_ms INTEGER NOT NULL)')

    def _connect(self):
        import contextlib
        return contextlib.closing(sqlite3.connect(self.file, isolation_level=None))

    def save(self, pair, qmt, model):
        pair = Path(pair).resolve(strict=True)
        manifest_digest = sha256((pair/'pair.json').read_bytes()).hexdigest()
        verify_manifest(pair)
        with self._connect() as db:
            db.execute('INSERT OR REPLACE INTO instances VALUES (?,?,?,?)',
                       (os.path.normcase(str(pair)), str(qmt), model, manifest_digest))

    def default(self):
        with self._connect() as db:
            return db.execute('SELECT pair,qmt,model,manifest_sha256,sdk,license,revision '
                              'FROM default_instance JOIN instances USING(pair) WHERE slot=1').fetchone()

    def activate(self, pair, qmt, model, sdk, license_file, expected, *, recover=False):
        """在同一事务中切换已核验的配对和采集参数；拒绝另一窗口过期的提交。"""
        pair = Path(pair).resolve(strict=True)
        verify_manifest(pair)
        digest = sha256((pair/'pair.json').read_bytes()).hexdigest()
        key = os.path.normcase(str(pair))
        with self._connect() as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT revision,pair,manifest_sha256 FROM default_instance JOIN instances USING(pair) WHERE slot=1').fetchone()
            revision = row[0] if row else 0
            if revision != expected:
                raise ValueError('默认配置已由另一窗口修改，请重新打开设置。')
            if row and not recover and not self.matches(row[1],row[2]):
                raise ValueError('原配对清单已变化，请重新打开管理器恢复配对。')
            db.execute('INSERT OR REPLACE INTO instances VALUES(?,?,?,?)', (key,str(qmt),model,digest))
            db.execute('INSERT OR REPLACE INTO default_instance VALUES(1,?,?,?,?)',
                       (key,str(sdk),str(license_file),revision+1))

    def first_handshake(self, route_id, observed_at_ms=None):
        """首次看到本代真实 Agent 链路时完成向导验收，既有验收不替代当前握手。"""
        with self._connect() as db:
            if observed_at_ms is not None:
                db.execute('INSERT OR IGNORE INTO handshakes VALUES(?,?)', (route_id,observed_at_ms))
            row = db.execute('SELECT first_seen_ms FROM handshakes WHERE route_id=?',(route_id,)).fetchone()
            return row[0] if row else None

    def rows(self):
        with self._connect() as db:
            registered = db.execute('SELECT pair,qmt,model,manifest_sha256 FROM instances ORDER BY pair').fetchall()
        visible = []
        for pair, qmt, model, expected in registered:
            try:
                manifest = (Path(pair)/'pair.json').read_bytes()
            except OSError:
                continue
            if expected is None or sha256(manifest).hexdigest() == expected:
                visible.append((pair, qmt, model))
        return visible

    @staticmethod
    def matches(pair, digest):
        try:
            return sha256((Path(pair)/'pair.json').read_bytes()).hexdigest() == digest
        except OSError:
            return False

    def paper_defaults(self, manifest, initial):
        with self._connect() as db:
            row = db.execute('SELECT settings FROM paper_defaults WHERE manifest=?',(manifest,)).fetchone()
        return json.loads(row[0]) if row else initial

    def save_paper_defaults(self, manifest, before, after, initial):
        from proxy.paper_config import settings
        with self._connect() as db, db:
            db.execute('BEGIN IMMEDIATE')
            active = db.execute('SELECT manifest_sha256 FROM instances JOIN default_instance USING(pair)').fetchone()
            row = db.execute('SELECT settings FROM paper_defaults WHERE manifest=?',(manifest,)).fetchone()
            if active != (manifest,) or (json.loads(row[0]) if row else initial) != before:
                raise ValueError('默认实例或初始化参数已变化，请刷新后重试')
            db.execute('INSERT OR REPLACE INTO paper_defaults VALUES(?,?)',(manifest,json.dumps(settings(after))))

    def migration_rows(self):
        """优先使用程序目录内的登记；旧全局库仅自动认领位于本程序目录内的配对。"""
        rows = self.rows()
        old = Path(os.environ.get('LOCALAPPDATA') or Path.home())/'Guanheng/QmtProxyManager/instances.sqlite3'
        if not rows and old.is_file() and old.resolve() != self.file.resolve():
            from contextlib import closing
            with closing(sqlite3.connect(old.resolve().as_uri()+'?mode=ro', uri=True)) as db:
                rows = [r for r in db.execute('SELECT pair,qmt,model FROM instances')
                        if Path(r[0]).is_relative_to(self.file.parent.parent)]
        valid = []
        for row in rows:
            try:
                verify_manifest(Path(row[0]))
                summary(Path(row[0]))
            except (OSError, ValueError, KeyError, TypeError):
                continue
            valid.append(row)
        return valid


def account_profile(profile, account_id, environment):
    """以账号和环境生成账户绑定，生成账户范围的 Agent。"""
    if environment not in ('simulation', 'live') or not account_id:
        raise ValueError('请选择账户环境并填写完整账户标识')
    base = json.loads(profile.read_text(encoding='utf-8-sig'))
    if any(key in base for key in ('account_binding', 'trade_binding')) or base.get('writes_enabled'):
        raise ValueError('自定义交易配置已经指定账户，请清空附加资金账号栏')
    extra = json.loads((ADAPTER/'proxy/account-reports.readonly.example.json').read_bytes())
    for key in ('trade_binding', 'account_binding'):
        extra[key].update(account_id=account_id, account_environment=environment)
    ops = base['operations'] + extra.pop('operations') + list(trade_mode.WRITE_OPERATIONS)
    base.update(extra)
    base.update(operations=list(dict.fromkeys(ops)), writes_enabled=True)
    return base


def new_pair(pair, sdk_python, license_file, profile, listen, server_name, port, account_id='', environment=None, *, approved_profile=None):
    """使用现场解释器采集 SDK；输出路径由 pair 冻结，所以在最终私有目录中生成。"""
    if pair.exists() or not pair.is_absolute() or not pair.parent.is_dir():
        raise ValueError('请选择已有父目录下全新的绝对配对路径')
    if not sdk_python.is_file() or not license_file.is_file() or not profile.is_file():
        raise ValueError('请填写实际的 QMT 解释器、许可证和配置文件')
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    with TemporaryDirectory(dir=pair.parent, prefix='.qmt-sdk-') as tmp:
        from proxy.identity import new_file
        # 向导显示过的能力配置作为本次输入快照，避免慢速 SDK 采集期间权限发生变化。
        raw = approved_profile if approved_profile is not None else profile.read_bytes()
        profile = Path(tmp)/'selected-profile.json'
        new_file(profile, raw)
        custom_binding = json.loads(raw).get('trade_binding')
        if custom_binding and environment is not None and custom_binding.get('account_environment') != environment:
            raise ValueError('所选账户环境与能力配置中的账户绑定不一致，请核对后再生成配对。')
        if account_id:
            value = account_profile(profile, account_id, 'simulation' if environment is None else environment)
            profile = Path(tmp)/'profile.json'
            new_file(profile,json.dumps(value,ensure_ascii=True).encode())
        sdk = Path(tmp)/'sdk.json'
        subprocess.run([str(sdk_python), '-I', '-B', str(ROOT/'scripts/qmt_sdk_manifest.py'),
                        '--output', str(sdk)], check=True, creationflags=flags)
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
    return {'local_paper': 'paper_broker' in channel['profile'], 'route_id': config['source_id'],
            'binding': (channel['profile'].get('trade_binding') or {}).get('binding_id'),
            'environment': (channel['profile'].get('trade_binding') or {}).get('account_environment'),
            'trade_unavailable': trade_mode.unavailable_reason(channel['profile']),
            'operations': channel['profile']['operations']}
