"""同机部署时按当前业务配对补齐观衡启动参数，保留用户配置。"""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory


def _read(path):
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'{path.name} 应为 JSON 对象')
    return data


def _database(path):
    return closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True))


def _business(manager):
    registry = manager / 'instances.sqlite3'
    if not registry.is_file():
        raise ValueError('尚未建立 QMT Proxy 实例')
    with _database(registry) as db:
        rows = db.execute("SELECT instance_id, pair FROM managed_instances WHERE role='business'").fetchall()
        if len(rows) != 1:
            raise ValueError(f'找到 {len(rows)} 个业务实例，自动接入需要唯一的业务实例')
        instance, location = rows[0]
        # 管理器对 instances 的主键做了 normcase，展示路径仍保留原大小写。
        registered = db.execute('SELECT manifest_sha256 FROM instances WHERE pair=?',
                                (os.path.normcase(location),)).fetchone()
    pair = Path(location)
    raw = (pair / 'pair.json').read_bytes()
    if not registered or sha256(raw).hexdigest() != registered[0]:
        raise ValueError('业务配对与管理器登记不一致')
    files = json.loads(raw)['files']
    # 只使用配对时生成的固定只读客户端，不从策略证书列表挑选。
    for name in ('client.json', 'client.id', 'client.pem', 'ca.pem'):
        if sha256((pair / name).read_bytes()).hexdigest() != files[name]:
            raise ValueError(f'业务配对文件校验失败 {name}')
    clients = pair / 'client-registry.sqlite3'
    if clients.is_file():
        with _database(clients) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='clients'").fetchone():
                row = db.execute('SELECT rights FROM clients WHERE id=?', ((pair / 'client.id').read_text().strip(),)).fetchone()
                if row:
                    rights = json.loads(row[0])
                    if rights.get('revoked') or rights.get('writes_enabled'):
                        raise ValueError('内置只读客户端不可用')
    return instance, pair


def _client(pair, runtime):
    path = pair / 'client.json'
    client = _read(path)
    for key in ('ca_file', 'cert_file', 'key_file', 'client_id_file'):
        client[key] = str((pair / client[key]).resolve(strict=True))
    override = pair / '.manager/network.json'
    if not override.is_file():
        return path
    network = _read(override)
    server = network['server']
    host = f'[{server}]' if ':' in server else server
    client['endpoint'] = f"{host}:{network['port']}"
    # 管理器修改端口后原配对仍被冻结。临时文件只含引用路径和新端点。
    updated = runtime / 'client.json'
    updated.write_text(json.dumps(client), encoding='utf-8')
    return updated


def _configure(config, manager, runtime, env):
    settings = _read(config)

    def specified(*names):
        return any(name in settings or 'GUANHENG_' + name.upper() in env for name in names)

    catalog = config.parent / 'security-catalog.json'
    if not specified('security_catalog_file'):
        if catalog.is_file():
            env['GUANHENG_SECURITY_CATALOG_FILE'] = str(catalog)
        else:
            print('证券搜索目录缺失，请运行 scripts\\setup.cmd', flush=True)
    manual_client = settings.get('qmt_market_client_config', env.get('GUANHENG_QMT_MARKET_CLIENT_CONFIG'))
    if (specified('qmt_market_pair_dir', 'wondertrader_market_url') or 'GUANHENG_MARKET_URL' in env
            or (specified('qmt_market_client_config', 'qmt_market_capabilities_file')
                and (not manual_client or not Path(manual_client).is_absolute()))):
        print('观衡沿用手工行情配置', flush=True)
        return
    instance, pair = _business(manager)
    capabilities = manager / f'public-capabilities-{instance}.json'
    # 已手工接通行情时，仅给同一份内置客户端补齐缺少的账户观察。
    manual_cap = settings.get('qmt_market_capabilities_file', env.get('GUANHENG_QMT_MARKET_CAPABILITIES_FILE'))
    if ((manual_client and Path(manual_client) != pair / 'client.json')
            or (manual_cap is not None and Path(manual_cap) != capabilities)):
        print('手工行情配置指向其他来源，跳过自动接入', flush=True)
        return
    market = _read(capabilities)
    if not {'operations', 'calendar_coverage'} <= market.keys():
        raise ValueError('管理器行情能力文件不完整')
    stubs = settings.get('qmt_client_stubs', env.get('GUANHENG_QMT_CLIENT_STUBS', config.parent.parent / 'qmt-stubs'))
    stubs = (config.parent / stubs).resolve(strict=True)
    client = Path(manual_client) if manual_client else _client(pair, runtime)
    env.setdefault('GUANHENG_QMT_CLIENT_STUBS', str(stubs))
    if not manual_client:
        env['GUANHENG_QMT_MARKET_CLIENT_CONFIG'] = str(client)
    if manual_cap is None:
        env['GUANHENG_QMT_MARKET_CAPABILITIES_FILE'] = str(capabilities)
    if not specified('wt_current_file', 'wt_status_file', 'wt_instance_catalog'):
        env['GUANHENG_WT_CURRENT_FILE'] = str(pair.with_name(pair.name + '-status') / 'CURRENT.json')
    print(f'观衡行情使用业务实例 {instance} 的本机只读客户端', flush=True)
    if specified('account_source', 'qmt_account_snapshot_file'):
        return
    profile = manager / f'observer-account-{instance}.json'
    route = _read(pair / '.manager/trade_route.json')
    if route.get('mode') != 'local_paper' or route.get('switch_state') != 'committed':
        print('当前未启用本地仿真，跳过自动账户采集', flush=True)
        return
    account = _read(profile)
    if account.get('account_environment') != 'simulation' or not account.get('binding_id'):
        raise ValueError('本地仿真账户信息尚未同步')
    return ['--stubs', stubs, '--client', client, '--account-profile', profile,
            '--local-paper', pair / '.manager']


@contextmanager
def launch_environment(config, manager, python, observer):
    env = os.environ.copy()
    process = None
    with TemporaryDirectory(dir=config.parent, prefix='.session-') as directory:
        runtime = Path(directory)
        try:
            args = _configure(config, manager, runtime, env)
            if args:
                snapshot = runtime / 'account-snapshot.json'
                process = subprocess.Popen([python, '-I', '-B', observer, *args, '--output', snapshot],
                                           cwd=config.parent, stdin=subprocess.PIPE)
                env.update(GUANHENG_ACCOUNT_SOURCE='qmt_proxy', GUANHENG_QMT_ACCOUNT_SNAPSHOT_FILE=str(snapshot))
                print('已启动本地仿真账户只读采集', flush=True)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            print(f'观衡自动配置未完成，其他功能仍可使用。{exc}', flush=True)
        try:
            yield env
        finally:
            if process is not None:
                process.stdin.close()
                try:
                    process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
