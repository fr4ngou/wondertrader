"""Windows 工程入口。所有路径都相对工程定位，服务各自使用独立的 3.12 环境。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
from urllib.parse import urlsplit
from urllib.request import urlopen
import venv
from zipfile import ZipFile


SUPPORT = Path(__file__).resolve().parent
ROOT = SUPPORT.parents[1]
BUILD = ROOT / 'build'
TOOLS = BUILD / 'deploy-tools'
APP = ROOT / 'apps/guanheng'
WEB = BUILD / 'guanheng'
CONFIG = WEB / 'guanheng.local.json'
MONITOR = BUILD / 'wt-monitor'
MANAGER = BUILD / 'qmt-proxy-manager/QmtProxyManager-win-x64/launch.py'
WT = BUILD / 'wtpy/Scripts/python.exe'
GH = WEB / '.venv/Scripts/python.exe'
NODE_VERSION = '22.22.2'
NODE = f'node-v{NODE_VERSION}-win-x64'
NODE_SHA256 = '7c93e9d92bf68c07182b471aa187e35ee6cd08ef0f24ab060dfff605fcc1c57c'


def run(*args, cwd=ROOT, **kwargs):
    subprocess.run(args, cwd=cwd, check=True, **kwargs)


def npm(*args):
    """没有合适的 Node 时只在 build 里安装，避免修改机器的 PATH。"""
    directory = TOOLS / NODE
    node = shutil.which('node.exe')
    if not directory.exists() and node and Path(node).with_name('npm.cmd').is_file():
        # 与 console 锁定的 jsdom 支持范围一致。
        version = subprocess.check_output([node, '-v'], text=True).strip().lstrip('v')
        number = tuple(map(int, version.split('-')[0].split('.')))
        if (22, 22, 2) <= number < (23,) or (24, 15, 0) <= number < (25,) or number >= (26,):
            directory = Path(node).parent
    if not directory.exists():
        print('Downloading Node.js ...', flush=True)
        with TemporaryDirectory(dir=TOOLS) as tmp:
            archive = Path(tmp) / 'node.zip'
            with urlopen(f'https://nodejs.org/dist/v{NODE_VERSION}/{NODE}.zip', timeout=90) as src:
                with archive.open('wb') as out:
                    shutil.copyfileobj(src, out)
            with archive.open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != NODE_SHA256:
                    raise ValueError('Node.js 下载文件校验失败')
            with ZipFile(archive) as package:
                package.extractall(tmp)
            (Path(tmp) / NODE).rename(directory)
    env = dict(os.environ, PATH=str(directory) + os.pathsep + os.environ['PATH'])
    run(directory / 'npm.cmd', *args, cwd=APP / 'console', env=env)


def configure():
    for directory in (WEB / 'watchlist', MONITOR, BUILD / 'backtests'):
        directory.mkdir(parents=True, exist_ok=True)
    if CONFIG.exists():
        print('Keeping', CONFIG, flush=True)
        return
    settings = dict(backtest_python=str(WT), online_python=str(WT),
                    strategy_root=str(ROOT / 'strategies'), backtest_archive_root=str(BUILD / 'backtests'),
                    qmt_client_stubs=str(BUILD / 'qmt-stubs'), watchlist_root=str(WEB / 'watchlist'))
    with CONFIG.open('x', encoding='utf-8') as stream:
        json.dump(settings, stream, ensure_ascii=False, indent=2)


def setup_catalog():
    config = json.loads(CONFIG.read_text(encoding='utf-8-sig'))
    target = WEB / 'security-catalog.json'
    if 'security_catalog_file' in config or 'GUANHENG_SECURITY_CATALOG_FILE' in os.environ:
        print('Keeping custom security catalog setting')
        return
    if target.is_file():
        print('Keeping', target)
        return
    for source in ('baostock', 'eastmoney'):
        print('Building security catalog:', source, flush=True)
        try:
            run(GH, '-I', '-B', ROOT / 'scripts/build_security_catalog.py',
                '--source', source, '--output', target, timeout=180)
            return
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
            print(f'{source} 证券目录生成失败', flush=True)
    print('证券搜索暂不可用。网络恢复后请重新运行 scripts\\setup.cmd。', flush=True)


def setup_contracts():
    """从初始化生成的沪深名单派生 WT 合约表，保留已经在用的采集范围。"""
    target = BUILD / 'contracts.json'
    catalog = WEB / 'security-catalog.json'
    if target.exists() or not catalog.is_file():
        return
    from proxy.collection_profile import STOCK_OR_ETF

    exchanges = {'SH': 'SSE', 'SZ': 'SZSE'}
    products = {'stock': 'STK', 'etf': 'ETF'}
    contracts = {market: {} for market in exchanges.values()}
    for row in json.loads(catalog.read_bytes())['securities']:
        product = products.get(row['security_type'])
        code, exchange = row['code'], row['exchange']
        if not product or not STOCK_OR_ETF.fullmatch(f'{code}.{exchange}'):
            continue
        market = exchanges[exchange]
        contracts[market][code] = dict(code=code, exchg=market, name=row['name'], product=product)
    if not all(contracts.values()):
        raise ValueError('证券目录缺少沪深合约，未生成采集清单')
    with TemporaryDirectory(dir=BUILD) as tmp:
        pending = Path(tmp) / target.name
        pending.write_text(json.dumps(contracts, ensure_ascii=False), encoding='utf-8')
        pending.rename(target)
    print('WT contracts:', {k: len(v) for k, v in contracts.items()}, target, flush=True)


def pip_index():
    index = os.environ.get('PIP_INDEX_URL') or subprocess.run(
        [sys.executable, '-I', '-m', 'pip', 'config', 'get', 'global.index-url'],
        capture_output=True, text=True).stdout.strip()
    parsed = urlsplit(index)
    if parsed.scheme == 'https' and parsed.hostname and not (parsed.username or parsed.password or parsed.query or parsed.fragment):
        print('Python package index:', parsed.hostname, flush=True)
        return index


def pip_environment():
    """uv 不读 pip.ini。保留显式 uv 配置，否则沿用 pip 的 HTTPS 源。"""
    env = os.environ.copy()
    if env.get('UV_DEFAULT_INDEX') or env.get('UV_INDEX_URL'):
        return env
    if index := pip_index():
        env['UV_DEFAULT_INDEX'] = index
    return env


def prepare_python(uv, python):
    if not python.exists():
        run(uv, 'venv', '--python', sys.executable, python.parents[1])
    run(python, '-I', '-c', 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) and '
        'sys.maxsize > 2**32 else "Expected Python 3.12 x64. Rename the old environment: " + sys.prefix)')


def setup():
    TOOLS.mkdir(parents=True, exist_ok=True)
    uv = TOOLS / 'uv/Scripts/uv.exe'
    if not uv.is_file():
        venv.EnvBuilder(with_pip=True).create(TOOLS / 'uv')
        run(uv.with_name('python.exe'), '-I', '-m', 'pip', 'install', '--only-binary=:all:', 'uv==0.11.8')
    env = pip_environment()
    prepare_python(uv, WT)
    run(uv, 'pip', 'install', '--python', WT, '--only-binary', ':all:',
        '--overrides', SUPPORT / 'wtpy-overrides.txt', '-r', SUPPORT / 'wtpy-requirements.txt', env=env)
    run(WT, '-I', '-B', '-c', 'from wtpy import WtEngine, WtBtEngine; from wtpy.monitor import WtMonSvr; '
        'import pandas, numpy; print("wtpy OK, pandas", pandas.__version__, "numpy", numpy.__version__)')
    run(WT, '-I', '-B', ROOT / 'src/QmtAdapters/proxy/generate.py', '--output', BUILD / 'qmt-stubs')
    prepare_python(uv, GH)
    # uv sync 会直接使用锁中的下载地址。导出固定版本和哈希后可从镜像获取相同制品。
    with TemporaryDirectory(dir=TOOLS) as tmp:
        requirements = Path(tmp) / 'requirements.txt'
        lock_env = {k: v for k, v in env.items() if k not in ('UV_DEFAULT_INDEX', 'UV_INDEX_URL')}
        run(uv, 'export', '--locked', '--python', sys.executable, '--no-dev', '--extra', 'qmt-market',
            '--extra', 'observation-collection', '--quiet', '--output-file', requirements, cwd=APP, env=lock_env)
        run(uv, 'pip', 'sync', '--python', GH, requirements, cwd=APP, env=env)
    npm('ci', '--no-audit', '--no-fund')
    configure()
    setup_catalog()
    sys.path.insert(0, str(ROOT / 'src/QmtAdapters'))
    setup_contracts()
    print('Setup complete. Next: scripts\\build.cmd')


def publish_console():
    # 只替换构建好的静态资源。Windows 如有文件被占用，保留旧版供恢复。
    tmp = Path(mkdtemp(dir=WEB, prefix='.web-'))
    stage, previous, dist = tmp / 'dist', tmp / 'previous', WEB / 'dist'
    published = False
    try:
        shutil.copytree(APP / 'console/dist', stage)
        if not (stage / 'index.html').is_file():
            raise ValueError('前端构建缺少 index.html')
        if dist.exists():
            dist.rename(previous)
        try:
            stage.rename(dist)
            published = True
        except OSError:
            if previous.exists():
                previous.rename(dist)
            raise
    finally:
        if published or not previous.exists():
            shutil.rmtree(tmp, ignore_errors=True)


def build(target):
    script = ROOT / 'scripts/qmt_build.py'
    if target in ('all', 'qmt-proxy'):
        index = pip_index()
        options = ['--index-url', index] if index else []
        run(sys.executable, '-B', script, 'qmt-proxy', '--no-zip', *options)
        run(sys.executable, '-I', '-B', MANAGER, '--check')
    if target in ('all', 'guanheng'):
        if not WT.is_file():
            raise ValueError('请先运行 scripts/setup.cmd')
        run(WT, '-I', '-B', ROOT / 'src/QmtAdapters/proxy/generate.py', '--output', BUILD / 'qmt-stubs')
        if not (BUILD / 'calendar.json').exists():
            run(WT, '-I', '-B', ROOT / 'scripts/qmt_calendar.py')
        if not GH.is_file():
            raise ValueError('请先运行 scripts/setup.cmd')
        npm('run', 'build')
        publish_console()
    if target in ('all', 'adapters'):
        run(sys.executable, '-B', script, 'adapters', '--collection')
    print('Build complete:', target)


def check():
    """只运行离线样本和本机 mock，不读取在线策略部署文件。"""
    run(sys.executable, '-I', '-B', MANAGER, '--check')
    run(WT, '-I', '-B', ROOT / 'scripts/guanheng_manager.py', 'check')
    run(GH, '-I', '-B', '-c', 'from guanheng_app.settings import ConsoleSettings; '
        'import sys; ConsoleSettings.load(sys.argv[1])', CONFIG)
    with TemporaryDirectory(dir=BUILD) as tmp:
        env = dict(os.environ, GUANHENG_BACKTEST_ARCHIVE_ROOT=tmp)
        env.pop('GUANHENG_BACKTEST_JOB_RECEIPT', None)
        for demo in ('cta', 'hft'):
            run(WT, '-B', ROOT / f'strategies/wtpy_demos/{demo}/runBT.py', env=env)
    libs = BUILD / 'qmt-adapters/runtime'
    run(WT, '-B', ROOT / 'tests/integration/qmt_cpp_adapters/wtpy_cta_trader.py',
        '--library', libs / 'TraderQmtProxy.dll', '--parser-library', libs / 'ParserQmtProxy.dll',
        '--sdk-library', libs / 'QmtProxySdk.dll')
    print('PASS: Manager, Guanheng config, CTA/HFT backtests, mock Parser/Trader/history')


def start_guanheng_manager(arguments, headless=False):
    if not WT.is_file():
        raise ValueError('请先运行 scripts/setup.cmd')
    script = ROOT / 'scripts/guanheng_manager.py'
    if headless:
        run(WT, '-I', '-B', script, 'serve', *arguments)
        return
    launcher = WT.with_name('pythonw.exe')
    if not launcher.is_file():
        raise ValueError('WT Python 环境未提供 pythonw.exe')
    subprocess.Popen([launcher, '-I', '-B', script, 'serve', *arguments], cwd=ROOT,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=subprocess.CREATE_NO_WINDOW)


def main():
    if (sys.platform != 'win32' or sys.implementation.name != 'cpython'
            or sys.version_info[:2] != (3, 12) or sys.maxsize <= 2**32
            or platform.machine().lower() not in ('amd64', 'x86_64')):
        sys.exit('Windows CPython 3.12 x64 required. Set QMT_MANAGER_PYTHON to its python.exe.')
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('setup')
    commands.add_parser('build').add_argument('target', nargs='?', default='all',
        choices=['all', 'guanheng', 'qmt-proxy', 'adapters', 'check'])
    commands.add_parser('start-qmt-proxy').add_argument('--check', action='store_true')
    guanheng_manager = commands.add_parser('start-guanheng-manager')
    guanheng_manager.add_argument('--headless', action='store_true')
    guanheng_manager.add_argument('--minimized', action='store_true')
    guanheng_manager.add_argument('--root', type=Path)
    guanheng_manager.add_argument('--port', type=int)
    commands.add_parser('start-guanheng').add_argument('--port', type=int, default=18120)
    commands.add_parser('start-wt-monitor').add_argument('--port', type=int, default=8080)
    args = parser.parse_args()
    print('Python', platform.python_version(), sys.executable, flush=True)
    if args.command == 'setup':
        setup()
    elif args.command == 'build':
        check() if args.target == 'check' else build(args.target)
    elif args.command == 'start-qmt-proxy':
        run(sys.executable, '-I', '-B', MANAGER, *(['--check'] if args.check else []))
    elif args.command == 'start-guanheng-manager':
        options = []
        if args.headless:
            options.append('--headless')
        if args.minimized:
            options.append('--minimized')
        if args.root is not None:
            options.extend(['--root', str(args.root.resolve())])
        if args.port is not None:
            options.extend(['--port', str(args.port)])
        start_guanheng_manager(options, headless=args.headless)
    elif args.command == 'start-guanheng':
        start_guanheng_manager(['--web-port', str(args.port)])
    else:
        start_guanheng_manager(['--wt-port', str(args.port)])


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
    except (OSError, ValueError) as error:
        sys.exit(str(error))
    except KeyboardInterrupt:
        sys.exit(130)
