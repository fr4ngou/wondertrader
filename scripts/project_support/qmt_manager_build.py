"""构建可离线安装的 Windows x64 管理器，使用固定 wheel 和源码发行清单。"""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import json
import os
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

ADAPTER = Path('src/QmtAdapters')
DIST = ADAPTER / 'distribution'
DIRECTORY = 'QmtProxyManager-win-x64'
ARCHIVE = DIRECTORY + '.zip'
MANAGER_MODULES = ('appearance.py', 'autostart.py', 'capabilities.py', 'collection.py', 'configuration.py', 'onboarding.py', 'desktop.py', 'install.py', 'network.py', 'runtime.py', 'service.py', 'setup.py', 'tray.py')
CONNECTORS = ('connectors/qmt_shm/host/guanheng_qmt_shm',
              'connectors/qmt_shm/agent/guanheng_qmt_shm_agent')


def release_sources(root):
    """只收发行源码和公共模板；真实配对、证书、账户及现场生成的模型都属于运行实例。"""
    paths = [Path('LICENSE'), Path('scripts/qmt_sdk_manifest.py'),
             ADAPTER/'qmt_manager.py', ADAPTER/'qmt_proxy.py', ADAPTER/'sdk/python_client.py',
             ADAPTER/'examples/account_monitor.py',
             ADAPTER/'proxy/requirements.txt', ADAPTER/'proxy/readonly.example.json',
             ADAPTER/'proxy/account-reports.readonly.example.json', DIST/'CPYTHON-3.6.8-LICENSE.txt',
             DIST/'windows-cp312.lock']
    # 旧接入包同时供冻结器按模块名读取源码；只带 Git 管理的 Python 原件。
    tracked = subprocess.check_output(['git', 'ls-files', '-z', '--', *CONNECTORS], cwd=root)
    for prefix in CONNECTORS:
        files = [Path(name) for name in os.fsdecode(tracked).split('\0')
                 if name.startswith(prefix + '/') and name.endswith('.py')]
        if not files:
            raise ValueError(f'缺少发行源码 {prefix}')
        paths.extend(files)
    paths.extend(ADAPTER/'manager'/name for name in MANAGER_MODULES)
    paths.extend(ADAPTER/'manager/web'/name for name in ('index.html', 'styles.css', 'app.js', 'favicon.svg', 'favicon.ico'))
    paths.extend((ADAPTER/'proxy/activity.py', ADAPTER/'proxy/trade_mode.py', ADAPTER/'proxy/trade_route.py',
                  ADAPTER/'proxy/paper.py', ADAPTER/'proxy/paper_config.py', ADAPTER/'proxy/paper_ledger.py',
                  ADAPTER/'shm/logon.py', ADAPTER/'proxy/collection_profile.py',
                  ADAPTER/'proxy/collection_archive.py', ADAPTER/'history/bars.py'))
    paths.extend(Path('dist/QuoteFactory')/name for name in
                 ('logcfgdt.yaml', 'statemonitor.yaml'))
    paths.extend(Path('dist/common')/name for name in ('stk_comms.json', 'sessions.json', 'holidays.json'))
    names = subprocess.check_output(['git', 'ls-files', '-z', '--', 'proto/qmt/proxy/v1',
                                     *(ADAPTER / area for area in ('proxy', 'agent', 'shm'))], cwd=root)
    paths.extend(Path(name) for name in os.fsdecode(names).split('\0')
                 if name.endswith(('.py', '.proto')) and Path(name).name != 'strategy.py')
    sources = {path.as_posix(): root/path for path in paths}
    for name in ('launch.py', 'Start-QmtManager.cmd', 'README.txt'):
        sources[name] = root / DIST / name
    for source in sources.values():
        if not source.is_file() or source.resolve() != source:
            raise ValueError(f'缺少发行原件或文件是链接 {source}')
    return sources


def write_directory(candidate, sources):
    """在发布前写出完整目录和启动器使用的文件摘要。"""
    hashes = {}
    for name, source in sorted(sources.items()):
        data = source.read_bytes()
        destination = candidate / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        hashes[name] = sha256(data).hexdigest()
    (candidate / 'SHA256.json').write_text(json.dumps(hashes, indent=2, sort_keys=True) + '\n', encoding='ascii')


@contextmanager
def directory_build_lock(output):
    with (output / '.qmt-manager-build.lock').open('a+b') as stream:
        if os.name == 'nt':
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def managed_file(directory, name):
    file = directory / name
    # 安装树的连接点可能指向真实配对或配置，升级时不能通过它们写文件。
    if file.resolve() != file or directory not in file.parents:
        raise ValueError(f'发行文件路径无效：{file}')
    for node in (file, *file.parents):
        if node == directory.parent:
            break
        if not node.exists():
            continue
        info = node.lstat()
        if getattr(info, 'st_file_attributes', 0) & 0x400:
            raise ValueError(f'发行目录包含链接或重解析点：{node}')
        if node == file and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise ValueError(f'发行文件必须是普通文件：{file}')
    return file


