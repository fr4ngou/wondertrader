"""构建独立的 Windows 组件快照；组包只读取经核对的快照。"""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import sys
from zipfile import ZipFile, ZIP_DEFLATED

NATIVE = ('WtPorter.dll', 'WtBtPorter.dll', 'ParserQmtProxy.dll', 'TraderQmtProxy.dll',
          'ReaderQmtHistory.dll', 'WtDataStorageLifecycle.dll', 'sdk/QmtProxySdk.dll')
PROJECTS = ('integrations', 'strategies/strategy_core', 'strategies/strategy_native',
            'strategies/strategy_v1_wtpy', 'apps/wt_runtime')
ACCOUNT_MONITOR = 'src/QmtAdapters/examples/account_monitor.py'
WT_FILES = (ACCOUNT_MONITOR, 'src/QmtAdapters/wtpy_windows.py', 'src/QmtAdapters/examples/wtpy_channel.py',
            'src/QmtAdapters/proxy/trade_mode.py', 'src/QmtAdapters/proxy/public_status.py',
            'strategies/wtpy_backtest_archive.py', 'dist/WtBtRunner/logcfgbt.yaml')
DEMO = ('common/etf_comms.json', 'common/etfs.json', 'common/sessions.json', 'common/holidays.json',
        'hft_fut/logcfg.yaml', 'hft_fut/actpolicy.yaml')
TEMPLATES = Path('scripts/runtime_templates/guanheng')
RECEIPT = 'COMPONENT.json'
STRATEGY_DIR = 'strategies/strategy_v1_wtpy'
DATE_BASE = 'backtest/basefiles'
ETF_FILES = ('commodities.json', 'contracts.json', 'fees.json', 'sessions.json')
DATE_FILES = tuple(f'{DATE_BASE}/{name}' for name in (*ETF_FILES, 'holidays.json', 'calendar_coverage.json'))
REQUIRED_STRATEGY = tuple(f'{STRATEGY_DIR}/{name}' for name in
                          ('run_strategy.py', 'live_input.py', 'run_date_backtest.py', 'date_replay.py'))


def tracked(root, *paths, include_new=False):
    options = ['--cached', '--others', '--exclude-standard'] if include_new else []
    raw = subprocess.check_output(['git', 'ls-files', '-z', *options, '--', *paths], cwd=root)
    return [Path(os.fsdecode(name)) for name in raw.split(b'\0') if name]


def native_identity(root):
    """按构建输入识别版本，跨 Windows/macOS 检出统一文本换行。"""
    dirs = ('QmtAdapters', 'WtPorter', 'WtBtPorter', 'Includes', 'Share', 'Common', 'WTSTools',
            'WTSUtils', 'WtCore', 'WtBtCore', 'WtDataStorage', 'FasterLibs')
    paths = [p for p in tracked(root, *('src/'+d for d in dirs), 'proto/qmt/proxy', include_new=True)
             if p.suffix.lower() in {'.cpp', '.cc', '.c', '.h', '.hpp', '.inl', '.ipp', '.inc', '.def', '.cmake', '.proto'}
             or p.name == 'CMakeLists.txt']
    paths.extend(map(Path, ('config/native-reader-sources.json', 'integrations/wondertrader_lifecycle/writer-lifecycle.patch',
                            'src/QmtAdapters/compile-windows.ps1')))
    h = hashlib.sha256()
    for p in sorted(paths, key=lambda p: p.as_posix()):
        h.update(p.as_posix().encode() + b'\0')
        h.update(hashlib.sha256((root/p).read_bytes().replace(b'\r\n', b'\n')).digest())
    return h.hexdigest()


def component(build, name):
    return build / ('qmt-adapters' if name == 'native' else 'guanheng-apps') / (name+'.zip')


def publish(root, build, name, files, **metadata):
    dest = component(build, name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        archive = Path(temp)/dest.name
        with ZipFile(archive, 'w', ZIP_DEFLATED) as z:
            hashes = {}
            for key, path in sorted(files.items()):
                if not path.is_file() or path.is_symlink():
                    raise ValueError(f'缺少发布原件 {path}')
                with path.open('rb') as src, z.open(key, 'w', force_zip64=True) as out:
                    h = hashlib.sha256()
                    for block in iter(lambda: src.read(1024*1024), b''):
                        h.update(block)
                        out.write(block)
                    hashes[key] = h.hexdigest()
            commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
            z.writestr(RECEIPT, json.dumps(dict(component=name, commit=commit, files=hashes, **metadata)))
        os.replace(archive, dest)
    return dest


def build_native(root, build, prefix=None):
    if sys.platform != 'win32':
        raise ValueError('请在 Windows x64 编译，然后可将 native.zip 拷到其他组包机')
    from .qmt_build_deps import dependency_prefix, native_build_lock
    with native_build_lock(build):
        return _compile_native(root, build, dependency_prefix(build, prefix))


def _compile_native(root, build, prefix):
    out = build/'qmt-adapters'
    identity = native_identity(root)
    with tempfile.TemporaryDirectory() as temp:
        deps = Path(temp)/'deps'
        subprocess.run(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                        str(root/'src/QmtAdapters/compile-windows.ps1'), '-DependencyPrefix', str(prefix),
                        '-BuildDirectory', str(out), '-RuntimeOutput', str(deps)], check=True)
        if native_identity(root) != identity:
            raise ValueError('编译期间原生源码已变化，请重试')
        files = {n: out/n for n in NATIVE}
        files.update({'deps/'+p.name: p for p in deps.glob('*.dll')})
        return publish(root, build, 'native', files, native_inputs=identity)


