"""生成 QMT Proxy 服务和管理器，保留原生构建命令别名。"""
import argparse
import os
from pathlib import Path

from project_support import qmt_manager_build, wt_native_build

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='target', required=True)
    proxy = commands.add_parser('qmt-proxy', aliases=['manager'], help='生成 QMT Proxy 服务、管理器和 Agent 生成材料')
    proxy.add_argument('--output', type=Path, default=ROOT/'build/qmt-proxy-manager')
    proxy.add_argument('--wheelhouse', type=Path)
    proxy.add_argument('--index-url', help='从指定镜像下载锁定的依赖，失败时重试 PyPI')
    proxy.add_argument('--no-zip', action='store_true', help='直接生成可运行目录，不创建 ZIP')
    adapters = commands.add_parser('adapters')
    adapters.add_argument('--output', type=Path, default=ROOT/'build/wt-native')
    adapters.add_argument('--dependency-prefix', type=Path)
    adapters.add_argument('--regression-probes', action='store_true')
    adapters.add_argument('--collection', action='store_true', help='兼容参数，完整构建已包含采集组件')
    args = parser.parse_args()
    if args.target in ('qmt-proxy', 'manager'):
        try:
            print(qmt_manager_build.build(ROOT, args.output, args.wheelhouse, directory_only=args.no_zip,
                                          index_url=args.index_url))
        except FileExistsError as error:
            proxy.error(str(error))
        return
    # 原有 --collection 和 --regression-probes 均已包含在全量目标中。
    options = ['--output', str(args.output)]
    if args.dependency_prefix:
        options += ['--dependency-prefix', str(args.dependency_prefix)]
    python = ROOT / ('build/wtpy/Scripts/python.exe' if os.name == 'nt' else 'build/wtpy/bin/python')
    if args.output.resolve() == (ROOT / 'build/wt-native').resolve() and python.is_file():
        options += ['--python', str(python)]
    wt_native_build.main(options)


if __name__ == '__main__':
    main()