def update_directory(candidate, destination):
    manifest = managed_file(destination, 'SHA256.json')
    if not manifest.is_file():
        raise FileExistsError(f'运行目录没有发行清单，无法就地更新：{destination}')
    previous = json.loads(manifest.read_bytes())
    incoming = json.loads((candidate / manifest.name).read_bytes())
    changes = []
    for name, digest in incoming.items():
        live = managed_file(destination, name)
        if live.exists():
            if name not in previous:
                raise FileExistsError(f'发行文件与现场文件同名：{live}')
            if sha256(live.read_bytes()).hexdigest() == digest:
                continue
        changes.append((name, live))
    if not changes and previous == incoming:
        return
    changes.append((manifest.name, manifest))
    backup = candidate.parent / 'previous'
    for name, live in changes:
        if live.exists():
            saved = backup / name
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(live, saved)
    replaced = []
    try:
        for name, live in changes:
            live.parent.mkdir(parents=True, exist_ok=True)
            os.replace(candidate / name, live)
            replaced.append((name, live))
    except OSError:
        try:
            for name, live in reversed(replaced):
                saved = backup / name
                if saved.exists():
                    os.replace(saved, live)
                else:
                    live.unlink()
        except OSError as rollback_error:
            recovery = destination.parent / ('.qmt-manager-recovery-' + uuid4().hex)
            backup.rename(recovery)
            raise RuntimeError(f'就地更新中断，恢复文件保留在 {recovery}') from rollback_error
        raise


def build(root, output, wheelhouse=None, *, directory_only=False, index_url=None):
    root = root.resolve(strict=True)
    sources = release_sources(root)
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    destination = output / (DIRECTORY if directory_only else ARCHIVE)
    # 在目标卷内暂存完整产物，避免发布不完整的目录或 ZIP。
    with TemporaryDirectory(dir=output, prefix='.qmt-build-') as work:
        work = Path(work)
        wheels = work / 'wheels'
        command = [sys.executable, '-I', '-m', 'pip', '--isolated', '--disable-pip-version-check', '--no-cache-dir',
                   'download', '--only-binary=:all:', '--platform', 'win_amd64',
                   '--implementation', 'cp', '--python-version', '3.12', '--dest', str(wheels),
                   '--require-hashes', '-r', str(root/DIST/'windows-cp312.lock'),
                   '-r', str(root/ADAPTER/'proxy/requirements.txt')]
        installed_lock = destination / DIST / 'windows-cp312.lock'
        if (directory_only and wheelhouse is None and installed_lock.is_file()
                and installed_lock.read_bytes() == (root/DIST/'windows-cp312.lock').read_bytes()
                and (destination/'wheels').is_dir()):
            wheelhouse = destination/'wheels'
        if wheelhouse is not None:
            command.extend(['--no-index', '--find-links', str(wheelhouse.resolve(strict=True))])
            subprocess.run(command, check=True)
        else:
            official = 'https://pypi.org/simple'
            try:
                subprocess.run([*command, '--index-url', index_url or official], check=True)
            except subprocess.CalledProcessError:
                if not index_url or index_url.rstrip('/') == official:
                    raise
                print('镜像下载未完成，改用 PyPI 获取锁定的依赖', flush=True)
                subprocess.run([*command, '--index-url', official], check=True)
        for wheel in wheels.glob('*.whl'):
            sources['wheels/' + wheel.name] = wheel
        locked = {line.rsplit(':', 1)[1] for line in (root/DIST/'windows-cp312.lock').read_text().splitlines()
                  if line and not line.startswith('#')}
        resolved = {sha256(path.read_bytes()).hexdigest() for path in wheels.glob('*.whl')}
        if not resolved or resolved != locked:
            raise ValueError('实际下载的 wheel 与 Windows 锁文件不同')
        if directory_only:
            candidate = work / DIRECTORY
            write_directory(candidate, sources)
            with directory_build_lock(output):
                if destination.exists() or destination.is_symlink():
                    update_directory(candidate, destination)
                else:
                    candidate.rename(destination)
            return destination
        candidate = work / ARCHIVE
        with ZipFile(candidate, 'w', ZIP_DEFLATED) as archive:
            hashes = {}
            for name, source in sorted(sources.items()):
                data = source.read_bytes()
                hashes[name] = sha256(data).hexdigest()
                archive.writestr(name, data, compress_type=ZIP_STORED if name.endswith('.whl') else ZIP_DEFLATED)
            archive.writestr('SHA256.json', json.dumps(hashes, indent=2, sort_keys=True) + '\n')
        with ZipFile(candidate) as archive:
            if archive.testzip() is not None:
                raise ValueError('发行包 CRC 校验失败')
        os.replace(candidate, destination)
        return destination
