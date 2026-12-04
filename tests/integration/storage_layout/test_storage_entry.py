"""实际子进程的输出从配置生成，隐藏入口保持隐藏。"""
import json
import os
from pathlib import Path
import sys
import subprocess
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import test_storage_layout as fixtures

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'scripts'))
import storage


class StorageEntryTests(unittest.TestCase):
    def test_research_child_writes_to_two_configured_area_locations(self):
        fixture = fixtures.StorageLayoutTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        script = fixture.root / 'research.py'
        script.write_text('import sys,os,json\nfrom pathlib import Path\n'
                          'root=Path(sys.argv[sys.argv.index("--output")+1]);root.mkdir(parents=True)\n'
                          '(root/"result.json").write_text(json.dumps(dict(configuration=os.environ["GUANHENG_STORAGE_CONFIG"])))', encoding='utf-8')
        for name in ('alpha', 'beta'):
            config, value = fixture.configuration(name)
            value['work']['research'] = name + '-experiments'
            config.write_text(json.dumps(value), encoding='utf-8')
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(storage.main(['--storage-config', str(config), 'research', '--python', sys.executable,
                                               '--script', str(script), '--topic', 'topic', '--experiment', 'trial']), 0)
            target = Path(value['work_root']) / (name + '-experiments') / 'topic/trial/result.json'
            self.assertEqual(json.loads(target.read_text())['configuration'], str(config))

    def backtest_case(self):
        fixture = fixtures.StorageLayoutTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config, _ = fixture.configuration('wtpy')
        return config, storage.StorageLayout.load(config, environment={})

    def test_formal_wtpy_result_separates_research_output_from_published_archive(self):
        config, layout = self.backtest_case()
        for entry, script in storage._WTPY_BACKTESTS.items():
            with self.subTest(entry=entry), patch.object(storage, '_call', return_value=0) as call:
                argv = ['--storage-config', str(config), 'backtest', '--python', sys.executable, '--entry', entry,
                        '--formal', '--topic', 'study', '--experiment', 'trial', '--', '--built-porter', 'porter']
                if entry in ('local-history', 'qmt-history'):
                    argv.extend(['--archive', 'frozen'])
                self.assertEqual(storage.main(argv), 0)
                command = call.call_args.args[0]
                self.assertIn(str(ROOT / 'strategies' / script), command)
                self.assertEqual(Path(command[command.index('--output') + 1]),
                                 layout.work_directory('research', 'trial', topic='study'))
                self.assertFalse(Path(command[command.index('--output') + 1]).exists())
                self.assertEqual(Path(command[command.index('--archive-root') + 1]), layout.path('formal_reports_root'))
                self.assertEqual(call.call_args.kwargs['env']['GUANHENG_STORAGE_CONFIG'], str(config))

    def test_windows_selects_porter_before_wtpy_and_preserves_dll_directories(self):
        config, layout = self.backtest_case()
        args = storage._parser().parse_args(['backtest', '--python', 'python', '--site', 'wt-site',
                                            '--dll-dir', 'deps', '--dll-dir', 'sdk', '--',
                                            '--archive', 'frozen', '--built-porter=porter.dll'])
        with patch.object(storage, 'os', SimpleNamespace(name='nt', environ={})), \
                patch.object(storage, '_call', return_value=0) as call:
            self.assertEqual(storage._backtest(args, layout), 0)
        command = call.call_args.args[0]
        self.assertEqual(command[:10], ['python', '-B', str(ROOT / 'src/QmtAdapters/wtpy_windows.py'),
                                        '--porter', 'porter.dll', '--site', 'wt-site', '--dll-dir', 'deps', '--dll-dir'])
        self.assertEqual(command[10:14], ['sdk', str(ROOT / 'strategies/strategy_v1_wtpy/run_archive.py'),
                                          '--archive', 'frozen'])
        self.assertNotIn('--archive-root', command)

    def test_explicit_installed_binding_preserves_the_old_command_and_root(self):
        config, layout = self.backtest_case()
        with patch.object(storage, '_call', return_value=0) as call:
            self.assertEqual(storage.main(['--storage-config', str(config), 'backtest', '--formal', '--python',
                                          sys.executable, '--', '--binding', 'original-installation',
                                          '--binding-sha256', 'abc', '--archive-label', 'Original']), 0)
            command = call.call_args.args[0]
            self.assertEqual(command[:7], [sys.executable, '-I', '-B', '-m', 'guanheng_wt_runtime.backtest_cli',
                                           '--work-root', str(layout.path('formal_reports_root'))])
            self.assertEqual(command[7:], ['--binding', 'original-installation', '--binding-sha256', 'abc',
                                            '--archive-label', 'Original'])

    def test_backtest_rejects_output_override_and_mixed_legacy_arguments(self):
        config, _ = self.backtest_case()
        for tail in (['--archive-root=wrong'], ['--out', 'wrong'], ['--archive', 'wrong'], ['--binding', 'old']):
            with self.subTest(tail=tail), patch.object(storage, '_call') as call:
                self.assertEqual(storage.main(['--storage-config', str(config), 'backtest', '--python', sys.executable,
                                               '--entry', 'cta', '--', *tail]), 2)
                call.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows hidden entry')
    def test_pythonw_worker_does_not_open_an_extra_console(self):
        with patch.object(storage.sys, 'executable', 'pythonw.exe'), patch.object(storage.subprocess, 'call', return_value=0) as call:
            storage._call(['owner-python', 'owner-entry'])
        self.assertEqual(call.call_args.kwargs['creationflags'], storage.subprocess.CREATE_NO_WINDOW)

    def test_viewer_requires_utf8_before_opening_any_config_or_log(self):
        result = subprocess.run([sys.executable, '-X', 'utf8=0', '-B', str(ROOT / 'scripts/storage_viewer.py'),
                                 '--storage-config', 'missing-config.json', '--log-file', 'missing-log.txt'],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('storage_viewer_utf8_interpreter_required', result.stderr)
        self.assertNotIn('FileNotFoundError', result.stderr)
