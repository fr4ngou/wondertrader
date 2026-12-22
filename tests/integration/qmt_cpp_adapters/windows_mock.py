"""使用 scripts/build.cmd native 生成的测试客户端，使用本机临时 mTLS 服务验收插件。"""
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BUILD = ROOT / 'build/wt-native'
RUNTIME = BUILD / 'runtime'
sys.path.insert(0, str(ROOT / 'scripts'))
from project_support.qmt_build_deps import native_build_lock


def check():
    probes = RUNTIME / 'tests'
    if not (probes / 'QmtPluginProbe.exe').is_file():
        raise SystemExit('Run scripts/build.cmd native first.')
    env = dict(os.environ, NO_PROXY='127.0.0.1,localhost', NO_GRPC_PROXY='127.0.0.1,localhost')
    with native_build_lock(BUILD):
        subprocess.run([sys.executable, '-I', '-B', ROOT / 'scripts/project_support/wtpy_package.py',
                        'verify', '--runtime', RUNTIME], check=True, cwd=ROOT, env=env)

        def run(script, *args):
            print('Running', script, flush=True)
            subprocess.run([sys.executable, '-I', '-B', HERE / script, *args],
                           check=True, cwd=ROOT, env=env, timeout=180)

        run('test_network_sdk.py')
        run('wtpy_local_history.py', '--reader-dir', RUNTIME)
        run('wtpy_live_sessions.py', '--runtime', RUNTIME)
        run('wtpy_bt_range_history.py', '--runtime', RUNTIME)
        run('plugin_rpc.py', probes / 'QmtPluginProbe.exe', '--parser-smoke', probes / 'QmtParserSmoke.exe',
            '--parser-library', RUNTIME / 'ParserQmtProxy.dll', '--dll-dir', RUNTIME)
        run('wtpy_cta_trader.py', '--library', RUNTIME / 'TraderQmtProxy.dll',
            '--parser-library', RUNTIME / 'ParserQmtProxy.dll', '--sdk-library', RUNTIME / 'QmtProxySdk.dll')
    print('PASS: loopback SDK, native QMT Parser/Trader, command recovery and WT CTA')


if __name__ == '__main__':
    check()
