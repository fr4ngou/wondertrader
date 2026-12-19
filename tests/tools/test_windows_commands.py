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

    def test_setup_skips_standalone_config_and_preserves_legacy_file(self):
        win = self.commands
        win.configure()
        self.assertFalse(win.CONFIG.exists())
        self.assertTrue((win.BUILD / 'backtests').is_dir())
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
        win.WT.parent.mkdir(parents=True, exist_ok=True)
        win.WT.touch()
        old = win.WEB / 'dist/index.html'
        old.parent.mkdir()
        old.write_text('original')
        new = win.APP / 'console/dist/index.html'
        new.parent.mkdir(parents=True)
        with patch.object(win, 'npm'), patch.object(win, 'pip_index', return_value=None), patch.object(win, 'run') as run:
            with self.assertRaises(ValueError):
                win.build('guanheng')
            self.assertEqual(old.read_text(), 'original')
            new.write_text('updated')
            win.build('all')
        self.assertEqual(old.read_text(), 'updated')
        self.assertFalse(win.CONFIG.exists())
        generated = ('--output', win.BUILD / 'qmt-stubs')
        self.assertEqual([call.args[-2:] for call in run.call_args_list],
                         [generated, ('qmt-proxy', '--no-zip'), (win.MANAGER, '--check'),
                          ('--python', win.WT), generated, (win.ROOT / 'scripts/guanheng_manager.py', 'initialize')])

    def test_native_aliases_and_profile_install_before_monitor_initialization(self):
        win = self.commands
        win.WT.parent.mkdir(parents=True)
        win.WT.touch()
        for name in ('native', 'native-core', 'adapters'):
            with self.subTest(name=name), patch.object(win, 'run') as run:
                win.build(name)
                build, init = run.call_args_list
                profile = ('--core',) if name == 'native-core' else ()
                self.assertEqual(build.args[2:], (win.SUPPORT/'wt_native_build.py', '--python', win.WT, *profile))
                self.assertEqual(init.args[-1], 'initialize')
                run.reset_mock()
                run.side_effect = ValueError('build failed')
                with self.assertRaisesRegex(ValueError, 'build failed'):
                    win.build(name)
                self.assertEqual(run.call_count, 1)

    def test_setup_does_not_load_wt_before_build(self):
        win = self.commands
        with patch.object(win, 'run') as run, patch.object(win, 'npm'), patch.object(win, 'sync_server'), \
             patch.object(win, 'pip_environment', return_value={}), patch.object(win, 'setup_catalog'), \
             patch.object(win.venv, 'EnvBuilder'), patch('sys.path', []):
            win.setup()
        for call in run.call_args_list:
            self.assertNotIn('initialize', call.args)
            self.assertNotIn('wtpy.monitor', str(call.args))

    def test_proxy_uses_configured_mirror_without_exposing_private_credentials(self):
        win = self.commands
        index = 'https://mirrors.aliyun.com/pypi/simple/'
        with patch.dict(os.environ, {'PIP_INDEX_URL': index}), patch.object(win, 'run') as run:
            win.build('qmt-proxy')
            self.assertEqual(run.call_args_list[0].args[-2:], ('--index-url', index))
            for url in ('https://user:password@example.com/', 'http://example.com/', 'https://example.com/?token=x'):
                os.environ['PIP_INDEX_URL'] = url
                self.assertIsNone(win.pip_index())

    def test_contracts_only_include_supported_stock_and_etf_and_preserve_custom_scope(self):
        import sys
        win = self.commands
        win.configure()
        rows = [dict(code=c, exchange=e, security_type=t, name='名称') for c, e, t in (
            ('000300', 'SH', 'index'), ('510300', 'SH', 'etf'), ('002594', 'SZ', 'stock'),
            ('501001', 'SH', 'etf'))]
        (win.WEB/'security-catalog.json').write_text(json.dumps(dict(securities=rows)))
        with patch.object(sys, 'path', [str(SCRIPT.parents[2]/'src/QmtAdapters'), *sys.path]):
            win.setup_contracts()
        target = win.BUILD/'contracts.json'
        data = json.loads(target.read_bytes())
        self.assertEqual(list(data['SSE']), ['510300'])
        self.assertEqual(data['SSE']['510300']['product'], 'ETF')
        self.assertEqual(data['SZSE']['002594'], dict(code='002594', exchg='SZSE', product='STK', name='名称'))
        target.write_text('custom')
        win.setup_contracts()
        self.assertEqual(target.read_text(), 'custom')

    def test_check_uses_offline_demos_and_separate_archives(self):
        win = self.commands
        win.configure()
        with patch.object(win, 'run') as run:
            win.check()
        self.assertEqual(run.call_args_list[0].args[-3:],
                         (win.SUPPORT/'wt_native_verify.py', '--runtime', win.BUILD/'wt-native/runtime'))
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

    def test_independent_guanheng_launch_uses_only_explicit_connection(self):
        import sqlite3
        from scripts.project_support.guanheng_start import launch_environment
        win = self.commands
        win.configure()
        win.CONFIG.write_text('{}')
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
                with launch_environment(win.CONFIG, manager) as env:
                    self.assertEqual(env, {'GUANHENG_SECURITY_CATALOG_FILE': str(catalog)})
            manual = str(win.WEB / 'client.json')
            base = dict(security_catalog_file='custom.json', qmt_market_client_config=manual)
            win.CONFIG.write_text(json.dumps(base))
            with launch_environment(win.CONFIG, manager) as env:
                self.assertEqual(env, {'GUANHENG_ACCOUNT_SOURCE': 'qmt_proxy'})
            win.CONFIG.write_text(json.dumps(base | {'qmt_account_snapshot_file': 'legacy.json'}))
            with launch_environment(win.CONFIG, manager) as env:
                self.assertEqual(env, {})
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
