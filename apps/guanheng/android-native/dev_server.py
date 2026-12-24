"""Run an isolated Guanheng Server for the Android debug build."""

import argparse
from getpass import GetPassWarning, getpass
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from warnings import catch_warnings, simplefilter

ROOT = Path(__file__).resolve().parents[3]
APP = ROOT / 'apps/guanheng'
sys.path[:0] = [str(ROOT / 'apps/guanheng_manager'), str(APP)]

from guanheng_manager.configuration import initialize_settings  # noqa: E402
from guanheng_manager.connections import adapter_imports  # noqa: E402
from guanheng_manager.server import run  # noqa: E402
from guanheng_manager.state import Store, private_root  # noqa: E402
from guanheng_manager.user_auth import set_account  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=19120)
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error('Choose a development port between 1024 and 65535.')
    frontend = APP / 'console/dist'
    if not (frontend / 'index.html').is_file():
        parser.error('Build the React console with npm run build first.')
    with catch_warnings():
        simplefilter('error', GetPassWarning)
        try:
            password = getpass('Temporary password for android-fixture (15+ characters): ')
        except (EOFError, GetPassWarning):
            parser.error('Use an interactive terminal with hidden password entry.')
    if not 15 <= len(password) <= 256:
        parser.error('The temporary password must contain 15 to 256 characters.')
    adapter_imports()
    with TemporaryDirectory(prefix='guanheng-android-') as fixture:
        root = Path(fixture)
        store = Store(root)
        version = initialize_settings(store)
        _, config = store.current()
        store.publish(config | {
            'web_port': args.port, 'static_directory': str(frontend),
            'autostart_services': [], 'allow_group_control': False,
            'storage_root': str(root / 'storage'), 'backtest_archive_root': str(root / 'backtests'),
        }, version)
        set_account(private_root(root, True) / 'operator.json', 'android-fixture', password)
        print(f'Guanheng mock: http://127.0.0.1:{args.port}', flush=True)
        return run(root, True)


if __name__ == '__main__':
    raise SystemExit(main())
