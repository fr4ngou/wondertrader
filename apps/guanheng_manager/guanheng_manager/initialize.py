"""初始化基础服务并升级本机原生监控登录格式。只在管理器停止后运行。"""

from contextlib import closing
from pathlib import Path
import re
from secrets import token_hex, token_urlsafe
import sqlite3

from .configuration import COLLECTION, data_calendar, initialize_settings
from .guardian import process_identity
from .state import ROOT, Store, lease, private_dir, private_root, read, write, wt_api_password, wt_digest


def _group_slots(primary):
    return ','.join([primary, *(f'{primary}_{i:02}' for i in range(1, 9))])


def _monitor(root, path, factory):
    # 由 wtpy 建表和登记用户，传入与原生控制台相同的 API 参数。
    native = factory(str(root / 'wt-monitor/data.db'))
    with closing(native.get_db()) as db:
        if not path.exists():
            if db.execute('SELECT EXISTS(SELECT 1 FROM users) OR EXISTS(SELECT 1 FROM groups) '
                          'OR EXISTS(SELECT 1 FROM schedules)').fetchone()[0]:
                raise ValueError('WT 监控已有用户或任务，请先在 WT 策略服务登记已有登录材料')
            write(path, dict(loginid='gh_' + token_hex(8), password=token_urlsafe(32),
                             group_id='guanheng', password_format='console'), private=True)
        account = read(path)
        if native.get_user(account['loginid']) is None:
            native.add_user(dict(loginid=account['loginid'], passwd=wt_api_password(account),
                                 name='Guanheng', role='observer', iplist='127.0.0.1',
                                 products=_group_slots(account['group_id']), remark='Local monitor'), 'guanheng')


def _reserve_groups(root, account, registry):
    # Only add unused names on an untouched, locally provisioned monitor account.
    database = root/'wt-monitor/data.db'
    if (account.get('group_id') != 'guanheng' or not re.fullmatch(r'gh_[0-9a-f]{16}', account.get('loginid',''))
            or not database.is_file() or database.is_symlink()):
        return
    if registry and registry.is_file():
        unit = read(registry).get('wt_monitor', {})
        birth = process_identity(unit.get('pid'), expected_created=unit.get('created_at'))
        if birth and birth == unit.get('created_at'):
            return
    with closing(sqlite3.connect(database.as_uri()+'?mode=rw', uri=True)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        columns = {row[1] for row in db.execute('PRAGMA table_info(users)')}
        if not {'products', 'role', 'createby', 'passwd'} <= columns:
            return
        login = account['loginid']
        row = db.execute("SELECT products FROM users WHERE loginid=? AND role='observer' "
                         "AND createby='guanheng' AND passwd=?", (login, wt_digest(login+wt_api_password(account)))).fetchone()
        if row != ('guanheng',):
            return
        taken = {r[0].lower() for r in db.execute('SELECT groupid FROM groups UNION SELECT appid FROM schedules')}
        names = ['guanheng'] + [g for g in _group_slots('guanheng').split(',')[1:] if g not in taken]
        db.execute('UPDATE users SET products=? WHERE loginid=?', (','.join(names), login))


def _upgrade_monitor(store, path, version, registry):
    account = read(path)
    login = account.get('loginid', '')
    if not re.fullmatch(r'gh_[0-9a-f]{16}', login) or account.get('password_format') == 'api':
        return False
    password = account['password']
    posted = wt_digest(password)
    if 'password_format' not in account:
        # WtMonSvr 启动时将账号载入内存，退出启动器后仍可能独立运行。
        if registry and registry.is_file():
            unit = read(registry).get('wt_monitor', {})
            birth = process_identity(unit.get('pid'), expected_created=unit.get('created_at'))
            if birth and birth == unit.get('created_at'):
                raise RuntimeError('请先在观衡停止 WtMonSvr，再升级登录格式')
        # 只转换旧版初始化程序登记的账号。核对原值，避免覆盖后来手工改过的密码。
        database = store.root / 'wt-monitor/data.db'
        if not database.is_file() or database.is_symlink():
            raise ValueError('缺少本机 WT 监控库，请核对已有部署')
        with closing(sqlite3.connect(database.as_uri() + '?mode=rw', uri=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT passwd FROM users WHERE loginid=? AND createby=?',
                             (login, 'guanheng')).fetchone()
            expected = wt_digest(login + posted)
            if row == (wt_digest(login + password),):
                db.execute("UPDATE users SET passwd=?,modifyby=?,modifytime=datetime('now','localtime') "
                           "WHERE loginid=?", (expected, 'guanheng', login))
            elif row != (expected,):
                raise ValueError('本机 WT 登录材料与已登记账号不一致，未修改密码')
        account.pop('allow_group_control', None)
        write(path, account | {'password_format': 'console'}, private=True)
    # 如果上次在改库、写入凭据或发布之间中断，重跑初始化时补齐发布。
    monitor = store.config / str(version) / 'native_wt_monitor_config.json'
    return read(monitor).get('password') != posted


def provision(store, helper, factory, *, registry=None):
    version, current = store.current()
    config = current.copy()
    default_calendar = Path(config['storage_root']) / 'calendar/calendar.json'
    if Path(config['calendar_file']) in {default_calendar, ROOT / 'build/calendar.json'}:
        config['calendar_file'] = data_calendar(config['storage_root'], config['calendar_file'])
    folder = store.root / 'defaults'
    private_dir(folder)
    writer = folder / 'writer.json'
    observation = folder / 'observation.json'
    credentials = folder / 'wt-login.json'
    if not config['observation_config']:
        if not observation.exists():
            write(observation, {'data_root': str(store.root / 'observations')})
        config['observation_config'] = str(observation)
    runtime = ROOT / 'build/wt-native/runtime'
    if not config['collection_config']:
        if not writer.exists():
            write(writer, dict(COLLECTION, binaries=str(runtime), data_helper=str(helper)))
        config['collection_config'] = str(writer)
        config['collection_enabled'] = True
    # 历史服务仍可读取旧版本的配置，升级时只派生一份新配置。
    derived = {}
    source = Path(config['collection_config'])
    if source.is_file() and (source == writer or source.is_relative_to(store.config)):
        spec = read(source)
        if Path(spec.get('binaries', '')) == ROOT / 'build/qmt-adapters/runtime':
            derived['collection_config'] = dict(spec, binaries=str(runtime))
    republish = False
    if not config['wt_credentials_file']:
        _monitor(store.root, credentials, factory)
        config['wt_credentials_file'] = str(credentials)
    if Path(config['wt_credentials_file']) == credentials:
        republish = _upgrade_monitor(store, credentials, version, registry)
        _reserve_groups(store.root, read(credentials), registry)
    if republish or config != current or derived:
        return store.publish(config, version, initializing=True, derived=derived)
    return version


def initialize(root: Path):
    from .connections import adapter_imports
    adapter_imports()
    from native_runtime import check_wheel, library, wheel_dir
    check_wheel('WtMsgQue', 'WtDtHelper')
    from wtpy.monitor.DataMgr import DataMgr

    root.mkdir(parents=True, exist_ok=True)
    helper = wheel_dir() / library('WtDtHelper')
    private = private_root(root)
    with lease(private / 'app.lock') as lock:
        if lock is None:
            raise RuntimeError('请先从托盘退出观衡启动器，再初始化基础服务')
        store = Store(root)
        provision(store, helper, DataMgr, registry=private / 'services.json')
        version = initialize_settings(store)
        print('Guanheng manager config:', root, 'version', version)
