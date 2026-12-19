"""管理器的本机目录清单和沿原配对入口执行的安装向导。"""
from contextlib import ExitStack, closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import uuid

from proxy import trade_mode, trade_route
from proxy.collection_profile import collection_symbols
from proxy.manifest import PairManifestChanged, verify_manifest

ADAPTER = Path(__file__).resolve().parents[1]
ROOT = ADAPTER.parents[1]
BASE_PROFILE = ADAPTER / 'proxy' / 'readonly.example.json'


def working_root(root):
    """发行包沿用就地配置，从源码启动时把状态放进工程 build。"""
    return root if (root / 'SHA256.json').is_file() else root / 'build/qmt-proxy-local'


def _legacy_work_dir(settings):
    if settings.get('storage_root'):
        work = Path(settings['storage_root']) / 'work'
    else:
        work = Path(settings.get('work') or '')
    if not work.is_absolute():
        raise ValueError('无法核实旧采集工作区，请检查旧版采集配置')
    return work.resolve()


def _legacy_writer_exited(pid):
    # 旧版状态没有进程创建时间。仅当 PID 不存在或内核确认退出时允许交接。
    if type(pid) is not int or not 0 < pid <= 0xffffffff:
        return False
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER
        try:
            return kernel.WaitForSingleObject(handle, 0) == 0
        finally:
            kernel.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except (PermissionError, OverflowError):
            return False
    return False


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
            db.execute(
                'CREATE TABLE IF NOT EXISTS managed_instances('
                'instance_id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, '
                'pair TEXT UNIQUE NOT NULL, qmt TEXT NOT NULL, model TEXT NOT NULL, '
                'sdk TEXT NOT NULL DEFAULT "", license TEXT NOT NULL DEFAULT "", '
                'start_with_manager INTEGER NOT NULL DEFAULT 1, '
                'auto_restart_guard INTEGER NOT NULL DEFAULT 1, '
                'sort_order INTEGER NOT NULL DEFAULT 0, created_at_ms INTEGER NOT NULL)'
            )
            db.execute(
                'CREATE TABLE IF NOT EXISTS manager_preferences('
                'key TEXT PRIMARY KEY, value_json TEXT NOT NULL)'
            )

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

    def registered_manifest(self, pair):
        key = os.path.normcase(str(Path(pair).resolve(strict=True)))
        with self._connect() as db:
            row = db.execute('SELECT manifest_sha256 FROM instances WHERE pair=?', (key,)).fetchone()
        if not row or not row[0]:
            raise PairManifestChanged('找不到配对的登记摘要，请使用「切换绑定配对目录」重新登记')
        return row[0]

    def refresh_manifest(self, pair, expected, digest):
        pair = Path(pair).resolve(strict=True)
        verify_manifest(pair)
        if not self.matches(pair, digest):
            raise ValueError('配对清单已变化，请重新核验')
        with self._connect() as db:
            result = db.execute('UPDATE instances SET manifest_sha256=? WHERE pair=? AND manifest_sha256=?',
                                (digest, os.path.normcase(str(pair)), expected))
            if result.rowcount != 1:
                raise ValueError('配对登记已变化，请刷新实例后重试')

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

    def list_managed(self):
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                'SELECT * FROM managed_instances ORDER BY sort_order ASC, created_at_ms ASC'
            ).fetchall()
        return [dict(row) for row in rows]

    def get_managed(self, instance_id):
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM managed_instances WHERE instance_id=?', (instance_id,)).fetchone()
        return dict(row) if row else None

    def add_managed(self, *, name, role, pair, qmt='', model='', sdk='', license_file='',
                    start_with_manager=True, auto_restart_guard=True, instance_id=None, sort_order=None):
        if role not in ('business', 'collection'):
            raise ValueError('实例类型必须为 business 或 collection')
        pair_path = Path(pair).resolve(strict=True)
        verify_manifest(pair_path)
        key = os.path.normcase(str(pair_path))
        digest = sha256((pair_path / 'pair.json').read_bytes()).hexdigest()
        inst_id = (instance_id or '').strip() or uuid.uuid4().hex[:12]
        now_ms = int(time.time() * 1000)
        with self._connect() as db, db:
            db.execute('BEGIN IMMEDIATE')
            if sort_order is None:
                cur_max = db.execute('SELECT COALESCE(MAX(sort_order), -1) FROM managed_instances').fetchone()[0]
                sort_order = int(cur_max) + 1
            db.execute('INSERT OR REPLACE INTO instances VALUES (?,?,?,?)', (key, str(qmt), str(model), digest))
            db.execute(
                'INSERT INTO managed_instances('
                'instance_id, name, role, pair, qmt, model, sdk, license, '
                'start_with_manager, auto_restart_guard, sort_order, created_at_ms) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (
                    inst_id, str(name).strip() or inst_id, role, str(pair_path),
                    str(qmt), str(model), str(sdk), str(license_file),
                    1 if start_with_manager else 0, 1 if auto_restart_guard else 0,
                    int(sort_order), now_ms,
                ),
            )
            if not db.execute('SELECT 1 FROM default_instance WHERE slot=1').fetchone():
                db.execute(
                    'INSERT INTO default_instance VALUES(1,?,?,?,1)',
                    (key, str(sdk), str(license_file)),
                )
        return self.get_managed(inst_id)

    def update_managed(self, instance_id, **fields):
        allowed = {'name', 'qmt', 'model', 'sdk', 'license', 'start_with_manager', 'auto_restart_guard', 'sort_order'}
        updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
        if not updates:
            return self.get_managed(instance_id)
        for bool_key in ('start_with_manager', 'auto_restart_guard'):
            if bool_key in updates:
                updates[bool_key] = 1 if updates[bool_key] else 0
        with self._connect() as db, db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT * FROM managed_instances WHERE instance_id=?', (instance_id,)).fetchone()
            if not current:
                raise KeyError(f'未找到实例: {instance_id}')
            assignments = ', '.join(f'{col}=?' for col in updates)
            db.execute(
                f'UPDATE managed_instances SET {assignments} WHERE instance_id=?',
                [*updates.values(), instance_id],
            )
            if {'qmt', 'model'} & updates.keys():
                row = db.execute('SELECT pair, qmt, model FROM managed_instances WHERE instance_id=?', (instance_id,)).fetchone()
                db.execute('UPDATE instances SET qmt=?, model=? WHERE pair=?',
                           (row[1], row[2], os.path.normcase(row[0])))
        return self.get_managed(instance_id)

    def remove_managed(self, instance_id):
        with self._connect() as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT pair FROM managed_instances WHERE instance_id=?', (instance_id,)).fetchone()
            if not row:
                return False
            pair_norm = os.path.normcase(str(Path(row['pair']).resolve()))
            db.execute('DELETE FROM managed_instances WHERE instance_id=?', (instance_id,))
            db.execute('DELETE FROM instances WHERE pair=?', (pair_norm,))
            default_row = db.execute('SELECT pair FROM default_instance WHERE slot=1').fetchone()
            if default_row and os.path.normcase(default_row['pair']) == pair_norm:
                db.execute('DELETE FROM default_instance WHERE slot=1')
        return True

    def rebind_managed_pair(self, instance_id, new_pair, *, qmt=None, model=None):
        """在单一事务中把托管实例切换到新的已核验配对目录，并清理旧配对在 instances 表中的残留行。"""
        pair_path = Path(new_pair).resolve(strict=True)
        verify_manifest(pair_path)
        new_norm = os.path.normcase(str(pair_path))
        digest = sha256((pair_path / 'pair.json').read_bytes()).hexdigest()
        with self._connect() as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.row_factory = sqlite3.Row
            current = db.execute('SELECT * FROM managed_instances WHERE instance_id=?', (instance_id,)).fetchone()
            if not current:
                raise KeyError(f'未找到实例: {instance_id}')
            conflict = db.execute(
                'SELECT instance_id FROM managed_instances WHERE pair=? AND instance_id!=?',
                (str(pair_path), instance_id),
            ).fetchone()
            if conflict:
                raise ValueError('该配对目录已被其他托管实例绑定')
            old_pair_norm = os.path.normcase(str(Path(current['pair']).resolve()))
            eff_qmt = current['qmt'] if qmt is None else str(qmt)
            eff_model = current['model'] if model is None else str(model)
            if old_pair_norm != new_norm:
                db.execute('DELETE FROM instances WHERE pair=?', (old_pair_norm,))
                default_row = db.execute('SELECT pair, sdk, license FROM default_instance WHERE slot=1').fetchone()
                if default_row and os.path.normcase(default_row['pair']) == old_pair_norm:
                    db.execute('INSERT OR REPLACE INTO default_instance VALUES(1,?,?,?,1)',
                               (new_norm, default_row['sdk'], default_row['license']))
            db.execute('INSERT OR REPLACE INTO instances VALUES (?,?,?,?)',
                       (new_norm, eff_qmt, eff_model, digest))
            db.execute('UPDATE managed_instances SET pair=?, qmt=?, model=? WHERE instance_id=?',
                       (str(pair_path), eff_qmt, eff_model, instance_id))
        return self.get_managed(instance_id)

    def get_preferences(self):
        defaults_map = {
            'theme': 'light',
            'default_qmt_dir': r'C:\gjzqqmt',
        }
        with self._connect() as db:
            for k, v in db.execute('SELECT key, value_json FROM manager_preferences'):
                if k in defaults_map:
                    defaults_map[k] = json.loads(v)
        return defaults_map

    def save_preferences(self, patch):
        allowed = {'theme', 'default_qmt_dir'}
        with self._connect() as db, db:
            db.execute('BEGIN IMMEDIATE')
            for k, v in patch.items():
                if k not in allowed:
                    continue
                if k == 'theme' and v not in ('light', 'dark', 'system'):
                    raise ValueError('界面皮肤仅支持 light / dark / system')
                db.execute('INSERT OR REPLACE INTO manager_preferences VALUES (?,?)',
                           (k, json.dumps(v, ensure_ascii=False)))
        return self.get_preferences()

    def migrate_legacy(self, state_root):
        """仅迁入旧版配对。封存旧采集登记，不启用旧 Writer 或改动历史数据。"""
        from .runtime import _lease

        state_root = Path(state_root)
        with ExitStack() as locks:
            if not locks.enter_context(_lease(state_root / '.legacy-migration.lock')):
                raise RuntimeError('正在迁移旧版配对，请稍后重试')
            return self._migrate_legacy(state_root, locks)

    def _migrate_legacy(self, state_root, locks):
        from .runtime import ProxyRuntime, _lease, _load

        col_json = state_root / 'collection' / 'collection.json'
        managed = self.list_managed()
        with self._connect() as db:
            completed = db.execute("SELECT value_json FROM manager_preferences WHERE key='legacy_migration_completed'").fetchone()
            if completed and completed[0] == 'true':
                return managed
            retired = db.execute("SELECT 1 FROM manager_preferences WHERE key='legacy_collection_retired'").fetchone()
            legacy = _load(col_json) if not retired and col_json.is_file() else {}
            old_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='collection_configs'").fetchone()
            settings = []
            if old_table:
                settings.extend(json.loads(row[0]) for row in db.execute('SELECT settings_json FROM collection_configs'))
        if legacy:
            settings.append(legacy)
        for work in {_legacy_work_dir(item) for item in settings}:
            if work.is_dir():
                if not locks.enter_context(_lease(work / 'collection.lock')):
                    raise RuntimeError('旧采集工作区仍被占用，请先停止旧采集和自启任务后再升级')
                status = _load(work / 'quote-factory' / 'quotefactory.status.json')
                if (status and (status.get('pid') or status.get('state') != 'stopped')
                        and not _legacy_writer_exited(status.get('pid'))):
                    raise RuntimeError('尚未核实旧 QuoteFactory 进程已退出，请先停止旧采集后再升级')

        seen_pairs = {os.path.normcase(str(Path(row['pair']).resolve())) for row in managed if row.get('pair')}
        default_row = self.default()
        candidates = []
        if default_row:
            candidates.append(default_row)
        for row in self.migration_rows():
            candidates.append((row[0], row[1], row[2], '', '', '', 0))
        planned = []
        for item in candidates:
            pair_raw, qmt, model = item[0], item[1], item[2]
            sdk = item[4] if len(item) > 4 else ''
            license_file = item[5] if len(item) > 5 else ''
            try:
                pair_path = Path(pair_raw).resolve(strict=True)
                frozen = verify_manifest(pair_path, retain=('proxy.json',))
            except (OSError, ValueError):
                continue
            norm = os.path.normcase(str(pair_path))
            if norm in seen_pairs:
                continue
            seen_pairs.add(norm)
            cfg = json.loads(frozen['proxy.json'])
            profile = (cfg.get('channel') or {}).get('profile') or {}
            role = 'collection' if collection_symbols(profile) is not None else 'business'
            route_plan = None
            if role == 'business' and not trade_route.is_legacy_paper_only(profile) and not trade_route.route_file(pair_path).is_file():
                # 直到路由和实例登记均落盘，旧 Proxy 都不能启动或派发新的交易命令。
                locks.enter_context(ProxyRuntime(pair_path).maintain_pair())
                if verify_manifest(pair_path, retain=('proxy.json',)) != frozen:
                    raise PairManifestChanged('旧配对在迁移前已变化，请重试')
                if not trade_route.route_file(pair_path).is_file():
                    initial_mode = 'local_paper'
                    trade_db_path = pair_path / 'trade.sqlite3'
                    if 'paper_broker' not in profile and trade_db_path.is_file():
                        with closing(sqlite3.connect(trade_db_path.as_uri() + '?mode=ro', uri=True)) as tdb:
                            if (tdb.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trade_mode_changes'").fetchone()
                                    and trade_mode.enabled(tdb, cfg.get('source_id', ''))):
                                if (tdb.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='commands'").fetchone()
                                        and tdb.execute('SELECT 1 FROM commands WHERE phase IN (2, 5) AND reconciled=0 LIMIT 1').fetchone()):
                                    raise RuntimeError('旧库仍有未核清的交易命令，请先在旧版核对后再升级')
                                initial_mode = 'qmt_counter'
                    route_plan = (initial_mode, profile.get('paper_broker'))
            default_name = '全推行情网关' if role == 'collection' else f'业务主通道 {len(seen_pairs)}'
            planned.append((pair_path, role, route_plan, default_name, qmt, model, sdk, license_file))

        for pair_path, role, route_plan, default_name, qmt, model, sdk, license_file in planned:
            if route_plan is not None:
                initial_mode, paper_seed = route_plan
                trade_route.write_route(pair_path, initial_mode, paper_broker=paper_seed)
            self.add_managed(
                name=default_name,
                role=role,
                pair=pair_path,
                qmt=qmt or '',
                model=model or ('WT_QMT_COLLECTION' if role == 'collection' else 'WT_QMT_PROXY'),
                sdk=sdk or '',
                license_file=license_file or '',
                start_with_manager=True,
                auto_restart_guard=True,
            )

        if legacy:
            try:
                col_pair = Path(legacy['pair']).resolve(strict=True)
                verify_manifest(col_pair)
                profile = _load(col_pair / 'proxy.json')['channel']['profile']
                register = os.path.normcase(str(col_pair)) not in seen_pairs and collection_symbols(profile) is not None
            except (OSError, ValueError, KeyError):
                return self.list_managed()
            if register:
                self.add_managed(
                    name='全推行情网关', role='collection', pair=col_pair, qmt='',
                    model=legacy.get('model') or 'WT_QMT_COLLECTION',
                    start_with_manager=False, auto_restart_guard=True,
                )
        with self._connect() as db, db:
            if old_table:
                db.execute('ALTER TABLE collection_configs RENAME TO legacy_collection_configs')
            if legacy:
                db.execute("INSERT OR IGNORE INTO manager_preferences VALUES ('legacy_collection_retired', 'true')")
            db.execute("INSERT OR IGNORE INTO manager_preferences VALUES ('legacy_migration_completed', 'true')")
        return self.list_managed()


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


