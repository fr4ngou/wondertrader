"""Windows 发行包入口。校验公开材料，在当前用户目录安装固定依赖后启动管理器。"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import venv


def verify(root):
    with (root/'SHA256.json').open(encoding='ascii') as stream:
        manifest = json.load(stream)
    for name, expected in manifest.items():
        file = (root/name).resolve(strict=True)
        if not file.is_relative_to(root) or sha256(file.read_bytes()).hexdigest() != expected:
            raise ValueError(f'发行文件校验失败 {name}')
    return root/'src/QmtAdapters/distribution/windows-cp312.lock'


def runtime(lock, root):
    import msvcrt
    # 相同依赖和基解释器复用；更新时为新锁建立独立环境，已有 Proxy 继续持有原环境。
    identity = sha256(lock.read_bytes() + os.fsencode(sys.executable) + sys.version.encode()).hexdigest()
    env = Path(os.environ['LOCALAPPDATA'])/'QmtProxyManager'/'runtimes'/identity
    env.parent.mkdir(parents=True, exist_ok=True)
    python = env/'Scripts/python.exe'
    ready = env/'installed'
    if ready.is_file() and python.is_file():
        return python
    with env.with_suffix('.lock').open('a+b') as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError('另一管理器正在安装相同运行环境，完成后请重新启动') from exc
        if not ready.is_file() or not python.is_file():
            venv.EnvBuilder(with_pip=True).create(env)
            subprocess.run([str(python), '-I', '-m', 'pip', '--isolated', '--disable-pip-version-check',
                            'install', '--no-index', '--only-binary=:all:', '--find-links', str(root/'wheels'),
                            '--require-hashes', '-r', str(lock)], check=True)
            subprocess.run([str(python), '-I', '-m', 'pip', '--isolated', 'check'], check=True)
            subprocess.run([str(python), '-I', '-B', str(root/'launch.py'), '--smoke-runtime'], check=True)
            ready.write_text(identity, encoding='ascii')
    return python


def smoke(root):
    """由已安装的解释器运行，验证原生依赖、模型生成器及 UI 导入，始终不启动实例。"""
    import tkinter
    tkinter.Tcl()
    adapter = root/'src/QmtAdapters'
    sys.path[:0] = [str(adapter), str(root/'connectors/qmt_shm/agent'), str(root/'connectors/qmt_shm/host')]
    from proxy import pair, server
    from proxy.generate import generate
    from shm import channel
    from manager import autostart
    from manager.desktop import Manager
    with TemporaryDirectory() as folder:
        if generate(Path(folder)):
            raise RuntimeError('gRPC 客户端生成失败')
        sys.path.insert(0, folder)
        from proxy import services, trades, market
        from qmt.proxy.v1 import history_pb2_grpc
    print('PASS: Windows Tk, Proxy/Agent generator, gRPC runtime and SDK')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='离线检查；不启动 GUI 或 Proxy')
    parser.add_argument('--smoke-runtime', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (sys.platform != 'win32' or sys.version_info[:2] != (3, 12)
            or platform.python_implementation() != 'CPython'
            or struct.calcsize('P') != 8 or platform.machine().lower() not in ('amd64', 'x86_64')):
        parser.error('发行包需要 Windows 上的 CPython 3.12 x64（含 Tk 和 venv），可设置 QMT_MANAGER_PYTHON')
    root = Path(__file__).resolve().parent
    if args.smoke_runtime:
        smoke(root)
        return
    python = runtime(verify(root), root)
    if args.check:
        subprocess.run([str(python), '-I', '-B', str(root/'launch.py'), '--smoke-runtime'], check=True)
        return
    # GUI 用同一环境的 pythonw。管理器窗口关闭后由其管理的 Proxy 可继续运行。
    subprocess.Popen([str(python.with_name('pythonw.exe')), '-I', '-B',
                      str(root/'src/QmtAdapters/qmt_manager.py')], cwd=root)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
