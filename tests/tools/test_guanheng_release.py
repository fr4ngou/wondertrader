import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from project_support import guanheng_release as release

spec = importlib.util.spec_from_file_location('packaged_launch', ROOT/release.TEMPLATES/'launch.py')
launch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launch)


class ReleaseTest(unittest.TestCase):
    def test_package_reuses_components_and_preserves_last_good_release(self):
        with tempfile.TemporaryDirectory() as directory:
            build = Path(directory)
            sample = build / 'sample'
            sample.write_bytes(b'example')
            with patch.object(release, 'native_identity', return_value='native-one'):
                release.publish(ROOT, build, 'native', dict.fromkeys(release.NATIVE, sample), native_inputs='native-one')
                for role in ('wtpy', 'observer'):
                    files = {'fixture': sample}
                    if role == 'wtpy':
                        files = dict.fromkeys(release.REQUIRED_STRATEGY, sample)
                        files.update(release.date_basefiles(ROOT, build))
                    release.publish(ROOT, build, role, files)
                target = release.assemble(ROOT, build, build / 'dist')
                before = target.read_bytes()
                with ZipFile(target) as package:
                    receipts = json.loads(package.read('RELEASE.json'))
                    self.assertEqual(set(receipts), {'observer', 'wtpy', 'native'})
                    self.assertEqual(package.read('native/sdk/QmtProxySdk.dll'), b'example')
                    self.assertIn('Backtest.cmd', package.namelist())
                    self.assertIn(b'launch.py" strategy %*', package.read('Run-Strategy.cmd'))
                    config = json.loads(package.read('strategy.example.json'))
                    self.assertEqual(config['binding_id'], '')
                    self.assertNotIn('current_input', config)
                    for entry in (*release.REQUIRED_STRATEGY, *release.DATE_FILES):
                        self.assertIn('wtpy/' + entry, package.namelist())
                    self.assertIn('20250204', json.loads(package.read('wtpy/backtest/basefiles/holidays.json'))['CHINA'])
                    self.assertEqual(json.loads(package.read('wtpy/backtest/basefiles/calendar_coverage.json'))['last_day'],
                                     '2026-12-31')
                    contracts = json.loads(package.read('wtpy/backtest/basefiles/contracts.json'))
                    self.assertEqual(sum(len(group) for group in contracts.values()), 8)
                    self.assertIn('159780', contracts['SZSE'])
                    self.assertIn('588030', contracts['SSE'])
                    fees = json.loads(package.read('wtpy/backtest/basefiles/fees.json'))
                    self.assertEqual(set(fees), {'SSE.ETF', 'SZSE.ETF'})
                    self.assertEqual(fees['SZSE.ETF']['open'], 0.0003)
                    self.assertIn(b'launch.py" backtest %*', package.read('Backtest.cmd'))

            with patch.object(release, 'native_identity', return_value='native-two'):
                with self.assertRaisesRegex(ValueError, '原生输入'):
                    release.assemble(ROOT, build, target.parent)
            with ZipFile(release.component(build, 'wtpy'), 'a') as archive:
                archive.writestr('unexpected', 'extra')
            with patch.object(release, 'native_identity', return_value='native-one'):
                with self.assertRaisesRegex(ValueError, '清单'):
                    release.assemble(ROOT, build, target.parent)
            self.assertEqual(target.read_bytes(), before)

    def test_backtest_uses_dates_from_installed_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            settings = root/'settings.json'
            pointer = root/'settings-path.txt'
            pointer.write_text(str(settings), encoding='utf8')
            cfg = json.loads((ROOT/release.TEMPLATES/'config.example.json').read_bytes())
            cfg.update(backtest_start='2025-06-03', backtest_end='2025-06-30', history_loader='loader.json')
            settings.write_text(json.dumps(cfg), encoding='utf8')
            with patch.multiple(launch, ROOT=root, INSTALL=root/'installed', SETTINGS=pointer), \
                    patch.object(launch.subprocess, 'call', return_value=0) as call:
                self.assertEqual(launch.start('backtest', None), 0)
                args = call.call_args.args[0]
                self.assertIn(root/'wtpy/strategies/strategy_v1_wtpy/run_date_backtest.py', args)
                self.assertEqual(args[args.index('--base-dir') + 1], root/'wtpy/backtest/basefiles')
                self.assertEqual(args[args.index('--start') + 1], '2025-06-03')
                self.assertEqual(args[args.index('--end') + 1], '2025-06-30')
                self.assertEqual(args[args.index('--loader') + 1], root/'loader.json')
                self.assertNotIn('--archive', args)
                for client_config, expected in (('sdk/client.json', 'sdk/client.json'), ('', 'pair/client.json')):
                    cfg.update(history_loader='', client_config=client_config, pair='pair')
                    settings.write_text(json.dumps(cfg), encoding='utf8')
                    launch.start('backtest', None)
                    args = call.call_args.args[0]
                    self.assertEqual(args[args.index('--client-config') + 1], root/expected)
                    self.assertNotIn('--loader', args)
                cfg['history_loader'] = 'loader.json'
                cfg.update(backtest_base_dir='private-base', initial_capital_cny='50000')
                settings.write_text(json.dumps(cfg), encoding='utf8')
                launch.start('backtest', None)
                args = call.call_args.args[0]
                self.assertEqual(args[args.index('--base-dir') + 1], root/'private-base')
                self.assertEqual(args[args.index('--initial-capital-cny') + 1], '50000')
                cfg.update(frozen_archive='legacy', backtest_end='')
                settings.write_text(json.dumps(cfg), encoding='utf8')
                with self.assertRaisesRegex(ValueError, 'backtest_end'):
                    launch.start('backtest', None)
                del cfg['backtest_start']
                settings.write_text(json.dumps(cfg), encoding='utf8')
                launch.start('backtest', None)
                self.assertIn(root/'wtpy/strategies/strategy_v1_wtpy/run_archive.py', call.call_args.args[0])

    def test_console_build_includes_current_typescript_sources(self):
        declaration = json.loads((ROOT / 'config/observer-source.json').read_bytes())['frontend']
        sources = subprocess.check_output(
            ['git', 'ls-files', declaration['project'] + '/src'], cwd=ROOT, text=True).splitlines()
        self.assertTrue(set(sources) <= set(declaration['files']))

if __name__ == '__main__':
    unittest.main()