def default_sdk_python(qmt_dir):
    qmt = Path(qmt_dir)
    for candidate in (
        qmt / 'bin.x64' / 'pythonw.exe',
        qmt / 'bin.x64' / 'python.exe',
        qmt / 'python.exe',
    ):
        if candidate.is_file():
            return candidate
    return qmt / 'bin.x64' / 'pythonw.exe'


def default_license_file(explicit=None):
    if explicit and Path(explicit).is_file():
        return Path(explicit)
    for candidate in (
        ADAPTER / 'distribution' / 'CPYTHON-3.6.8-LICENSE.txt',
        ROOT / 'LICENSE',
    ):
        if candidate.is_file():
            return candidate
    raise ValueError('未找到 CPYTHON-3.6.8-LICENSE.txt 许可证文件')


def collect_sdk(output, qmt_dir, sdk_python=None, sdk_collector=None):
    if sdk_collector is not None:
        sdk_collector(output, Path(qmt_dir), sdk_python)
        return
    py = Path(sdk_python) if sdk_python else default_sdk_python(qmt_dir)
    if not py.is_file():
        raise ValueError(f'未找到 QMT 配套 Python 解释器：{py}')
    subprocess.run([str(py), '-I', '-B', str(ROOT / 'scripts/qmt_sdk_manifest.py'), '--output', str(output)],
                   check=True, creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)


