"""为 Windows QMT 原生构建准备私有的 conda-forge 依赖。"""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import os
import shutil
import subprocess
import tarfile
import tempfile
from urllib.request import urlopen


BOOTSTRAP_URL = 'https://conda.anaconda.org/conda-forge/win-64/micromamba-2.3.3-0.tar.bz2'
BOOTSTRAP_SHA256 = 'df531329cb3dd59d93f569bb597c715cc8ac239144718b5c530ca325d5d2e42d'
CHANNEL = 'https://conda.anaconda.org/conda-forge'
PACKAGES = ('libgrpc', 'libprotobuf', 'libboost-devel=1.85', 'spdlog=1.9.2',
            'rapidjson', 'cmake=3.31', 'ninja')


@contextmanager
def native_build_lock(build):
    """同一构建目录同时只允许一个进程准备依赖、配置 CMake 和发布。"""
    import msvcrt
    build.mkdir(parents=True, exist_ok=True)
    with (build / '.qmt-adapters.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise ValueError(f'构建目录正被使用，请稍后重试：{build}') from error
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def install(prefix, cache):
    # conda 在安装时写入绝对前缀，所以直接安装到最终位置。
    with tempfile.TemporaryDirectory(dir=cache) as work:
        work = Path(work)
        archive = work / 'micromamba.tar.bz2'
        digest = hashlib.sha256()
        with urlopen(BOOTSTRAP_URL, timeout=120) as response, archive.open('wb') as out:
            for chunk in iter(lambda: response.read(1024 * 1024), b''):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != BOOTSTRAP_SHA256:
            raise ValueError('micromamba 安装包 SHA-256 校验失败')
        executable = work / 'micromamba.exe'
        with tarfile.open(archive, 'r:bz2') as bundle:
            member = bundle.getmember('Library/bin/micromamba.exe')
            if not member.isfile():
                raise ValueError('micromamba 安装包缺少可执行文件')
            with bundle.extractfile(member) as src, executable.open('wb') as out:
                shutil.copyfileobj(src, out)
        subprocess.run([str(executable), '--no-rc', '--root-prefix', str(cache / 'mamba'),
                        'create', '--yes', '--platform', 'win-64', '--prefix', str(prefix),
                        '--override-channels', '--channel', CHANNEL, *PACKAGES], check=True)


def ready(prefix):
    tools = ('Library/bin', 'Scripts', 'bin')
    return all(any((prefix / folder / tool).is_file() for folder in tools)
               for tool in ('cmake.exe', 'ninja.exe')) and all((prefix / path).is_file() for path in (
        'conda-meta/history', 'Library/include/grpcpp/grpcpp.h',
        'Library/include/spdlog/spdlog.h', 'Library/include/rapidjson/document.h',
        'Library/include/google/protobuf/message.h',
    ))


def dependency_prefix(build, explicit=None):
    """显式目录由调用方管理。托管前缀仅在安装成功后登记，后续可离线复用。"""
    if explicit is not None:
        prefix = explicit.resolve(strict=True)
        if not prefix.is_dir():
            raise ValueError(f'依赖前缀必须是目录：{prefix}')
        print(f'使用指定的 QMT 依赖：{prefix}', flush=True)
        return prefix

    cache = (build / 'qmt-deps').resolve()
    cache.mkdir(parents=True, exist_ok=True)
    recipe = hashlib.sha256('\n'.join((str(cache), CHANNEL, *PACKAGES)).encode()).hexdigest()
    receipt = cache / ('current-' + recipe)
    if receipt.is_file():
        name = receipt.read_text(encoding='utf-8').strip()
        if name.startswith('env-') and name == Path(name).name:
            prefix = cache / name
            if ready(prefix):
                print(f'复用 QMT 依赖：{prefix}', flush=True)
                return prefix

    prefix = Path(tempfile.mkdtemp(prefix='env-', dir=cache))
    print(f'正在从 conda-forge 准备 QMT 依赖：{prefix}', flush=True)
    try:
        install(prefix, cache)
        if not ready(prefix):
            raise ValueError(f'QMT 依赖安装不完整：{prefix}')
        pending = receipt.with_suffix('.tmp')
        pending.write_text(prefix.name, encoding='utf-8')
        os.replace(pending, receipt)
    except BaseException:
        shutil.rmtree(prefix, ignore_errors=True)
        raise
    return prefix
