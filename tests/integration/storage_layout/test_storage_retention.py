"""明确退役后回收，换根/新内容/引用/越界都保留。"""
import json
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_storage_layout as fixtures

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'scripts'))
from storage import StorageLayout
from storage_retention import retire, sweep


class RetentionTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.StorageLayoutTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config, _ = fixture.configuration('retention')
        self.layout = StorageLayout.load(config, environment={})
        self.task = self.layout.work_directory('tests', 'completed', create=True)
        (self.task / 'result.txt').write_bytes(b'disposable')
        process = patch('storage_retention._other_processes', return_value=[])
        process.start()
        self.addCleanup(process.stop)

    def _retire(self):
        return retire(self.layout, self.task, owner='test owner', reason='outputs saved',
                      delete_after='2000-01-01T00:00:00+00:00')

    def test_explicit_retirement_is_required_and_unknown_new_file_protects_task(self):
        self.assertEqual(sweep(self.layout, apply=True), [])
        self._retire()
        (self.task / 'new-unapproved.txt').write_bytes(b'new')
        self.assertEqual(sweep(self.layout, apply=True)[0]['state'], 'protected')
        self.assertTrue((self.task / 'result.txt').exists())

    def test_retired_exact_task_deletes_and_receipt_remains(self):
        record = self._retire()
        self.assertEqual(sweep(self.layout)[0]['state'], 'eligible')
        self.assertTrue(self.task.exists())
        self.assertEqual(sweep(self.layout, apply=True)[0]['state'], 'completed')
        self.assertFalse(self.task.exists())
        self.assertTrue(record.exists())

    def _directory_reference(self, name, target):
        registry = self.layout.path('work.research_registry')
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps({'schema': 'guanheng.research-inputs.v1',
            'entries': [], 'named_inputs': {}, 'directories': {
                name: {'old': str(target), 'target': str(target)}}}), encoding='utf-8')

    def test_registered_import_directory_and_its_children_cannot_be_retired(self):
        for target in (self.task, self.task.parent):
            with self.subTest(target=target):
                self._directory_reference('research_dependencies', target)
                with self.assertRaisesRegex(ValueError, 'referenced_or_missing'):
                    self._retire()
                self.assertEqual((self.task / 'result.txt').read_bytes(), b'disposable')

    def test_named_input_without_a_migration_row_still_blocks_retirement(self):
        from research_inputs import ResearchInputs
        filename = self.task / 'result.txt'
        registry = self.layout.path('work.research_registry')
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps({'schema': 'guanheng.research-inputs.v1', 'entries': [],
            'directories': {}, 'named_inputs': {'current_input': {
                'old': str(filename), 'sha256': hashlib.sha256(filename.read_bytes()).hexdigest()}}}), encoding='utf-8')
        self.assertEqual(ResearchInputs(self.layout).named_path('current_input'), filename)
        with self.assertRaisesRegex(ValueError, 'referenced_or_missing'):
            self._retire()
        self.assertEqual(filename.read_bytes(), b'disposable')

    def test_unknown_reference_registry_schema_stops_retirement(self):
        self._directory_reference('dataset:finished', self.task)
        registry = self.layout.path('work.research_registry')
        value = json.loads(registry.read_bytes())
        value['schema'] = 'unsupported-registry'
        registry.write_text(json.dumps(value), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'research_input_registry_schema'):
            self._retire()
        self.assertEqual((self.task / 'result.txt').read_bytes(), b'disposable')

    def test_directory_reference_added_after_retirement_stops_deletion(self):
        self._retire()
        self._directory_reference('research_dependencies', self.task)
        self.assertEqual(sweep(self.layout, apply=True)[0]['state'], 'protected')
        self.assertEqual((self.task / 'result.txt').read_bytes(), b'disposable')

    def test_directory_reference_added_during_validation_stops_before_unlink(self):
        from storage_retention import _digest
        self._retire()

        def register_after_read(path):
            digest = _digest(path)
            self._directory_reference('research_dependencies', self.task)
            return digest

        with patch('storage_retention._digest', side_effect=register_after_read):
            self.assertEqual(sweep(self.layout, apply=True)[0]['state'], 'protected')
        self.assertEqual((self.task / 'result.txt').read_bytes(), b'disposable')

    def test_historical_dataset_alias_alone_allows_explicit_owner_retirement(self):
        self._directory_reference('dataset:finished-research', self.task)
        self._retire()
        self.assertEqual(sweep(self.layout, apply=True)[0]['state'], 'completed')
        self.assertFalse(self.task.exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows legacy build cleanup entry')
    def test_legacy_build_cleanup_uses_the_same_directory_protection(self):
        # 此入口的配置与维护程序均显式指向本隔离夹具和待测源码。
        config = self.layout.source
        value = json.loads(config.read_bytes())
        value['maintenance']['python'] = sys.executable
        value['runtime']['storage_tools'] = str(ROOT)
        config.write_text(json.dumps(value), encoding='utf-8')
        program = '''param($Code,$Configuration,$Candidate,$Expected)
. (Join-Path $Code 'scripts/Clean-WtBuild.ps1') -StorageConfig $Configuration -DefinitionsOnly
$actual=Test-PermanentReference $Candidate @(Get-PermanentRoots $Configuration)
if($actual -ne [bool]::Parse($Expected)){throw 'legacy build reference protection mismatch'}
'''
        script = self.task.parent / 'legacy-reference-check.ps1'
        script.write_text(program, encoding='utf-8')
        environment = {key: value for key, value in os.environ.items() if key.casefold() != 'psmodulepath'}
        environment['GUANHENG_STORAGE_CONFIG'] = str(config)
        for binding, expected in (('research_dependencies', True), ('dataset:finished', False)):
            with self.subTest(binding=binding):
                self._directory_reference(binding, self.task.as_posix())
                result = subprocess.run([shutil.which('powershell'), '-NoProfile', '-NonInteractive', '-File',
                    str(script), str(ROOT), str(config), str(self.task), str(expected)],
                    env=environment, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_configuration_switch_during_validation_stops_before_unlink(self):
        from storage_retention import _digest
        self._retire()

        def change_root_after_read(path):
            digest = _digest(path)
            value = json.loads(self.layout.source.read_bytes())
            value['work_root'] = str(self.task.parent.parent.with_name('different-work'))
            self.layout.source.write_text(json.dumps(value), encoding='utf-8')
            return digest

        with patch('storage_retention._digest', side_effect=change_root_after_read):
            self.assertEqual(sweep(self.layout, apply=True)[0]['state'], 'protected')
        self.assertEqual((self.task / 'result.txt').read_bytes(), b'disposable')

    def test_dotdot_cannot_turn_research_depth_into_an_unmanaged_root(self):
        protected = self.layout.path('work_root') / 'protected-config'
        protected.mkdir()
        with self.assertRaisesRegex(ValueError, 'path_traversal'):
            retire(self.layout, self.layout.path('work_root') / 'research/../protected-config',
                   owner='test', reason='invalid', delete_after='2000-01-01T00:00:00+00:00')
        self.assertTrue(protected.exists())

    def test_partial_final_receipt_write_keeps_parseable_checkpoint_for_next_sweep(self):
        record = self._retire()
        write = Path.write_text
        calls = 0

        def interrupted(path, text, *args, **kwargs):
            nonlocal calls
            if path.name.endswith('.result.tmp'):
                calls += 1
                if calls == 2:
                    write(path, '{', *args, **kwargs)
                    raise OSError('interrupted candidate write')
            return write(path, text, *args, **kwargs)

        with patch('pathlib.Path.write_text', interrupted):
            self.assertEqual(sweep(self.layout, apply=True)[0]['state'], 'protected')
        self.assertEqual(json.loads(record.with_suffix('.result.json').read_bytes())['state'], 'in_progress')
        self.assertEqual(sweep(self.layout, apply=True)[0]['state'], 'completed')


if __name__ == '__main__':
    unittest.main()