def create_pair_with_collector(pair, *, qmt_dir, approved_profile_dict, listen='127.0.0.1',
                               server_name='localhost', port=18443, sdk_python=None,
                               license_file=None, sdk_collector=None, pair_creator=None):
    """为新建实例采集 QMT SDK 元数据并生成隔离配对目录（支持测试注入 mock collector）。"""
    pair = Path(pair)
    if pair.exists() or not pair.is_absolute():
        raise ValueError('请选择全新的绝对配对目录路径')
    pair.parent.mkdir(parents=True, exist_ok=True)
    lic = default_license_file(license_file)
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    with TemporaryDirectory(dir=pair.parent, prefix='.qmt-sdk-') as tmp:
        from proxy.identity import new_file
        profile_path = Path(tmp) / 'profile.json'
        new_file(profile_path, json.dumps(approved_profile_dict, ensure_ascii=True).encode('utf-8'))
        sdk_path = Path(tmp) / 'sdk.json'
        collect_sdk(sdk_path, qmt_dir, sdk_python, sdk_collector)
        if pair_creator is not None:
            pair_creator(
                pair=pair,
                sdk_path=sdk_path,
                license_file=lic,
                profile_dict=approved_profile_dict,
                listen=listen,
                server_name=server_name,
                port=port,
            )
        else:
            cmd = [
                sys.executable, '-B', str(ADAPTER / 'qmt_proxy.py'), 'pair',
                '--sdk', str(sdk_path), '--license', str(lic), '--profile', str(profile_path),
                '--out', str(pair), '--listen-host', listen, '--server-name', server_name,
                '--port', str(port),
            ]
            if os.name == 'nt':
                cmd.append('--interactive-logon')
            result = subprocess.run(cmd, capture_output=True, creationflags=flags)
            if result.returncode:
                diagnostic = result.stderr.decode('utf-8', 'replace').strip().splitlines()
                raise ValueError('配对失败：' + (diagnostic[-1] if diagnostic else str(result.returncode)))
    verify_manifest(pair)
    return pair


def summary(pair):
    config = json.loads((pair/'proxy.json').read_bytes())
    channel = config['channel']
    route = trade_route.read_route(pair)
    return {'local_paper': route['mode'] == 'local_paper' if route else ('paper_broker' in channel['profile']),
            'route_mode': route['mode'] if route else ('local_paper' if 'paper_broker' in channel['profile'] else 'qmt_counter'),
            'route_managed': route is not None,
            'legacy_paper_only': trade_route.is_legacy_paper_only(channel['profile']),
            'route_id': config['source_id'],
            'binding': (channel['profile'].get('trade_binding') or {}).get('binding_id'),
            'environment': (channel['profile'].get('trade_binding') or {}).get('account_environment'),
            'trade_unavailable': trade_mode.unavailable_reason(channel['profile']),
            'operations': channel['profile']['operations']}
