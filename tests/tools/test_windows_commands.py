"""在临时工程内验证安装和更新，不连接 QMT。"""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/project_support/windows.py'


class WindowsCommandsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        spec = importlib.util.spec_from_file_location('windows', SCRIPT)
        self.commands = importlib.util.module_from_spec(spec)
        self.commands.__file__ = str(Path(directory.name) / 'test project/scripts/project_support/windows.py')
        spec.loader.exec_module(self.commands)

    def test_new_config_selects_wtpy_and_reinstall_keeps_private_config(self):
        win = self.commands
        win.configure()
        fields = json.loads(win.CONFIG.read_bytes())
        for key in ('backtest_python', 'online_python'):
            self.assertEqual(Path(fields[key]), win.BUILD / 'wtpy/Scripts/python.exe')
        self.assertTrue(Path(fields['backtest_archive_root']).is_dir())
        self.assertNotIn('native_wt_monitor_config', fields)
        win.CONFIG.write_bytes(b'{"qmt_market_pair_dir":"D:/private"}')
        win.configure()
        self.assertEqual(win.CONFIG.read_bytes(), b'{"qmt_market_pair_dir":"D:/private"}')

    def test_installer_reads_pip_mirror_without_changing_explicit_uv_index(self):
        index = 'https://mirrors.aliyun.com/pypi/simple/'
        with patch.dict(os.environ, {}, clear=True), patch.object(self.commands.subprocess, 'run') as pip:
            pip.return_value.stdout = index + '\n'
            self.assertEqual(self.commands.pip_environment()['UV_DEFAULT_INDEX'], index)
            self.assertNotIn('UV_DEFAULT_INDEX', os.environ)
            os.environ['UV_DEFAULT_INDEX'] = 'https://pypi.org/simple/'
            self.assertEqual(self.commands.pip_environment(), dict(os.environ))

    def test_full_build_includes_collection_and_preserves_last_good_web_on_failure(self):
        win = self.commands
        win.configure()
        win.GH.parent.mkdir(parents=True)
        win.GH.touch()
        old = win.WEB / 'dist/index.html'
        old.parent.mkdir()
        old.write_text('original')
        new = win.APP / 'console/dist/index.html'
        new.parent.mkdir(parents=True)
        with patch.object(win, 'npm'), patch.object(win, 'run') as run:
            with self.assertRaises(ValueError):
                win.build('guanheng')
            self.assertEqual(old.read_text(), 'original')
            new.write_text('updated')
            win.build('all')
        self.assertEqual(old.read_text(), 'updated')
        self.assertTrue(win.CONFIG.exists())
        self.assertEqual([call.args[-2:] for call in run.call_args_list],
                         [('qmt-proxy', '--no-zip'), (win.MANAGER, '--check'), ('adapters', '--collection')])

    def test_check_uses_offline_demos_and_separate_archives(self):
        win = self.commands
        win.configure()
        with patch.object(win, 'run') as run:
            win.check()
        demos = [c for c in run.call_args_list if 'env' in c.kwargs]
        self.assertEqual([c.args[2].parent.name for c in demos], ['cta', 'hft'])
        for call in demos:
            self.assertEqual(call.args[2].name, 'runBT.py')
            self.assertEqual(call.args[0], win.WT)
            archive = Path(call.kwargs['env']['GUANHENG_BACKTEST_ARCHIVE_ROOT'])
            self.assertNotEqual(archive, win.BUILD / 'backtests')
            self.assertFalse(archive.exists())