def wtpy_files(root, upstream):
    files = {name: root/name for name in WT_FILES}
    for p in tracked(root, STRATEGY_DIR):
        if p.parent == Path(STRATEGY_DIR) and p.name in {
            'run_archive.py', 'run_backtest.py', 'callbacks.py', 'daily_sample.py', 'resonance.py',
            'result_archive.py', 'observe.py', 'live_account.py', 'live_execution.py', 'live_input.py', 'run_strategy.py',
            'date_replay.py', 'run_date_backtest.py',
        }:
            files[p.as_posix()] = root/p
    for p in tracked(upstream, 'wtpy'):
        if (p.suffix == '.py' or p.as_posix() == 'wtpy/wrapper/x64/WtDataStorage.dll'):
            files['site/'+p.as_posix()] = upstream/p
    for n in DEMO:
        files['upstream/demos/'+n] = upstream/'demos'/n
    files['upstream/LICENSE'] = upstream/'LICENSE'
    if 'site/wtpy/wrapper/x64/WtDataStorage.dll' not in files:
        raise ValueError('wtpy 源码缺少 x64 WtDataStorage.dll')
    return files


def date_basefiles(root, generated):
    """把八 ETF 的交易资料和已登记覆盖范围的沪深休市日作为同一份 WT 配置发布。"""
    base = root / STRATEGY_DIR / 'example'
    files = {f'{DATE_BASE}/{name}': base/name for name in ETF_FILES}
    profile = json.loads((root/'src/QmtAdapters/proxy/readonly.example.json').read_bytes())
    closures = profile['calendar_weekday_closures']
    coverage = profile['calendar_coverage']
    if coverage['SH'] != coverage['SZ'] or set(closures['SH']) != set(closures['SZ']):
        raise ValueError('八 ETF 共同交易日历需要核对沪深休市日及覆盖区间')
    first, last = [datetime.strptime(str(day), '%Y%m%d').date() for day in coverage['SH']]
    holidays = generated/'holidays.json'
    holidays.write_text(json.dumps({'CHINA': sorted({str(day) for day in closures['SH']})}), encoding='utf-8')
    bounds = generated/'calendar_coverage.json'
    bounds.write_text(json.dumps({'first_day': first.isoformat(), 'last_day': last.isoformat()}), encoding='utf-8')
    files[f'{DATE_BASE}/holidays.json'] = holidays
    files[f'{DATE_BASE}/calendar_coverage.json'] = bounds
    return files


def build_wtpy(root, build, args):
    from native_support.account_runtime_install import _project

    upstream = args.wtpy_root.resolve(strict=True)
    files = wtpy_files(root, upstream)
    with tempfile.TemporaryDirectory() as temp:
        tmp = Path(temp)
        files.update(date_basefiles(root, tmp))
        wheels = tmp/'wheels'
        wheels.mkdir()
        pip = [str(args.python), '-I', '-m', 'pip', '--disable-pip-version-check']
        offline = ['--no-index', '--find-links', str(args.wheelhouse.resolve(strict=True))] if args.wheelhouse else []
        # 本地纯 Python 包只从跟踪的源码构建，防止开发目录中的私有文件进入 wheel。
        for project in PROJECTS:
            stage = tmp/'source'/project
            spec = _project(root, project)
            tracked_set = set(tracked(root, project))
            for path in spec['files']:
                if path.relative_to(root) not in tracked_set:
                    raise ValueError(f'打包输入未受 Git 管理 {path}')
                target = stage/path.relative_to(root/project)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
            subprocess.run([*pip, 'wheel', '--no-deps', *offline, '-w', str(wheels), str(stage)], check=True)
        subprocess.run([*pip, 'download', '--only-binary=:all:', '--platform', 'win_amd64',
                        '--python-version', '3.12', '--implementation', 'cp', '--abi', 'cp312',
                        '-d', str(wheels), *offline, '-r', str(root/TEMPLATES/'wtpy-requirements.txt')], check=True)
        files.update({'wheels/'+p.name:p for p in wheels.glob('*.whl')})
        return publish(root, build, 'wtpy', files, managed_wtpy=True, wtpy_commit=subprocess.check_output(
            ['git', 'rev-parse', 'HEAD'], cwd=upstream, text=True).strip())


