"""用实际文件验证批准清单、变更阻断、保护例外及复制失败窗口。"""
from datetime import datetime
import hashlib
import gzip
import json
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

import test_storage_layout as fixtures

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'scripts'))
from data_lifecycle import Lifecycle, _identity, _active, _content_digest
from storage import StorageLayout
from storage_windows import native_path


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.StorageLayoutTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.root = fixture.root
        filename, _ = fixture.configuration('executor')
        self.layout = StorageLayout.load(filename, environment={})
        self.legacy = self.root / 'legacy'
        self.source = self.legacy / 'completed-task'
        self.source.mkdir(parents=True)
        self.target = self.layout.path('work_root') / 'evidence/completed-task'
        self.output = self.layout.path('work_root') / 'evidence/execution'
        self.processes = patch('data_lifecycle._processes', return_value=[])
        self.processes.start()
        self.addCleanup(self.processes.stop)

    def _write(self, name, value=b'original'):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        old = time.time() - 3600
        os.utime(path, (old, old))
        return path

    def executor(self, action, keep=None, protected_roots=(), links=0):
        rows = [{'source': str(self.source), 'action': action,
                 'target': str(self.target) if action.startswith('MIGRATE') else None, 'exclusions': [], 'links': links}]
        if keep:
            rows.append({'source': str(keep), 'action': 'KEEP_REFERENCED', 'target': str(keep)})
            rows[0]['exclusions'] = [str(keep)]
        manifest = self.root / 'manifest.json'
        manifest.write_text(json.dumps({'captured_at': datetime.now().astimezone().isoformat(),
                                        'top_level': rows[:1], 'subpaths': rows[1:]}), encoding='utf-8')
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
        preflight = self.root / 'preflight.json'
        preflight.write_text(json.dumps({'frozen_manifest_sha256': digest, 'global_stops': [],
            'additional_protected_roots': [str(path) for path in protected_roots], 'actions': [
            {'source': str(self.source), 'status': 'ELIGIBLE_TEST', 'source_identity_now': _identity(self.source)}]}), encoding='utf-8')
        roots = self.root / 'roots.json'
        roots.write_text(json.dumps({str(self.legacy): ['completed-task']}), encoding='utf-8')
        return Lifecycle(self.layout, manifest, digest, preflight, roots, self.output)

    def _junction(self, canonical, relative):
        """创建夹具联接，测试结束仅退出链接名称。"""
        import _winapi
        link = self.source / relative
        link.parent.mkdir(parents=True, exist_ok=True)
        _winapi.CreateJunction(str(canonical), str(link))
        self.addCleanup(lambda: link.rmdir() if os.path.lexists(link) else None)
        return link

    @unittest.skipUnless(os.name == 'nt', 'Windows junction namespace')
    def test_known_whole_tree_link_rejects_before_inventory_or_hashing(self):
        original = self._write('managed-python/cpython-real/library.py', b'python library')
        link = self._junction(original.parent, 'managed-python/cpython-major')
        executor = self.executor('MIGRATE_EVIDENCE', links=1)
        with patch('data_lifecycle._walk', side_effect=AssertionError('known link must reject before enumeration')):
            with self.assertRaisesRegex(ValueError, 'known_unpruned_link'):
                executor.prepare(self.source)
        self.assertEqual(original.read_bytes(), b'python library')
        self.assertTrue(os.path.lexists(link))
        self.assertFalse(self.target.exists())
        self.assertFalse(list(self.output.glob('*.inventory.jsonl.gz')))

    @unittest.skipUnless(os.name == 'nt', 'Windows junction namespace')
    def test_declared_link_under_protected_exclusion_does_not_block_other_files(self):
        canonical = self.legacy / 'registered-python'
        canonical.mkdir()
        (canonical / 'proof.txt').write_bytes(b'protected library')
        link = self._junction(canonical, 'registered-link')
        payload = os.readlink(link)
        self._write('report.md', b'ordinary report')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep=link, links=1)
        filename, plan = executor.prepare(self.source)
        self.assertEqual(plan['files'], 1)
        self.assertEqual(executor.apply(filename)['state'], 'completed')
        self.assertEqual((self.target / 'report.md').read_bytes(), b'ordinary report')
        self.assertEqual((canonical / 'proof.txt').read_bytes(), b'protected library')
        self.assertEqual(os.readlink(link), payload)

    def test_formal_stock_source_root_vetoes_incorrect_legacy_action(self):
        original = self._write('batches/store/his/min1/SZSE/002463.dsb', b'qualified stock source')
        executor = self.executor('MIGRATE_EVIDENCE', protected_roots=(self.source,))
        with self.assertRaisesRegex(ValueError, 'inside_protected_source'):
            executor.prepare(self.source)
        self.assertEqual(original.read_bytes(), b'qualified stock source')
        self.assertFalse(self.target.exists())

    def test_changed_tree_blocks_deletion_before_any_original_is_removed(self):
        original = self._write('result.json')
        executor = self.executor('DELETE_CACHE')
        plan, _ = executor.prepare(self.source)
        self._write('new-result.json')
        with self.assertRaisesRegex(ValueError, 'source_changed|inventory_changed'):
            executor.apply(plan)
        self.assertEqual(original.read_bytes(), b'original')
        self.assertTrue((self.source / 'new-result.json').exists())

    def test_process_reference_matches_path_boundary_not_similar_sibling_names(self):
        row = {'ProcessId': 987654321, 'ParentProcessId': 0, 'ExecutablePath': 'python.exe',
               'CommandLine': 'python "' + str(self.source) + '-fresh/runtime.json"'}
        self.assertFalse(_active(self.source, [row]))
        row['CommandLine'] += ' --also "' + str(self.source / 'runtime.json') + '"'
        self.assertTrue(_active(self.source, [row]))

    def test_same_volume_move_preserves_content_and_file_identity(self):
        original = self._write('source.py', b'print(42)')
        inode = original.stat().st_ino
        executor = self.executor('MIGRATE_EVIDENCE')
        plan, _ = executor.prepare(self.source)
        result = executor.apply(plan)
        self.assertEqual(result['mode'], 'same_volume_rename')
        self.assertFalse(self.source.exists())
        self.assertEqual((self.target / 'source.py').read_bytes(), b'print(42)')
        self.assertEqual((self.target / 'source.py').stat().st_ino, inode)

    def test_legacy_snapshot_directory_size_drift_keeps_original_member_proof(self):
        self._write('source.py', b'print(42)')
        executor = self.executor('MIGRATE_EVIDENCE')
        filename, plan = executor.prepare(self.source)
        with gzip.open(plan['snapshot'], 'rt', encoding='utf-8') as stream:
            rows = [json.loads(line) for line in stream]
        rows[0]['size'] = 20480
        plan['source_identity']['size'] = 20480
        digest = hashlib.sha256()
        with gzip.open(plan['snapshot'], 'wt', encoding='utf-8', newline='\n') as stream:
            for row in rows:
                line = json.dumps(row, ensure_ascii=True, sort_keys=True, separators=(',', ':')) + '\n'
                digest.update(line.encode())
                stream.write(line)
        plan['inventory_sha256'] = digest.hexdigest()
        plan['snapshot_sha256'] = hashlib.sha256(Path(plan['snapshot']).read_bytes()).hexdigest()
        filename.write_text(json.dumps(plan), encoding='utf-8')
        self.assertEqual(executor.apply(filename)['state'], 'completed')
        self.assertEqual((self.target / 'source.py').read_bytes(), b'print(42)')

    @unittest.skipUnless(os.name == 'nt', 'Windows extended paths')
    def test_long_source_and_destination_copy_preserves_logical_relative_names(self):
        relative = Path(*(['nested-' + 'x' * 40] * 5)) / 'result.json'
        original = self.source / relative
        native_path(original.parent).mkdir(parents=True)
        native_path(original).write_bytes(b'long path bytes')
        old = time.time() - 3600
        os.utime(native_path(original), (old, old))
        keep = self._write('protected.json')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        plan, prepared = executor.prepare(self.source)
        self.assertEqual(prepared['files'], 1)
        self.assertEqual(executor.apply(plan)['state'], 'completed')
        self.assertEqual(native_path(self.target / relative).read_bytes(), b'long path bytes')
        self.assertTrue(keep.exists())
        self.assertFalse(native_path(original).exists())

    def test_mixed_directory_keeps_protected_original_and_moves_only_other_files(self):
        keep = self._write('protected/proof.json', b'financial proof')
        self._write('report.md', b'research result')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        plan, _ = executor.prepare(self.source)
        result = executor.apply(plan)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(keep.read_bytes(), b'financial proof')
        self.assertFalse((self.source / 'report.md').exists())
        self.assertEqual((self.target / 'report.md').read_bytes(), b'research result')
        self.assertFalse((self.target / 'protected/proof.json').exists())

    def test_copy_failure_preserves_every_source_and_records_incomplete(self):
        keep = self._write('protected.json')
        first = self._write('a.txt', b'A')
        second = self._write('b.txt', b'B')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        plan, _ = executor.prepare(self.source)
        with patch('data_lifecycle._copy_new', side_effect=OSError('disk write failed')):
            with self.assertRaises(OSError):
                executor.apply(plan)
        self.assertEqual(first.read_bytes(), b'A')
        self.assertEqual(second.read_bytes(), b'B')
        result = json.loads(plan.with_name(plan.stem + '.result.json').read_text(encoding='utf-8'))
        self.assertEqual(result['state'], 'incomplete')
        self.assertEqual(result['removed_files'], 0)
        self.assertFalse(self.target.exists())
        resumed = executor.apply(plan, resume=True)
        self.assertEqual(resumed['state'], 'completed')
        self.assertEqual((self.target / 'a.txt').read_bytes(), b'A')
        self.assertEqual((self.target / 'b.txt').read_bytes(), b'B')

    def test_copy_hidden_content_change_is_rejected_without_publishing_or_source_exit(self):
        import data_lifecycle
        keep = self._write('protected.json')
        source = self._write('report.txt', b'old')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        plan, _ = executor.prepare(self.source)
        original = source.stat()
        source.write_bytes(b'new')
        os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
        with patch('data_lifecycle._copy_new', wraps=data_lifecycle._copy_new) as calls:
            with self.assertRaisesRegex(ValueError, 'copy_hash_mismatch'):
                executor.apply(plan)
        self.assertEqual(calls.call_count, 1)
        self.assertEqual(source.read_bytes(), b'new')
        self.assertTrue(keep.exists())
        self.assertFalse(self.target.exists())
        result = json.loads(plan.with_name(plan.stem + '.result.json').read_bytes())
        self.assertEqual(result['removed_files'], 0)

    def test_copy_metadata_change_is_rejected_before_copying(self):
        keep = self._write('protected.json')
        source = self._write('report.txt', b'old')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        plan, _ = executor.prepare(self.source)
        source.write_bytes(b'a different size')
        with patch('data_lifecycle._copy_new') as calls:
            with self.assertRaisesRegex(ValueError, 'inventory_changed'):
                executor.apply(plan)
        calls.assert_not_called()
        self.assertEqual(source.read_bytes(), b'a different size')
        self.assertFalse(self.target.exists())

    def test_copy_rechecks_full_source_after_earlier_file_changes(self):
        import data_lifecycle
        keep = self._write('protected.json')
        first, second = self._write('a.txt', b'A'), self._write('b.txt', b'B')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        plan, _ = executor.prepare(self.source)
        copy, original = data_lifecycle._copy_new, first.stat()

        def changed(source, target):
            copy(source, target)
            if source == second:
                first.write_bytes(b'X')
                os.utime(first, ns=(original.st_atime_ns, original.st_mtime_ns))

        with patch('data_lifecycle._copy_new', side_effect=changed):
            with self.assertRaisesRegex(ValueError, 'source_changed_during_copy'):
                executor.apply(plan)
        self.assertEqual(first.read_bytes(), b'X')
        self.assertEqual(second.read_bytes(), b'B')
        self.assertTrue(keep.exists())
        self.assertFalse(self.target.exists())

    def test_rename_keeps_full_content_check_before_moving(self):
        source = self._write('report.txt', b'old')
        executor = self.executor('MIGRATE_EVIDENCE')
        plan, _ = executor.prepare(self.source)
        original = source.stat()
        source.write_bytes(b'new')
        os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
        with patch('pathlib.Path.rename') as rename:
            with self.assertRaisesRegex(ValueError, 'inventory_changed'):
                executor.apply(plan)
        rename.assert_not_called()
        self.assertEqual(source.read_bytes(), b'new')
        self.assertFalse(self.target.exists())

    def test_resume_reuses_an_independent_complete_candidate_without_rewriting_inode(self):
        import data_lifecycle
        keep = self._write('protected.json')
        self._write('a.txt', b'A')
        self._write('b.txt', b'B')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        plan_file, plan = executor.prepare(self.source)
        copy = data_lifecycle._copy_new

        def interrupted(source, target):
            if source.name == 'b.txt':
                raise OSError('second file interrupted')
            return copy(source, target)

        with patch('data_lifecycle._copy_new', side_effect=interrupted), self.assertRaises(OSError):
            executor.apply(plan_file)
        staging = self.target.with_name(self.target.name + '.' + plan_file.stem + '.copying')
        inode = (staging / 'a.txt').stat().st_ino
        with patch('data_lifecycle._copy_new', wraps=copy) as calls:
            self.assertEqual(executor.apply(plan_file, resume=True)['state'], 'completed')
        self.assertEqual([call.args[0].name for call in calls.call_args_list], ['b.txt'])
        self.assertEqual((self.target / 'a.txt').stat().st_ino, inode)

    def test_uninterrupted_copy_verifies_staging_and_published_tree_once_each(self):
        keep = self._write('protected.json')
        self._write('report.md', b'original')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        filename, _ = executor.prepare(self.source)
        staging = self.target.with_name(self.target.name + '.' + filename.stem + '.copying')
        with patch('data_lifecycle._content_digest', wraps=_content_digest) as proofs:
            self.assertEqual(executor.apply(filename)['state'], 'completed')
        self.assertEqual([Path(call.args[0]) for call in proofs.call_args_list], [staging, self.target])
        self.assertEqual((self.target / 'report.md').read_bytes(), b'original')

    def test_resumed_publication_rechecks_hidden_staging_content_change(self):
        keep = self._write('protected.json')
        original = self._write('report.md', b'original')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        filename, _ = executor.prepare(self.source)
        with patch('pathlib.Path.rename', side_effect=OSError('interrupted before publication')):
            with self.assertRaises(OSError):
                executor.apply(filename)
        receipt = json.loads(filename.with_name(filename.stem + '.result.json').read_text(encoding='utf-8'))
        self.assertEqual(receipt['phase'], 'publishing')
        staged = Path(receipt['staging']) / 'report.md'
        before = staged.stat()
        staged.write_bytes(b'tampered')
        os.utime(staged, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, 'staging_content_changed'):
            executor.apply(filename, resume=True)
        self.assertEqual(original.read_bytes(), b'original')
        self.assertFalse(self.target.exists())

    def test_mutation_after_atomic_publication_is_rejected_before_source_exit(self):
        keep = self._write('protected.json')
        original = self._write('report.md', b'original')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        filename, _ = executor.prepare(self.source)
        rename = Path.rename

        def changed_after_publication(path, target):
            result = rename(path, target)
            if Path(target) == self.target:
                copied = self.target / 'report.md'
                before = copied.stat()
                copied.write_bytes(b'tampered')
                os.utime(copied, ns=(before.st_atime_ns, before.st_mtime_ns))
            return result

        with patch('pathlib.Path.rename', changed_after_publication):
            with self.assertRaisesRegex(ValueError, 'copy_proof_invalid'):
                executor.apply(filename)
        self.assertEqual(original.read_bytes(), b'original')
        receipt = json.loads(filename.with_name(filename.stem + '.result.json').read_text(encoding='utf-8'))
        self.assertEqual(receipt['removed_files'], 0)

    def test_new_consumer_during_copy_blocks_source_exit_then_can_resume(self):
        keep = self._write('protected.json')
        source = self._write('report.md', b'old report')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        plan, _ = executor.prepare(self.source)
        with patch('data_lifecycle._active', side_effect=[False, True]):
            with self.assertRaisesRegex(ValueError, 'active_source_before_exit'):
                executor.apply(plan)
        self.assertEqual(source.read_bytes(), b'old report')
        self.assertEqual((self.target / 'report.md').read_bytes(), b'old report')
        self.assertEqual(executor.apply(plan, resume=True)['state'], 'completed')
        self.assertTrue(keep.exists())
        self.assertFalse(source.exists())

    def test_new_unapproved_file_during_source_exit_is_preserved_and_not_completed(self):
        keep = self._write('protected.json')
        report = self._write('report.md')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        plan, _ = executor.prepare(self.source)
        unlink = Path.unlink

        def changed(path, *args, **kwargs):
            result = unlink(path, *args, **kwargs)
            if path == report:
                (self.source / 'new-unapproved.txt').write_bytes(b'new business')
            return result

        with patch('pathlib.Path.unlink', changed):
            with self.assertRaisesRegex(ValueError, 'unapproved_remaining_content'):
                executor.apply(plan)
        self.assertEqual((self.source / 'new-unapproved.txt').read_bytes(), b'new business')
        with self.assertRaisesRegex(ValueError, 'unexpected_remaining_member'):
            executor.apply(plan, resume=True)
        self.assertTrue(keep.exists())

    def test_sharing_violation_after_one_delete_resumes_only_original_remaining_files(self):
        first, second = self._write('a.txt'), self._write('b.txt')
        executor = self.executor('DELETE_AFTER_EVIDENCE')
        plan, _ = executor.prepare(self.source)
        unlink = Path.unlink

        def locked(path, *args, **kwargs):
            if path == second:
                raise PermissionError('sharing violation')
            return unlink(path, *args, **kwargs)

        with patch('pathlib.Path.unlink', locked):
            with self.assertRaises(PermissionError):
                executor.apply(plan)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        result = executor.apply(plan, resume=True)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(result['removed_files'], 2)
        self.assertFalse(self.source.exists())

    def test_resume_receipt_cannot_move_an_account_directory_or_self_authorize_wrong_copy(self):
        keep = self._write('protected.json')
        original = self._write('a.txt', b'A')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        plan, _ = executor.prepare(self.source)
        with patch('data_lifecycle._copy_new', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                executor.apply(plan)
        receipt = plan.with_name(plan.stem + '.result.json')
        result = json.loads(receipt.read_text(encoding='utf-8'))
        staging = Path(result['staging'])
        account = self.layout.path('account_root') / 'not-approved-for-migration'
        account.mkdir()
        (account / 'a.txt').write_bytes(b'B')
        result.update(phase='publishing', staging=str(account), verified_copy_digest=_content_digest(account))
        receipt.write_text(json.dumps(result), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'staging_identity'):
            executor.apply(plan, resume=True)
        self.assertEqual((account / 'a.txt').read_bytes(), b'B')
        self.assertEqual(original.read_bytes(), b'A')
        self.assertFalse(self.target.exists())
        (staging / 'a.txt').write_bytes(b'B')
        result.update(staging=str(staging), verified_copy_digest=_content_digest(staging))
        receipt.write_text(json.dumps(result), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'copy_receipt_proof_changed|staging_content_changed'):
            executor.apply(plan, resume=True)
        self.assertEqual(original.read_bytes(), b'A')
        self.assertFalse(self.target.exists())

    def test_resuming_a_candidate_hardlink_never_overwrites_external_account_bytes(self):
        keep = self._write('protected.json')
        source = self._write('a.txt', b'A')
        executor = self.executor('MIGRATE_EVIDENCE_EXCLUDING_REFERENCED', keep)
        plan, _ = executor.prepare(self.source)
        with patch('data_lifecycle._copy_new', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                executor.apply(plan)
        receipt = json.loads(plan.with_name(plan.stem + '.result.json').read_text(encoding='utf-8'))
        account = self.layout.path('account_root') / 'book.sqlite'
        account.write_bytes(b'ACCOUNT')
        os.link(account, Path(receipt['staging']) / 'a.txt')
        result = executor.apply(plan, resume=True)
        self.assertEqual(result['state'], 'completed')
        self.assertEqual(account.read_bytes(), b'ACCOUNT')
        self.assertEqual(account.stat().st_nlink, 1)
        self.assertEqual((self.target / 'a.txt').read_bytes(), b'A')
        self.assertNotEqual((self.target / 'a.txt').stat().st_ino, account.stat().st_ino)
        self.assertFalse(source.exists())

    @unittest.skipUnless(os.name == 'nt', 'NTFS read-only alias')
    def test_approved_readonly_alias_is_deleted_without_mutating_protected_original(self):
        import stat
        original = self.layout.path('account_root') / 'canonical.bin'
        original.write_bytes(b'protected bytes')
        alias = self.source / 'temporary.bin'
        os.link(original, alias)
        original.chmod(stat.S_IREAD)
        self.addCleanup(lambda: original.chmod(stat.S_IWRITE) if original.exists() else None)
        before = original.stat()
        executor = self.executor('DELETE_AFTER_EVIDENCE')
        plan, _ = executor.prepare(self.source)
        self.assertEqual(executor.apply(plan)['state'], 'completed')
        self.assertEqual(original.read_bytes(), b'protected bytes')
        self.assertEqual(original.stat().st_file_attributes, before.st_file_attributes)
        self.assertEqual(original.stat().st_nlink, 1)

    def test_snapshot_change_and_unapproved_path_are_rejected(self):
        self._write('keep.txt')
        executor = self.executor('DELETE_CACHE')
        plan, value = executor.prepare(self.source)
        Path(value['snapshot']).write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'snapshot_changed'):
            executor.apply(plan)
        with self.assertRaisesRegex(ValueError, 'unknown_source'):
            executor.prepare(self.legacy)
        self.assertTrue((self.source / 'keep.txt').exists())

    def test_operator_parent_is_distinct_from_an_active_research_consumer(self):
        processes = [{'ProcessId': os.getpid(), 'ParentProcessId': -10},
                     {'ProcessId': -10, 'ParentProcessId': 0,
                      'CommandLine': f'powershell data_lifecycle.py --manifest-sha256 abc --source "{self.source}"'}]
        self.assertFalse(_active(self.source, processes))
        processes.append({'ProcessId': -11, 'ParentProcessId': 0,
                          'CommandLine': f'python research.py --input "{self.source}"'})
        self.assertTrue(_active(self.source, processes))


if __name__ == '__main__':
    unittest.main()
