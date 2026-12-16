"""Build Guanheng and check the login and UI against a temporary Windows mock deployment."""

from http.client import HTTPConnection
import os
from pathlib import Path
from secrets import token_urlsafe
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parent))
from windows import APP, BUILD, ROOT, npm  # noqa: E402

sys.path[:0] = [str(ROOT / 'apps/guanheng_manager'), str(APP)]
from guanheng_manager.configuration import initialize_settings  # noqa: E402
from guanheng_manager.connections import adapter_imports  # noqa: E402
from guanheng_manager.state import Store, private_root  # noqa: E402
from guanheng_manager.user_auth import set_account  # noqa: E402


def available_port():
    with socket.socket() as reservation:
        reservation.bind(('127.0.0.1', 0))
        return reservation.getsockname()[1]


def wait_for_login(port, worker):
    deadline = monotonic() + 25
    while monotonic() < deadline and worker.poll() is None:
        connection = HTTPConnection('127.0.0.1', port, timeout=1)
        try:
            connection.request('GET', '/v1/auth/setup')
            with connection.getresponse() as response:
                if response.status == 200:
                    return
        except OSError:
            sleep(.25)
        finally:
            connection.close()
    raise RuntimeError('Mock Guanheng did not start. Check the preceding server output.')


def main():
    npm('run', 'build')
    adapter_imports()
    port = available_port()
    password = token_urlsafe(24)
    with TemporaryDirectory(prefix='guanheng-browser-') as directory:
        root = Path(directory)
        store = Store(root)
        version = initialize_settings(store)
        _, config = store.current()
        store.publish(config | {
            'web_port': port, 'autostart_services': [], 'allow_group_control': False,
            'storage_root': str(root / 'storage'), 'backtest_archive_root': str(root / 'backtests'),
            'static_directory': str(APP / 'console/dist'),
        }, version)
        set_account(private_root(root, True) / 'operator.json', 'browser-test', password)
        command = [sys.executable, '-I', '-B', str(ROOT / 'scripts/guanheng_manager.py'), 'server',
                   '--root', directory, '--mock']
        worker = subprocess.Popen(command, cwd=ROOT, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        try:
            wait_for_login(port, worker)
            args = ['run', 'check:browser', '--',
                    f'http://127.0.0.1:{port}', str(BUILD / 'guanheng-browser-check')]
            # Use the project's Node toolchain. Pass the throwaway password only to the browser check.
            os.environ['GUANHENG_BROWSER_TEST_PASSWORD'] = password
            try:
                npm(*args)
            finally:
                os.environ.pop('GUANHENG_BROWSER_TEST_PASSWORD', None)
        finally:
            if worker.poll() is None:
                worker.send_signal(signal.CTRL_BREAK_EVENT)
                try:
                    worker.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait()


if __name__ == '__main__':
    main()
