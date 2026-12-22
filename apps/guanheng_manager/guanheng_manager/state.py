"""部署的私有状态和原子发布的派生配置。"""

from contextlib import closing, contextmanager
from hashlib import md5, sha256
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from tempfile import NamedTemporaryFile
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[3]
WT_SESSIONS = ROOT / 'dist/common/sessions.json'
SERVICES = ('wt_monitor', 'web', 'observation', 'collection')
GUARDIAN_MAX_RETRY_SECONDS = 300
ROLES = ('business', 'fullpush', 'strategy')
IDENTIFIER = re.compile(r'[A-Za-z0-9_+-][A-Za-z0-9_.+-]{0,127}', re.ASCII)
PUBLIC_ACCESS_DEFAULTS = {'public_origin': '', 'public_proxy_port': 18121}
HTTPS_ORIGIN = re.compile(r'https://(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::([0-9]{1,5}))?/?', re.ASCII | re.I)
DNS_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')


class Conflict(ValueError):
    pass


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value) or value.endswith('.'):
        raise ValueError('无效编号')
    if value.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'{p}{i}' for p in ('COM', 'LPT') for i in range(1, 10))}:
        raise ValueError('无效编号')
    return value


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def wt_digest(value):
    # wtpy 原生控制台的登录协议。派生值也能直接用于 API 登录，必须按私密材料保存。
    return md5(value.encode('utf-8'), usedforsecurity=False).hexdigest()


def wt_api_password(account):
    # 旧的手工凭据已是 API 入参，不能再转换一次。
    mode = account.get('password_format', 'api')
    if mode == 'console':
        return wt_digest(account['password'])
    if mode == 'api':
        return account['password']
    raise ValueError('WtMonSvr 登录材料的密码格式无效')


def _write(path, content, private=False):
    if private and os.name == 'nt':
        from guanheng_qmt_shm.private_files import write_private_new
        stage = path.with_name(f'.{uuid4().hex}.tmp')
        try:
            write_private_new(stage, content)
            os.replace(stage, path)
        finally:
            stage.unlink(missing_ok=True)
        return
    with NamedTemporaryFile(dir=path.parent, prefix='.', delete=False) as stream:
        stage = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(stage, path)
        finally:
            stage.unlink(missing_ok=True)


def write(path, value, private=False):
    _write(path, encode(value), private)


