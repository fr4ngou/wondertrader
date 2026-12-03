"""通过前台模板启动实际 Uvicorn 进程和只读 Web 路由。"""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest

ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = ROOT / 'scripts/runtime_templates/observer-web.py'


def test_web_foreground_serves_and_closes(tmp_path):
    """配置指定监听地址与日志，退出沿应用生命周期回收线程。"""
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    config = tmp_path / 'web.json'
    config.write_text(json.dumps({'port': port, 'log_file': 'web.log'}), encoding='utf8')
    command = """
import runpy
import signal
import sys
from threading import Thread

def stop():
    sys.stdin.readline()
    signal.raise_signal(signal.SIGINT)

Thread(target=stop, daemon=True).start()
sys.argv = [sys.argv[1], 'run', '--config', sys.argv[2]]
runpy.run_path(sys.argv[0], run_name='__main__')
"""
    env = os.environ | {'PYTHONPATH': str(ROOT / 'apps/guanheng')}
    with subprocess.Popen([sys.executable, '-B', '-c', command, str(TEMPLATE), str(config)],
                          stdin=subprocess.PIPE, env=env) as process:
        url = f'http://127.0.0.1:{port}/v1/ui/wt-runtime'
        try:
            deadline = time.monotonic() + 15
            while True:
                try:
                    with urlopen(url, timeout=1) as response:
                        assert json.load(response)['read_only'] is True
                    break
                except (URLError, TimeoutError):
                    if time.monotonic() >= deadline or process.poll() is not None:
                        raise
                    time.sleep(.05)
            with pytest.raises(HTTPError) as error:
                urlopen(Request(url, method='POST'), timeout=2)
            assert error.value.code == 405
            error.value.close()
            process.stdin.write(b'\n')
            process.stdin.flush()
            assert process.wait(timeout=10) == 0
        finally:
            if process.poll() is None:
                process.kill()
    assert 'Application shutdown complete' in (tmp_path / 'web.log').read_text(encoding='utf8')
