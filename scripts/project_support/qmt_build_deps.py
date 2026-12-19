"""通过带 SHA256 的 conda-forge 显式锁安装 WT/QMT 的私有构建依赖。"""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.request import urlopen


PLATFORM = 'win-64' if os.name == 'nt' else 'linux-64'
LOCK = Path(__file__).with_name(f"qmt_build_deps_{PLATFORM.replace('-', '')}.txt")
BOOTSTRAP_URL = f'https://conda.anaconda.org/conda-forge/{PLATFORM}/micromamba-2.3.3-0.tar.bz2'
BOOTSTRAP_SHA256 = {
    'win-64': 'df531329cb3dd59d93f569bb597c715cc8ac239144718b5c530ca325d5d2e42d',
    'linux-64': 'e7274528ceb9c20d048a428d6c22d7e02e268f8ffb762c4c365422347c8b8ba2',
}[PLATFORM]


@contextmanager
def native_build_lock(build):
    """同一构建目录同时只允许一个进程准备依赖、配置 CMake 和发布。"""
    build.mkdir(parents=True, exist_ok=True)
    with (build / '.qmt-adapters.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError(f'构建目录正被使用，请稍后重试：{build}') from error
        yield  # Closing the descriptor releases either lock.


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
        member_name = 'Library/bin/micromamba.exe' if os.name == 'nt' else 'bin/micromamba'
        executable = work / Path(member_name).name
        with tarfile.open(archive, 'r:bz2') as bundle:
            member = bundle.getmember(member_name)
            if not member.isfile():
                raise ValueError('micromamba 安装包缺少可执行文件')
            with bundle.extractfile(member) as src, executable.open('wb') as out:
                shutil.copyfileobj(src, out)
        executable.chmod(0o700)
        subprocess.run([str(executable), '--no-rc', '--root-prefix', str(cache / 'mamba'),
                        'create', '--yes', '--platform', PLATFORM, '--prefix', str(prefix),
                        '--file', str(LOCK)], check=True)


def ready(prefix):
    root = prefix / 'Library' if os.name == 'nt' else prefix
    suffix = '.exe' if os.name == 'nt' else ''
    return ((prefix / 'conda-meta/history').is_file()
            and all((root / 'bin' / (tool + suffix)).is_file()
                    for tool in ('cmake', 'ninja', 'protoc', 'grpc_cpp_plugin'))
            and all((root / 'include' / path).is_file() for path in (
                'grpcpp/grpcpp.h', 'rapidjson/document.h', 'google/protobuf/message.h',
                'boost/filesystem.hpp', 'zlib.h')))


def dependency_prefix(build, explicit=None, *, offline=False):
    """显式目录由调用方管理。托管前缀仅在安装成功后登记，后续可离线复用。"""
    if explicit is not None:
        prefix = explicit.resolve(strict=True)
        if not prefix.is_dir():
            raise ValueError(f'依赖前缀必须是目录：{prefix}')
        print(f'使用指定的 WT 依赖：{prefix}', flush=True)
        return prefix

    if (sys.platform not in ('win32', 'linux') or sys.maxsize <= 2**32
            or platform.machine().lower() not in ('amd64', 'x86_64')):
        raise ValueError('自动安装仅支持 Windows、Linux 的 x64 环境')
    cache = (build / 'dependencies').resolve()
    cache.mkdir(parents=True, exist_ok=True)
    recipe = hashlib.sha256(str(cache).encode() + LOCK.read_bytes()).hexdigest()
    receipt = cache / ('current-' + recipe)
    if receipt.is_file():
        name = receipt.read_text(encoding='utf-8').strip()
        if name.startswith('env-') and name == Path(name).name:
            prefix = cache / name
            if ready(prefix):
                print(f'复用 WT 依赖：{prefix}', flush=True)
                return prefix

    if offline:
        raise ValueError('未找到匹配当前依赖锁的离线环境，请先在线构建一次或传入 --dependency-prefix')
    prefix = Path(tempfile.mkdtemp(prefix='env-', dir=cache))
    print(f'正在从 conda-forge 准备 WT 依赖：{prefix}', flush=True)
    try:
        install(prefix, cache)
        if not ready(prefix):
            raise ValueError(f'WT 依赖安装不完整：{prefix}')
        pending = receipt.with_suffix('.tmp')
        pending.write_text(prefix.name, encoding='utf-8')
        os.replace(pending, receipt)
    except BaseException:
        shutil.rmtree(prefix, ignore_errors=True)
        raise
    return prefix
