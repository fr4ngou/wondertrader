"""让 Windows 在 wtpy/pandas 初始化前加载与本次构建一致的 Porter 和 MSVC 运行库。"""
import argparse
import ctypes
import hashlib
from importlib.machinery import PathFinder
import os
from pathlib import Path
import runpy
import sys

# 实盘入口返回后，宿主仍可能由后台线程继续运行。句柄随进程存活。
_native_handles = []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--porter', required=True, type=Path, help='本次构建的 WtPorter.dll 或 WtBtPorter.dll')
    parser.add_argument('--site', type=Path, help='含私有 wtpy 软件包的父目录，缺省使用当前环境')
    parser.add_argument('--dll-dir', action='append', type=Path, default=[], help='依赖 DLL 目录，可重复')
    parser.add_argument('--trace-dll', type=Path, help='可选的原生异常诊断 DLL')
    parser.add_argument('script', type=Path, help='要运行的 wtpy 实盘或回测入口')
    parser.add_argument('args', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if os.name != 'nt' or ctypes.sizeof(ctypes.c_void_p) != 8:
        parser.error('需要 64 位 Windows Python')
    if 'wtpy' in sys.modules or 'pandas' in sys.modules:
        parser.error('请从新 Python 进程启动，宿主需要先加载 Porter')
    built = args.porter.resolve(strict=True)
    if built.name.lower() not in ('wtporter.dll', 'wtbtporter.dll'):
        parser.error('--porter 需要指定 WT 实盘或回测 DLL')
    paths = [str(args.site.resolve(strict=True))] if args.site else sys.path
    spec = PathFinder.find_spec('wtpy', paths)  # 查找包位置，不能先 import wtpy。
    if spec is None or not spec.origin:
        parser.error('找不到指定环境的 wtpy 软件包')
    package = Path(spec.origin).parent
    installed = (package / 'wrapper' / 'x64' / built.name).resolve(strict=True)
    if built != installed and (hashlib.sha256(built.read_bytes()).digest() !=
                               hashlib.sha256(installed.read_bytes()).digest()):
        parser.error('wtpy 安装目录中的 Porter 与指定构建不一致')

    directories = list(dict.fromkeys([p.resolve(strict=True) for p in args.dll_dir] + [built.parent]))
    # 这些句柄必须覆盖整个策略运行。MSVCP140 若由较旧的 pandas 首先加载，
    # Windows 会在整个进程内按同名复用，现代 MSVC 的 mutex 就可能访问空指针。
    _native_handles.extend(os.add_dll_directory(str(p)) for p in directories)
    runtime = next((p / 'msvcp140.dll' for p in directories if (p / 'msvcp140.dll').is_file()), None)
    if runtime:
        _native_handles.append(ctypes.WinDLL(str(runtime)))
    _native_handles.append(ctypes.WinDLL(str(installed)))
    if args.trace_dll:
        trace = ctypes.WinDLL(str(args.trace_dll.resolve(strict=True)))
        if not trace.install_av_trace():
            raise RuntimeError('Failed to register the native diagnostic')
        _native_handles.append(trace)
    script = args.script.resolve(strict=True)
    sys.path[:0] = [str(package.parent), str(script.parent)]
    sys.argv = [str(script), *args.args]
    runpy.run_path(str(script), run_name='__main__', init_globals={'_wt_preloaded_build': built})


if __name__ == '__main__':
    main()
