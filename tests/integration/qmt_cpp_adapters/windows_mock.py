"""在 scripts/build.cmd 之后增量构建测试客户端，使用本机临时 mTLS 服务验收插件。"""
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BUILD = ROOT / 'build/qmt-adapters'
RUNTIME = BUILD / 'runtime'
sys.path.insert(0, str(ROOT / 'scripts'))
from project_support.qmt_build_deps import native_build_lock


def check():
    cache = BUILD / 'CMakeCache.txt'
    if not cache.is_file() or not (RUNTIME / 'QmtProxySdk.dll').is_file():
        raise SystemExit('Run scripts/build.cmd first.')
    # 仅读取上次构建的依赖路径。验收不安装依赖，也不重新发布运行包。
    prefix, = (Path(line.split('=', 1)[1]) for line in cache.read_text(encoding='utf8').splitlines()
               if line.startswith('CMAKE_PREFIX_PATH:'))
    if prefix.name.lower() == 'library':
        prefix = prefix.parent
    env = dict(os.environ, NO_PROXY='127.0.0.1,localhost', NO_GRPC_PROXY='127.0.0.1,localhost')
    with native_build_lock(BUILD):
        subprocess.run(['powershell.exe', '-NoProfile', '-File', ROOT / 'src/QmtAdapters/compile-windows.ps1',
                        '-DependencyPrefix', prefix, '-BuildDirectory', BUILD, '-RegressionProbes'],
                       check=True, cwd=ROOT, env=env)

        def run(script, *args):
            print('Running', script, flush=True)
            subprocess.run([sys.executable, '-I', '-B', HERE / script, *args],
                           check=True, cwd=ROOT, env=env, timeout=180)

        run('test_network_sdk.py')
        run('plugin_rpc.py', BUILD / 'QmtPluginProbe.exe', '--parser-smoke', BUILD / 'QmtParserSmoke.exe',
            '--parser-library', BUILD / 'ParserQmtProxy.dll', '--dll-dir', RUNTIME)
        run('wtpy_cta_trader.py', '--library', RUNTIME / 'TraderQmtProxy.dll',
            '--parser-library', RUNTIME / 'ParserQmtProxy.dll', '--sdk-library', RUNTIME / 'QmtProxySdk.dll')
    print('PASS: loopback SDK, native QMT Parser/Trader, command recovery and original WT CTA')


if __name__ == '__main__':
    check()