def private_dir(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError('私有目录不可使用符号链接')
    if os.name == 'nt':
        from guanheng_qmt_shm.private_files import create_private_control_directory
        if not path.is_dir():
            create_private_control_directory(path, inherit=True)
    else:
        path.mkdir(mode=0o700, exist_ok=True)
        if path.stat().st_mode & 0o077:
            raise PermissionError(f'目录需要用户专用权限 0700 {path}')


def private_root(root, mock=False):
    name = sha256(os.path.normcase(str(root)).encode()).hexdigest()[:24]
    if os.name == 'nt':
        base = Path(os.environ['LOCALAPPDATA']) / 'Guanheng' / 'GuanhengManager'
    else:
        base = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'guanheng-manager'
    if mock:
        base = root / '.mock-private'
    base.parent.mkdir(parents=True, exist_ok=True)
    private_dir(base)
    directory = base / name
    private_dir(directory)
    return directory


@contextmanager
def lease(path):
    with path.open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield None
                return
        else:
            import fcntl
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield None
                return
        yield lock


def defaults(root):
    py = 'Scripts/python.exe' if os.name == 'nt' else 'bin/python'
    build = ROOT / 'build'
    market_data = Path(r'D:\market-data') if os.name == 'nt' else root.parent / 'market-data'
    return {
        'web_port': 18120, 'wt_monitor_port': 8080,
        **PUBLIC_ACCESS_DEFAULTS,
        'guardian_base_seconds': 2, 'guardian_max_seconds': GUARDIAN_MAX_RETRY_SECONDS,
        'guardian_healthy_seconds': 60, 'theme': 'system',
        'autostart_services': ['web'],
        'web_python': str(build / 'guanheng/.venv' / py),
        'wt_python': str(build / 'wtpy' / py),
        'strategy_root': str(ROOT / 'strategies'),
        'static_directory': str(build / 'guanheng/dist'),
        'client_stubs': str(build / 'qmt-stubs'),
        'wt_credentials_file': '',
        'allow_group_control': True,
        'observation_config': '',
        'storage_root': str(market_data),
        'backtest_archive_root': str(build / 'backtests'),
        'collection_config': '',
        'collection_enabled': False,
        'calendar_file': str(market_data / 'calendar/calendar.json'),
        'archive_receipts_dir': '',
        'connections': {},
        'strategies': {},
    }


def absolute(value, name):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError(f'{name} 需要绝对路径')
    # Preserve the executable symlink so Python finds the selected venv.
    if name in {"web_python", "wt_python"}:
        return os.path.abspath(value)
    return str(Path(value).resolve())


def normalize_public_origin(value):
    if not value:
        return ''
    error = 'public_origin 需要公网 HTTPS 地址，且只能包含主机和可选端口'
    match = HTTPS_ORIGIN.fullmatch(value)
    if not match:
        raise ValueError(error)
    host = match[1].lower()
    port = int(match[2]) if match[2] is not None else 443
    if not 1 <= port <= 65535:
        raise ValueError(error)
    try:
        address = ip_address(host.strip('[]'))
    except ValueError:
        labels = host.split('.')
        if (len(host) > 253 or len(labels) < 2 or labels[-1] == 'localhost'
                or re.fullmatch(r'(?:[0-9]+|0x[0-9a-f]+)', labels[-1])
                or any(not DNS_LABEL.fullmatch(label) for label in labels)):
            raise ValueError(error) from None
    else:
        if (host.startswith('[') != (address.version == 6) or address.is_loopback or address.is_unspecified
                or getattr(address, 'ipv4_mapped', None)):
            raise ValueError(error)
        host = f'[{address}]' if address.version == 6 else str(address)
    return f'https://{host}' + (f':{port}' if port != 443 else '')


def validate(value, root):
    template = defaults(root)
    if not isinstance(value, dict) or value.keys() - template.keys():
        raise ValueError('未知配置字段')
    out = template | value
    for key, initial in template.items():
        if type(out[key]) is not type(initial):
            raise ValueError(f'{key} 字段类型有误')
        if isinstance(initial, str) and key not in {'theme', 'public_origin'} and out[key]:
            out[key] = absolute(out[key], key)
    ports = [out[f'{service}_port'] for service in ('web', 'wt_monitor')]
    if any(not 1 <= port <= 65535 for port in ports) or len(set(ports)) != len(ports):
        raise ValueError('请为 Guanheng Server 和 WtMonSvr 设置不同的有效端口')
    out['public_origin'] = normalize_public_origin(out['public_origin'])
    proxy_port = out['public_proxy_port']
    if not 1 <= proxy_port <= 65535 or (out['public_origin'] and proxy_port in ports):
        raise ValueError('public_proxy_port 需要有效端口，启用时须与本机 Web 和 WtMonSvr 端口不同')
    if (not 1 <= out['guardian_base_seconds'] <= out['guardian_max_seconds'] <= 1800
            or not 2 <= out['guardian_healthy_seconds'] <= 3600):
        raise ValueError('Guardian 退避时间范围有误')
    if out['theme'] not in {'system', 'light', 'dark'}:
        raise ValueError('未知皮肤')
    if (any(not isinstance(service, str) or service not in SERVICES for service in out['autostart_services'])
            or len(set(out['autostart_services'])) != len(out['autostart_services'])):
        raise ValueError('无效的托管服务')
    if any(not out[key] for key in ('storage_root', 'strategy_root', 'web_python', 'wt_python')):
        raise ValueError('存储、策略部署和解释器路径不能为空')
    if (out['collection_enabled'] and out['archive_receipts_dir']
            and Path(out['archive_receipts_dir']) != Path(out['storage_root']) / 'history'):
        raise ValueError('受管采集的归档回执必须位于行情根目录的 history 下')
    for role, generation in out['connections'].items():
        if role not in ROLES or not re.fullmatch(r'[0-9a-f]{32}', identifier(generation)):
            raise ValueError('无效的连接登记')
        if not (root / 'connections' / role / generation / 'client.json').is_file():
            raise ValueError('本机未激活此连接')
    for group, row in out['strategies'].items():
        identifier(group)
        if not isinstance(row, dict) or set(row) != {'strategy_id', 'strategy_version', 'directory'}:
            raise ValueError('策略登记需要策略 ID、版本和相对目录')
        identifier(row['strategy_id'])
        identifier(row['strategy_version'])
        directory = Path(row['directory'])
        if directory.is_absolute() or '..' in directory.parts:
            raise ValueError('策略部署必须在策略目录下')
    return out


class Store:
    """完整配置集与 SQLite 当前版本指针同时提交。"""

    def __init__(self, root):
        self.root = root
        self.settings_path = root / 'guanheng.json'
        self.config = root / 'config'
        self.db = root / 'guanheng-manager.sqlite3'
        for path in ('config', 'connections', 'cache', 'logs', 'runs', 'wt-monitor', 'watchlist', 'observations'):
            (root / path).mkdir(parents=True, exist_ok=True)
        initial_catalog = ROOT / 'build/guanheng/security-catalog.json'
        destination = root / 'cache/security-catalog.json'
        if not destination.exists() and initial_catalog.is_file():
            _write(destination, initial_catalog.read_bytes())
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS versions (version INTEGER PRIMARY KEY, body BLOB NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK (id=1), version INTEGER NOT NULL)')
            db.execute('DROP TABLE IF EXISTS confirmed_runs')
        if self.current(optional=True) is None:
            self.publish(defaults(root), 0)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.db, timeout=10)) as db, db:
            db.execute('PRAGMA synchronous=FULL')
            yield db

    def current(self, optional=False):
        with self.connect() as db:
            row = db.execute('SELECT versions.version,body FROM versions JOIN settings USING(version)').fetchone()
        if row is None and optional:
            return None
        if row is None or not (self.config / str(row[0])).is_dir():
            raise RuntimeError('配置库与已发布配置不一致')
        data = json.loads(row[1])
        data.pop('manager_port', None)  # 旧版内部版本记录，原生启动器不再占用端口
        if data.get('guardian_max_seconds', 60) == 60:  # 原来保存的默认值。
            data['guardian_max_seconds'] = GUARDIAN_MAX_RETRY_SECONDS
        if 'allow_group_control' not in data:
            # 旧版本的实际授权只在已发布的监控配置里。升级时不扩大已有账号的权限。
            previous = self.config / str(row[0]) / 'native_wt_monitor_config.json'
            data['allow_group_control'] = not data['wt_credentials_file'] or (
                previous.is_file() and read(previous).get('allow_group_control') is True
            )
        return row[0], data

    def publish(self, value, previous, *, derived=None, from_file=False, initializing=False):
        from .configuration import document, save
        data = validate(value, self.root)
        stage = self.config / f'.{uuid4().hex}'
        stage.mkdir(mode=0o700)
        published = None
        original = None
        try:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT version FROM settings').fetchone()
                if previous != (row[0] if row else 0):
                    raise ValueError('配置版本已变化，请重新加载')
                version = previous + 1
                directory = self.config / str(version)
                if directory.exists():
                    # 只回收尚未暴露给服务的中断发布目录。
                    if db.execute('SELECT 1 FROM versions WHERE version=?', (version,)).fetchone():
                        raise RuntimeError('配置版本编号已使用')
                    shutil.rmtree(directory)
                for key, values in (derived or {}).items():
                    name = key + '.json'
                    write(stage / name, values)
                    data[key] = str(directory / name)
                self.derive(stage, directory, data, version)
                stage.rename(directory)
                published = directory
                if previous and not initializing and self.settings_path.exists():
                    old = json.loads(db.execute('SELECT body FROM versions WHERE version=?', (previous,)).fetchone()[0])
                    contents = read(self.settings_path)
                    if not from_file and contents != document(old):
                        raise ValueError('检测到 guanheng.json 外部修改，请重新启动服务端以加载')
                    if contents != document(data):
                        original = contents
                        save(self.settings_path, document(data))
                db.execute('INSERT INTO versions VALUES (?, ?)', (version, encode(data)))
                db.execute('INSERT INTO settings VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET version=excluded.version',
                           (version,))
            return version
        except BaseException:
            if original is not None:
                save(self.settings_path, original)
            if published is not None:
                shutil.rmtree(published, ignore_errors=True)
            raise
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def connection(self, config, role):
        if role in config['connections']:
            return self.root / 'connections' / role / config['connections'][role] / 'client.json'
        return None

    def derive(self, stage, directory, config, version):
        root = self.root
        roles = {role: self.connection(config, role) for role in ROLES}
        monitor = stage / 'native_wt_monitor_config.json'
        monitor_settings = {}
        if config['wt_credentials_file']:
            monitor_settings = read(Path(config['wt_credentials_file']))
            if (not isinstance(monitor_settings, dict) or monitor_settings.keys() -
                    {'loginid', 'password', 'group_id', 'allow_group_control', 'password_format'}):
                raise ValueError('WtMonSvr 本机登录材料字段无效')
            if any(not isinstance(monitor_settings.get(key), str) or not monitor_settings[key]
                   for key in ('loginid', 'password', 'group_id')):
                raise ValueError('WtMonSvr 本机登录材料不完整')
            identifier(monitor_settings['group_id'])
            monitor_settings['password'] = wt_api_password(monitor_settings)
            monitor_settings.pop('password_format', None)
        write(monitor, monitor_settings | {'endpoint': f"http://127.0.0.1:{config['wt_monitor_port']}",
                                            'allow_group_control': bool(monitor_settings) and config['allow_group_control']},
              private=True)
        receipts = config['archive_receipts_dir']
        if not receipts and config['collection_enabled']:
            receipts = str(Path(config['storage_root']) / 'history')
        web = {
            'strategy_root': config['strategy_root'], 'backtest_python': config['wt_python'],
            'online_python': config['wt_python'], 'backtest_archive_root': config['backtest_archive_root'],
            'market_data_config': str(directory / 'market_data.json'),
            'native_wt_monitor_config': str(directory / monitor.name) if monitor_settings else '',
            'watchlist_root': str(root / 'watchlist'), 'observation_root': str(root / 'observations'),
            'security_catalog_file': str(root / 'cache/security-catalog.json'),
            'qmt_client_stubs': config['client_stubs'], 'collection_enabled': config['collection_enabled'],
            'archive_receipts_dir': receipts, 'runs_root': str(root / 'runs'),
        }
        if roles['business']:
            web.update(qmt_market_client_config=str(roles['business']), account_source='qmt_proxy',
                       wondertrader_market_timeout_seconds=15)
        write(stage / 'guanheng.local.json', web)
        write(stage / 'collection.json', {'version': version, 'enabled': config['collection_enabled'],
                                           'client_config': str(roles['fullpush'] or ''),
                                           'client_stubs': config['client_stubs'],
                                           'storage_root': config['storage_root'],
                                           'runtime_dir': str(ROOT / 'build/quote-factory'),
                                           'receipts_dir': receipts,
                                           'calendar_file': config['calendar_file'],
                                           'quote_factory_config': config['collection_config']})
        write(stage / 'market_data.json', {'version': version, 'storage_root': config['storage_root'],
                                            'collection_enabled': config['collection_enabled'],
                                            'calendar_file': config['calendar_file'],
                                            'session_file': str(WT_SESSIONS)})
