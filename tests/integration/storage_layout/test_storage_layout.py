"""以隔离目录验证真实输出落点、正式状态保护和错误配置的写入前拒绝。"""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'integrations'))
from guanheng_market_client.storage_layout import StorageLayout


class StorageLayoutTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def configuration(self, name):
        value = json.loads((ROOT / 'config/storage-layout.example.json').read_text(encoding='utf-8'))

        def convert(item):
            if isinstance(item, dict):
                return {key: convert(child) for key, child in item.items()}
            if isinstance(item, str) and item.startswith(('E:/', 'D:/')):
                return str(self.root / name / item[0] / item[3:])
            return item

        value = convert(value)
        config = self.root / (name + '.json')
        config.write_text(json.dumps(value), encoding='utf-8')
        layout = StorageLayout.load(config, environment={}, check_existing=False)
        for role, path in layout.paths.items():
            if role.startswith('work.'):
                continue
            if role in {'reference.calendar', 'reference.exceptions', 'market.stock_catalog', 'market.history_reader',
                        'runtime.adopted_components.analysis_window.publication', 'maintenance.python'}:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('{}', encoding='utf-8')
            else:
                path.mkdir(parents=True, exist_ok=True)
                if role == 'runtime.viewer_root':
                    (path / 'data.json').write_text('{"workspace":[]}', encoding='utf-8')
        return config, value

    def test_stock_input_paths_follow_configuration_without_source_changes(self):
        filename, value = self.configuration('stock-inputs')
        for name in ('first', 'second'):
            value['market']['stock_catalog'] = name + '/catalog.json'
            directory = Path(value['market_root']) / name
            value['market']['history_reader'] = str(self.root / (name + '-program') / 'reader.dll')
            directory.mkdir()
            (directory / 'catalog.json').write_text(name, encoding='utf-8')
            reader = Path(value['market']['history_reader'])
            reader.parent.mkdir()
            reader.write_bytes(name.encode())
            filename.write_text(json.dumps(value), encoding='utf-8')
            layout = StorageLayout.load(filename, environment={})
            self.assertEqual(layout.path('market.stock_catalog').read_text(encoding='utf-8'), name)
            self.assertEqual(layout.path('market.history_reader').read_bytes(), name.encode())

    @unittest.skipUnless(os.name == 'nt', 'Windows scheduled maintenance entry')
    def test_retention_entry_uses_configured_interpreter(self):
        import shutil
        import subprocess
        filename, value = self.configuration('maintenance-interpreter')
        entry = Path(value['runtime']['storage_tools']) / 'scripts/storage_retention.py'
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text('# isolated entry', encoding='utf-8')
        for name in ('first', 'second'):
            interpreter = self.root / (name + '.cmd')
            interpreter.write_text('@echo configured-' + name + '\r\n', encoding='ascii')
            value['maintenance']['python'] = str(interpreter)
            filename.write_text(json.dumps(value), encoding='utf-8')
            result = subprocess.run([shutil.which('powershell'), '-NoProfile', '-NonInteractive', '-File',
                str(ROOT / 'scripts/Invoke-StorageRetention.ps1'), '-StorageConfig', str(filename)],
                capture_output=True, text=True, check=True)
            self.assertIn('configured-' + name, result.stdout)

    def test_two_configurations_route_actual_outputs_without_source_edits(self):
        directories = []
        for name in ('first', 'second'):
            filename, _ = self.configuration(name)
            value = json.loads(filename.read_text(encoding='utf-8'))
            value['work']['research'] = name + '-research'
            filename.write_text(json.dumps(value), encoding='utf-8')
            layout = StorageLayout.load(filename, environment={})
            directory = layout.work_directory('research', 'trial-01', topic='example', create=True)
            (directory / 'result.json').write_text('{"completed":true}', encoding='utf-8')
            self.assertEqual(directory, layout.path('work_root') / (name + '-research') / 'example/trial-01')
            self.assertTrue((directory / 'result.json').is_file())
            environment = layout.observer_environment({})
            self.assertEqual(Path(environment['GUANHENG_BACKTEST_ARCHIVE_ROOT']), layout.path('formal_reports_root'))
            self.assertEqual(layout.component_paths('trade')['control_root'], layout.path('account_root') / 'trade-control')
            directories.append(directory)
        self.assertNotEqual(*directories)

    def test_malformed_or_conflicting_configuration_never_creates_paths(self):
        filename, value = self.configuration('invalid')
        for change in ('unknown', 'missing', 'escape', 'overlap', 'absolute', 'reverse_control', 'maintenance_formal', 'work_area_overlap'):
            with self.subTest(change=change):
                candidate = copy.deepcopy(value)
                if change == 'unknown':
                    candidate['market']['native_stroe'] = 'typo'
                elif change == 'missing':
                    del candidate['account_root']
                elif change == 'escape':
                    candidate['market']['native_store'] = '../escaped'
                elif change == 'absolute':
                    candidate['market']['native_store'] = str(self.root / 'escaped')
                elif change == 'overlap':
                    candidate['work_root'] = candidate['account_root']
                elif change == 'maintenance_formal':
                    candidate['maintenance']['legacy_build_root'] = candidate['market_root']
                elif change == 'work_area_overlap':
                    candidate['work']['tests'] = candidate['work']['research']
                else:
                    candidate['runtime']['adopted_components']['hpr']['control_root'] = candidate['runtime_root']
                filename.write_text(json.dumps(candidate), encoding='utf-8')
                with self.assertRaises(ValueError):
                    StorageLayout.load(filename, environment={}, check_existing=False)
                self.assertFalse((self.root / 'escaped').exists())
        filename.write_text(json.dumps(value), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'configuration_conflict'):
            StorageLayout.load(filename, environment={'GUANHENG_STORAGE_CONFIG': str(self.root / 'other.json')})
        filename.write_text('{"schema":"a","schema":"b"}', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'duplicate_field'):
            StorageLayout.load(filename, environment={})

    def test_missing_formal_state_is_not_recreated_and_path_overrides_fail(self):
        filename, value = self.configuration('preservation')
        formal = Path(value['account_root'])
        formal.rmdir()
        with self.assertRaisesRegex(ValueError, 'missing_account_root'):
            StorageLayout.load(filename, environment={})
        self.assertFalse(formal.exists())
        formal.mkdir()
        layout = StorageLayout.load(filename, environment={})
        with self.assertRaisesRegex(ValueError, 'binding_mismatch'):
            layout.observer_environment({'GUANHENG_WATCHLIST_ROOT': str(self.root / 'wrong')})
        for task in ('../escape', 'NUL', 'name.', 'a/b', 'C:escape'):
            with self.subTest(task=task), self.assertRaises(ValueError):
                layout.work_directory('tests', task, create=True)
        self.assertEqual(list(layout.path('work_root').iterdir()), [])

    @unittest.skipUnless(os.name == 'nt', 'Windows junction behavior')
    def test_junction_cannot_route_a_test_into_formal_storage(self):
        import subprocess
        filename, _ = self.configuration('junction')
        layout = StorageLayout.load(filename, environment={})
        link = layout.path('work_root') / 'tests'
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(layout.path('account_root'))],
                       check=True, capture_output=True)
        self.addCleanup(lambda: link.rmdir() if link.exists() else None)
        with self.assertRaisesRegex(ValueError, 'work_escape'):
            layout.work_directory('tests', 'example', create=True)
        self.assertFalse((layout.path('account_root') / 'example').exists())


if __name__ == '__main__':
    unittest.main()
