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

    def test_catalog_setup_retries_other_source_then_keeps_existing_and_custom_catalog(self):
        import subprocess
        win = self.commands
        win.configure()
        catalog = win.WEB / 'security-catalog.json'
        with patch.dict(os.environ, {}, clear=True), patch.object(win, 'run') as run:
            run.side_effect = [subprocess.TimeoutExpired('baostock', 180), None]
            win.setup_catalog()
            self.assertEqual([call.args[-3] for call in run.call_args_list], ['baostock', 'eastmoney'])
            catalog.write_text('keep')
            win.setup_catalog()
            self.assertEqual(catalog.read_text(), 'keep')
            catalog.unlink()
            win.CONFIG.write_text('{"security_catalog_file":"custom.json"}')
            win.setup_catalog()
            self.assertEqual(run.call_count, 2)

    def test_no_business_or_multiple_business_instances_never_choose_collection(self):
        import sqlite3
        from scripts.project_support.guanheng_start import launch_environment
        win = self.commands
        win.configure()
        catalog = win.WEB / 'security-catalog.json'
        catalog.touch()
        manager = win.MANAGER.parent
        manager.mkdir(parents=True)
        db = sqlite3.connect(manager / 'instances.sqlite3')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE managed_instances(instance_id, role, pair)')
        db.execute("INSERT INTO managed_instances VALUES ('collection','collection','capture')")
        with patch.dict(os.environ, {}, clear=True), patch('subprocess.Popen') as popen:
            for count in (0, 2):
                db.executemany("INSERT INTO managed_instances VALUES (?, 'business', 'biz')", [(i,) for i in range(count)])
                db.commit()
                with launch_environment(win.CONFIG, manager, win.GH, 'observer') as env:
                    self.assertEqual(env, {'GUANHENG_SECURITY_CATALOG_FILE': str(catalog)})
            win.CONFIG.write_text('{"security_catalog_file":"custom.json","qmt_market_client_config":"manual"}')
            with patch('scripts.project_support.guanheng_start._business') as lookup:
                with launch_environment(win.CONFIG, manager, win.GH, 'observer') as env:
                    self.assertEqual(env, {})
                lookup.assert_not_called()
            popen.assert_not_called()

    def test_baostock_skips_weekends_and_rejects_truncated_pages(self):
        from datetime import date
        from unittest.mock import Mock
        from scripts import build_security_catalog as catalog
        bs = Mock()
        bs.login.return_value.error_code = '0'
        symbols = ['sh.600519', 'sz.002594', 'sh.510300', 'sz.159919', 'sh.000300', 'sz.399001', 'bj.920001']
        rows = [[code, '1', code] for code in symbols]

        def cursor(data, size=2000):
            result = Mock(error_code='0', data=data, per_page_count=size)
            result.next.side_effect = [True] * len(data) + [False]
            result.get_row_data.side_effect = data
            return result

        bs.query_all_stock.side_effect = [cursor([]), cursor(rows), cursor(rows, len(rows))]
        with patch.object(catalog, 'directory') as generate:
            generate.return_value = {'source': {'counts': {}}}
            result = catalog.baostock_directory(bs, date(2026, 12, 12))
            self.assertEqual(result['source']['date'], '2026-12-10')
            read = generate.call_args.args[0]
            self.assertEqual([read(kind, 1)['total'] for kind in catalog.MARKETS], [2, 2, 2])
            with self.assertRaisesRegex(RuntimeError, '未完整'):
                catalog.baostock_directory(bs, date(2026, 12, 11))
            generate.assert_called_once()
        self.assertEqual(bs.logout.call_count, 2)
