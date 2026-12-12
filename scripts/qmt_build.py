"""生成 QMT Proxy 服务和管理器，或构建 WonderTrader 的三个 QMT 原生库。"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import mkdtemp

from project_support import qmt_build_deps, qmt_manager_build

ROOT = Path(__file__).resolve().parents[1]


def build_runtime(build, deps, regression_probes=False, collection=False):
    """先组装新的依赖和插件，完整后替换可部署目录。调用者持有构建锁。"""
    runtime = build / 'runtime'
    temporary = Path(mkdtemp(prefix='.runtime-', dir=build))
    stage = temporary / 'next'
    previous = temporary / 'previous'
    published = False
    try:
        command = ['powershell.exe', '-NoProfile', '-File', str(ROOT/'src/QmtAdapters/compile-windows.ps1'),
                   '-DependencyPrefix', str(deps), '-BuildDirectory', str(build), '-RuntimeOutput', str(stage)]
        if regression_probes:
            command.append('-RegressionProbes')
        if collection:
            command.append('-Collection')
        subprocess.run(command, check=True)
        binaries = ['ParserQmtProxy.dll', 'TraderQmtProxy.dll', 'sdk/QmtProxySdk.dll']
        if collection:
            binaries.extend(['QuoteFactory.exe', 'WtDataStorage.dll'])
        for source in (build/path for path in binaries):
            shutil.copy2(source, stage/source.name)

        if runtime.exists():
            runtime.rename(previous)
        try:
            stage.rename(runtime)
            published = True
        except OSError:
            if previous.exists():
                try:
                    previous.rename(runtime)
                except OSError as rollback_error:
                    raise RuntimeError(f'旧运行包保留在 {previous}，自动恢复失败') from rollback_error
            raise
    finally:
        if published or not previous.exists():
            shutil.rmtree(temporary, ignore_errors=True)
    return runtime


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='target', required=True)
    proxy = commands.add_parser('qmt-proxy', aliases=['manager'], help='生成 QMT Proxy 服务、管理器和 Agent 生成材料')
    proxy.add_argument('--output', type=Path, default=ROOT/'build/qmt-proxy-manager')
    proxy.add_argument('--wheelhouse', type=Path)
    proxy.add_argument('--index-url', help='从指定镜像下载锁定的依赖，失败时重试 PyPI')
    proxy.add_argument('--no-zip', action='store_true', help='直接生成可运行目录，不创建 ZIP')
    adapters = commands.add_parser('adapters')
    adapters.add_argument('--output', type=Path, default=ROOT/'build/qmt-adapters')
    adapters.add_argument('--dependency-prefix', type=Path)
    adapters.add_argument('--regression-probes', action='store_true')
    adapters.add_argument('--collection', action='store_true', help='同时构建同版本的 QuoteFactory 和 WT Writer')
    args = parser.parse_args()
    if args.target in ('qmt-proxy', 'manager'):
        try:
            print(qmt_manager_build.build(ROOT, args.output, args.wheelhouse, directory_only=args.no_zip,
                                          index_url=args.index_url))
        except FileExistsError as error:
            proxy.error(str(error))
        return
    if os.name != 'nt':
        parser.error('adapters requires Windows x64 and Visual Studio C++ Build Tools')
    build = args.output.resolve()
    with qmt_build_deps.native_build_lock(build):
        deps = qmt_build_deps.dependency_prefix(build, args.dependency_prefix)
        print(build_runtime(build, deps, args.regression_probes, args.collection))


if __name__ == '__main__':
    main()
