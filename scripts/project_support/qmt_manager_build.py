"""构建可离线安装的 Windows x64 管理器，使用固定 wheel 和源码发行清单。"""
from hashlib import sha256
from pathlib import Path
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

ADAPTER = Path('src/QmtAdapters')
DIST = ADAPTER / 'distribution'
ARCHIVE = 'QmtProxyManager-win-x64.zip'
MANAGER_MODULES = ('appearance.py', 'autostart.py', 'capabilities.py', 'configuration.py', 'onboarding.py', 'desktop.py', 'install.py', 'network.py', 'runtime.py', 'setup.py')
CONNECTORS = ('connectors/qmt_shm/host/guanheng_qmt_shm',
              'connectors/qmt_shm/agent/guanheng_qmt_shm_agent')


def release_sources(root):
    """只收发行源码和公共模板；真实配对、证书、账户及现场生成的模型都属于运行实例。"""
    paths = [Path('LICENSE'), Path('scripts/qmt_sdk_manifest.py'),
             ADAPTER/'qmt_manager.py', ADAPTER/'qmt_proxy.py', ADAPTER/'sdk/python_client.py',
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
    paths.extend((ADAPTER/'proxy/activity.py', ADAPTER/'proxy/trade_mode.py', ADAPTER/'proxy/paper.py',
                  ADAPTER/'proxy/paper_config.py', ADAPTER/'proxy/paper_ledger.py', ADAPTER/'shm/logon.py'))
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


def build(root, output, wheelhouse=None):
    root = root.resolve(strict=True)
    sources = release_sources(root)
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    # 在目标卷内独占暂存；失败或并发构建不会发布半个 zip。
    with TemporaryDirectory(dir=output, prefix='.qmt-build-') as work:
        work = Path(work)
        wheels = work / 'wheels'
        command = [sys.executable, '-I', '-m', 'pip', '--isolated', '--disable-pip-version-check',
                   'download', '--only-binary=:all:', '--platform', 'win_amd64',
                   '--implementation', 'cp', '--python-version', '3.12', '--dest', str(wheels),
                   '--require-hashes', '-r', str(root/DIST/'windows-cp312.lock'),
                   '-r', str(root/ADAPTER/'proxy/requirements.txt')]
        if wheelhouse is not None:
            command.extend(['--no-index', '--find-links', str(wheelhouse.resolve(strict=True))])
        else:
            command.extend(['--index-url', 'https://pypi.org/simple'])
        subprocess.run(command, check=True)
        for wheel in wheels.glob('*.whl'):
            sources['wheels/' + wheel.name] = wheel
        locked = {line.rsplit(':', 1)[1] for line in (root/DIST/'windows-cp312.lock').read_text().splitlines()
                  if line and not line.startswith('#')}
        resolved = {sha256(path.read_bytes()).hexdigest() for path in wheels.glob('*.whl')}
        if not resolved or resolved != locked:
            raise ValueError('实际下载的 wheel 与 Windows 锁文件不同')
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
        destination = output / ARCHIVE
        os.replace(candidate, destination)
        return destination