def build_observer(root, build, args):
    if sys.platform != 'win32':
        raise ValueError('观衡运行包需要 Windows x64 CPython 3.12')
    node = args.node or shutil.which('node.exe')
    if not node:
        raise ValueError('构建观衡前端需要 Node.js，请安装 Node.js 或传入 --node')
    node = Path(node).resolve(strict=True)
    npm_cli = args.npm_cli or node.parent/'node_modules/npm/bin/npm-cli.js'
    npm_cli = npm_cli.resolve(strict=True)
    cache = build/'guanheng-cache'
    cache.mkdir(parents=True, exist_ok=True)
    lock = root/'config/observer-runtime-registry.lock'
    wheels = args.observer_wheels or cache/('observer-'+hashlib.sha256(lock.read_bytes()).hexdigest()[:16])
    pip = [str(args.python), '-I', '-m', 'pip', 'download', '--only-binary=:all:', '--no-deps']
    if not args.observer_wheels:
        subprocess.run([*pip, '--require-hashes', '-r', str(lock), '-d', str(wheels)], check=True)
    backend = args.backend or cache/'flit_core-3.12.0-py3-none-any.whl'
    if not args.backend and not backend.exists():
        subprocess.run([*pip, 'flit_core==3.12.0', '-d', str(cache)], check=True)
    npm_cache = args.npm_cache or cache/'npm'
    if not args.npm_cache:
        # npm 的锁文件包含完整性摘要。预热只下载包，实际前端构建仍由离线构建器完成。
        with tempfile.TemporaryDirectory() as directory:
            for filename in ('package.json', 'package-lock.json'):
                shutil.copyfile(root/'apps/guanheng/console'/filename, Path(directory)/filename)
            subprocess.run([str(node), str(npm_cli), 'ci', '--ignore-scripts', '--prefer-offline',
                            '--no-audit', '--no-fund', '--cache', str(npm_cache)], cwd=directory, check=True)
    # 原构建器要求 work 与源码树独立；只将它验证过的发行文件移入 build。
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)/'observer'
        subprocess.run([str(args.python), '-B', str(root/'scripts/observer_source.py'), 'build',
                        '--work', str(work), '--python', str(args.python), '--backend', str(backend.resolve()),
                        '--wheelhouse', str(wheels.resolve()), '--node', str(node),
                        '--npm-cli', str(npm_cli), '--npm-cache', str(npm_cache.resolve())], check=True)
        package = work/'package'
        files = {p.relative_to(package).as_posix(): p for p in package.rglob('*') if p.is_file()}
        return publish(root, build, 'observer', files, qmt_market=True)


def assemble(root, build, output):
    """逐件校验快照再原子发布；不会调用编译器、pip 或 npm。"""
    output.mkdir(parents=True, exist_ok=True)
    dest = output/'Guanheng-win-x64.zip'
    with tempfile.TemporaryDirectory(dir=output) as temp:
        candidate = Path(temp)/dest.name
        release = {}
        with ZipFile(candidate, 'w', ZIP_DEFLATED) as out:
            for name in ('native','wtpy','observer'):
                with ZipFile(component(build, name)) as src:
                    rec = json.loads(src.read(RECEIPT))
                    if (rec['component'] != name or sorted(src.namelist()) != sorted([*rec['files'], RECEIPT])):
                        raise ValueError(f'{name} 组件清单不匹配')
                    if name == 'wtpy' and (rec.get('managed_wtpy') is not True
                                           or not set((*REQUIRED_STRATEGY, *DATE_FILES, ACCOUNT_MONITOR)) <= rec['files'].keys()):
                        raise ValueError('运行组件缺少受管策略入口、账户采集器或八 ETF 回测资料，请重新 build guanheng-apps --only wtpy')
                    if name == 'observer' and rec.get('qmt_market') is not True:
                        raise ValueError('观衡组件缺少 QMT 行情读取，请重新 build guanheng-apps --only observer')
                    if name == 'native' and (rec['native_inputs'] != native_identity(root) or
                                             not set(NATIVE) <= rec['files'].keys()):
                        raise ValueError('原生输入已变化或缺少 DLL，请重新 build qmt-adapters')
                    for key, expected in rec['files'].items():
                        if not key or any(x in ('','.','..') for x in key.split('/')) or any(c in key for c in ':\\'):
                            raise ValueError(f'非法组件路径 {key}')
                        with src.open(key) as stream, out.open(name+'/'+key,'w',force_zip64=True) as target:
                            h = hashlib.sha256()
                            for block in iter(lambda: stream.read(1024*1024), b''):
                                h.update(block)
                                target.write(block)
                        if h.hexdigest() != expected:
                            raise ValueError(f'{name}/{key} 摘要不匹配')
                    release[name] = rec
            for key in ('launch.py','config.example.json','Install.cmd','Observer.cmd','Backtest.cmd','Observe-Live.cmd','Run-Strategy.cmd','strategy.example.json'):
                template = root/TEMPLATES/key
                if template.suffix == '.cmd':
                    out.writestr(key, template.read_bytes().replace(b'\r\n', b'\n').replace(b'\n', b'\r\n'))
                else:
                    out.write(template, key)
            out.write(root/'docs/runbooks/windows-packaging.md', 'Windows-Startup.md')
            out.write(root/'LICENSE', 'LICENSE')
            out.writestr('RELEASE.json', json.dumps(release, indent=2))
        os.replace(candidate, dest)
    return dest
