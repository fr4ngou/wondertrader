"""展示快照共享冲突根因回归；真实Windows句柄、SDK替换与原Runtime入口，零QMT调用。"""
import errno
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'apps/wt_runtime'))
from guanheng_wt_runtime import __main__ as entry, managed_local_process
from guanheng_wt_runtime.runtime_diagnostics import flush_process_logs
from guanheng_wt_runtime.snapshot_publisher import BackgroundSnapshotPublisher, MAX_SNAPSHOT_BYTES, SnapshotPublisher


class BoundedRuntime:
    """每轮真实检查计数；正常stop沿原控制文件，状态读取与严格收据分开验证。"""
    def __init__(self, directory, identity):
        self.directory, self.identity = directory, identity
        self.closed = False
        self.reader = None
        self.checks = 0
        self.close_calls = []
        self.pending_counts = []

    def start(self, deadline):
        return True

    def status(self):
        return dict(schema='guanheng.wt-runtime-status.v1',
            state='closed' if self.closed else 'ready', ready=not self.closed,
            error_code=None, revision=self.checks, components={})

    def wait_close_request(self, seconds):
        target = self.directory / 'status.json'
        if self.reader is None and target.exists():
            self.reader = target.open('rb')
        return self.closed

    def check(self):
        self.checks += 1
        owned = [p for p in self.directory.iterdir() if p.name.startswith('.status.json.')]
        self.pending_counts.append(len(owned))
        if self.checks == 40:
            # 展示连续锁定40轮后仍接受正常身份的stop，不凭快照发布成功推进业务。
            (self.directory / 'stop.json').write_text(json.dumps(dict(
                schema='guanheng.wt-runtime-stop.v1', **self.identity)), encoding='ascii')
        return True

    def request_close(self):
        self.closed = True

    def close(self, seconds):
        self.close_calls.append(seconds)
        self.closed = True
        return True


@unittest.skipUnless(os.name == 'nt', '根因涉及Windows普通读句柄的共享删除规则')
class SnapshotPublisherTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        # 测试直接调用入口，先等异步日志关闭句柄再清理Windows临时目录。
        self.addCleanup(lambda: self.assertTrue(flush_process_logs(5)))
        self.root = Path(self.temporary.name)
        # 只将本用例的私有目录当作旧部署卷；锁和 Windows 文件共享语义均真实执行。
        volume = patch.object(managed_local_process, 'on_legacy_service_volume',
                              side_effect=lambda path: path.is_relative_to(self.root))
        volume.start()
        self.addCleanup(volume.stop)

    def test_sustained_lock_has_one_candidate_then_unlock_publishes_latest(self):
        publisher = SnapshotPublisher(self.root, replace=entry.replace_status)
        self.assertTrue(publisher.publish({'revision': 0}))
        foreign = self.root / '.status.json.foreign'
        foreign.write_bytes(b'foreign owner bytes')
        pending_paths = set()
        reader = publisher.target.open('rb')
        try:
            for revision in range(1, 151):
                self.assertFalse(publisher.publish({'revision': revision, 'current': 'x' * 1024}))
                pending_paths.add(publisher.pending_file)
                self.assertEqual(json.loads(publisher.target.read_bytes()), {'revision': 0})
                self.assertLessEqual(publisher.pending_file.stat().st_size, MAX_SNAPSHOT_BYTES)
                self.assertEqual(len([p for p in self.root.iterdir()
                    if p.name.startswith('.status.json.') and p != foreign]), 1)
            self.assertEqual(len(pending_paths), 1)
            self.assertEqual(json.loads(publisher.pending_file.read_bytes())['revision'], 150)
            self.assertEqual(foreign.read_bytes(), b'foreign owner bytes')
        finally:
            reader.close()
        self.assertTrue(publisher.publish({'revision': 151}))
        self.assertEqual(json.loads(publisher.target.read_bytes()), {'revision': 151})
        self.assertIsNone(publisher.pending_file)
        self.assertEqual(set(self.root.iterdir()), {publisher.target, foreign})

    def test_only_proven_32_33_conflicts_are_deferred(self):
        for code in (32, 33, 5, 1117, None):
            with self.subTest(winerror=code):
                error = PermissionError(errno.EACCES, 'PRIVATE_PATH_AND_ACCOUNT')
                if code is not None:
                    error.winerror = code
                publisher = SnapshotPublisher(self.root, replace=lambda *unused: (_ for _ in ()).throw(error))
                if code in (32, 33):
                    self.assertFalse(publisher.publish({'revision': code}))
                else:
                    with self.assertRaises(PermissionError) as caught:
                        publisher.publish({'revision': code})
                    self.assertIs(caught.exception, error)

    def test_exclusive_candidate_collision_and_capacity_keep_other_files(self):
        candidate = self.root / '.status.json.synthetic-collision'
        candidate.write_bytes(b'other owner')
        with patch('guanheng_wt_runtime.snapshot_publisher.uuid4', return_value='synthetic-collision'):
            publisher = SnapshotPublisher(self.root, replace=entry.replace_status)
        with self.assertRaises(FileExistsError):
            publisher.publish({'revision': 1})
        self.assertEqual(candidate.read_bytes(), b'other owner')
        self.assertIsNone(publisher.pending_file)
        publisher = SnapshotPublisher(self.root, replace=entry.replace_status)
        self.assertFalse(publisher.publish({'oversize': 'x' * MAX_SNAPSHOT_BYTES}))
        self.assertFalse(publisher.publish({'nonfinite': float('nan')}))
        self.assertEqual(set(self.root.iterdir()), {candidate})

    def test_replaced_pending_candidate_does_not_overwrite_another_owner(self):
        error = PermissionError(errno.EACCES, 'synthetic sharing conflict')
        error.winerror = 32
        publisher = SnapshotPublisher(self.root, replace=lambda *unused: (_ for _ in ()).throw(error))
        self.assertFalse(publisher.publish({'revision': 1}))
        candidate = publisher.pending_file
        old = self.root / 'old-owner-candidate'
        candidate.rename(old)
        candidate.write_bytes(b'foreign owner')
        with self.assertRaises(ValueError):
            publisher.publish({'revision': 2})
        self.assertEqual(candidate.read_bytes(), b'foreign owner')
        self.assertEqual(json.loads(old.read_bytes()), {'revision': 1})

    def configuration(self):
        return SimpleNamespace(instance_id=str(uuid4()), startup_seconds=1, stop_seconds=2)

    @unittest.skipUnless(os.name == 'nt' and Path('D:/').is_dir(), 'D 盘及原 Windows 实例锁')
    def test_private_runtime_entry_reuses_original_instance_lease(self):
        config = self.configuration()
        with tempfile.TemporaryDirectory(dir='D:/') as folder:
            control_id = str(uuid4())
            directory = Path(folder) / control_id
            with entry._InstanceLease(self.root, config.instance_id):
                with self.assertRaises(OSError):
                    entry.run(config, 'a'*64, directory, control_id, lease_root=self.root)
            self.assertFalse(directory.exists())
            runtime = BoundedRuntime(directory, dict(control_id=control_id, instance_id=config.instance_id,
                                                      configuration_sha256='a'*64))
            try:
                with patch.object(entry, 'Runtime', return_value=runtime):
                    self.assertEqual(entry.run(config, 'a'*64, directory, control_id, lease_root=self.root), 0)
                self.assertTrue((directory / 'ready.json').is_file())
                self.assertTrue((directory / 'closed.json').is_file())
                self.assertFalse((Path(folder) / (config.instance_id+'.lock')).exists())
            finally:
                if runtime.reader is not None:
                    runtime.reader.close()

    def test_original_runtime_keeps_health_checks_and_normal_stop_under_lock(self):
        directory = self.root / 'run'
        config = self.configuration()
        control_id, sha = str(uuid4()), 'a' * 64
        identity = dict(control_id=control_id, instance_id=config.instance_id, configuration_sha256=sha)
        runtime = BoundedRuntime(directory, identity)
        try:
            with patch.object(entry, 'Runtime', return_value=runtime):
                self.assertEqual(entry.run(config, sha, directory, control_id), 0)
            self.assertEqual(runtime.checks, 40)
            self.assertTrue(set(runtime.pending_counts) <= {0, 1})
            self.assertEqual(runtime.close_calls, [2])
            self.assertEqual(json.loads((directory / 'status.json').read_bytes())['revision'], 0)
            closed = json.loads((directory / 'closed.json').read_bytes())
            self.assertEqual(set(closed), {'schema', 'control_id', 'instance_id', 'pid',
                'configuration_sha256', 'components_closed', 'error_code', 'status'})
            self.assertTrue(closed['components_closed'])
            self.assertIsNone(closed['error_code'])
            self.assertFalse((directory / 'failure.json').exists())
            self.assertFalse((directory / 'diagnostic.json').exists())
            pending = [p for p in directory.iterdir() if p.name.startswith('.status.json.')]
            self.assertEqual(len(pending), 1)
            self.assertEqual(json.loads(pending[0].read_bytes())['state'], 'closed')
        finally:
            if runtime.reader is not None:
                runtime.reader.close()

    def test_display_disk_full_keeps_supervision_and_recovers(self):
        directory = self.root / 'io-failure'
        config = self.configuration()
        control_id, sha = str(uuid4()), 'b' * 64
        identity = dict(control_id=control_id, instance_id=config.instance_id, configuration_sha256=sha)
        runtime = BoundedRuntime(directory, identity)
        original = entry.replace_status
        events = [threading.Event() for unused in range(3)]
        attempts = []

        def write(candidate, target):
            if not target.exists():
                return original(candidate, target)
            revision = json.loads(candidate.read_bytes())['revision']
            attempts.append(revision)
            attempt = len(attempts)
            if attempt <= 2:
                # 前一份完整快照保留，模拟后台状态发布卷无空间。
                self.assertEqual(json.loads(target.read_bytes())['revision'], 0)
                events[attempt - 1].set()
                raise OSError(errno.ENOSPC, 'PRIVATE_ACCOUNT_AND_TOKEN')
            original(candidate, target)
            events[2].set()

        def wait_close(seconds):
            if seconds and 2 <= runtime.checks <= 4:
                self.assertTrue(events[runtime.checks - 2].wait(5))
            return runtime.closed

        runtime.wait_close_request = wait_close
        with patch.object(entry, 'Runtime', return_value=runtime), patch.object(entry, 'replace_status', side_effect=write):
            self.assertEqual(entry.run(config, sha, directory, control_id), 0)
        self.assertEqual(runtime.checks, 40)
        self.assertEqual(runtime.close_calls, [2])
        self.assertEqual(attempts[:3], [1, 2, 3])
        self.assertTrue(json.loads((directory / 'closed.json').read_bytes())['components_closed'])
        self.assertFalse((directory / 'failure.json').exists())
        self.assertTrue(flush_process_logs(5))
        body = (self.root / 'process-events.jsonl').read_text(encoding='utf8')
        self.assertNotIn('PRIVATE', body)
        rows = [json.loads(line) for line in body.splitlines()]
        selected = [row for row in rows if row['event'] in ('runtime_status_publish_failed', 'runtime_status_publish_recovered')]
        self.assertEqual([row['event'] for row in selected], ['runtime_status_publish_failed', 'runtime_status_publish_recovered'])
        for row in selected:
            self.assertEqual((row['phase'], row['errno'], row['control_id']),
                             ('loop_status_publish', errno.ENOSPC, control_id))
        self.assertEqual(selected[1]['captured_at'], selected[0]['captured_at'])

    def test_oversized_live_status_keeps_original_snapshot_and_supervision(self):
        directory = self.root / 'oversized'
        config = self.configuration()
        control_id, sha = str(uuid4()), 'd' * 64
        runtime = BoundedRuntime(directory, dict(control_id=control_id, instance_id=config.instance_id,
                                                  configuration_sha256=sha))
        status = runtime.status

        def oversized_status():
            value = status()
            if runtime.checks == 1:
                # 一轮展示超额，读者仍取得原字节，健康核查和接下来的关闭持续推进。
                self.assertEqual(json.loads((directory / 'status.json').read_bytes())['revision'], 0)
                value['extra'] = 'x' * MAX_SNAPSHOT_BYTES
            if runtime.checks == 2:
                value['extra'] = float('nan')
            return value

        runtime.status = oversized_status
        try:
            with patch.object(entry, 'Runtime', return_value=runtime):
                self.assertEqual(entry.run(config, sha, directory, control_id), 0)
            self.assertEqual(runtime.checks, 40)
            self.assertTrue((directory / 'closed.json').exists())
        finally:
            if runtime.reader is not None:
                runtime.reader.close()

    def test_initial_and_final_status_write_errors_leave_control_receipts_valid(self):
        directory = self.root / 'status-write'
        config = self.configuration()
        control_id, sha = str(uuid4()), 'e' * 64
        runtime = BoundedRuntime(directory, dict(control_id=control_id, instance_id=config.instance_id,
                                                  configuration_sha256=sha))

        def deny_status(*unused):
            raise OSError(errno.ENOSPC, 'private display write failure')

        with patch.object(entry, 'Runtime', return_value=runtime), \
                patch.object(entry, 'replace_status', side_effect=deny_status):
            self.assertEqual(entry.run(config, sha, directory, control_id), 0)
        self.assertEqual(runtime.checks, 40)
        self.assertFalse((directory / 'status.json').exists())
        self.assertTrue((directory / 'ready.json').exists())
        self.assertTrue((directory / 'closed.json').exists())
        self.assertEqual(len(list(directory.glob('.status.json.*'))), 1)

    def test_observer_packaged_entry_keeps_control_receipts_when_display_is_unavailable(self):
        source = ROOT / 'packages/observer-read-side/wt_runtime/guanheng_wt_runtime/__main__.py'
        spec = importlib.util.spec_from_file_location('guanheng_wt_runtime.observer_entry_test', source)
        observer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(observer)
        directory = self.root / 'observer'
        config = self.configuration()
        control_id, sha = str(uuid4()), 'f' * 64
        runtime = BoundedRuntime(directory, dict(control_id=control_id, instance_id=config.instance_id,
                                                  configuration_sha256=sha))
        runtime.wait_close_request = lambda _seconds: runtime.closed
        status = runtime.status
        attempted = []

        def snapshot():
            value = status()
            if runtime.checks == 1:
                # 超额状态保持旧文件，下一份正常状态仍沿原替换入口。
                value['extra'] = 'x' * MAX_SNAPSHOT_BYTES
            return value

        def replace(candidate, target):
            revision = json.loads(candidate.read_bytes())['revision']
            attempted.append(revision)
            if revision == 2:
                raise OSError(errno.ENOSPC, 'synthetic display file failure')
            entry.replace_status(candidate, target)

        runtime.status = snapshot
        with patch.object(observer, 'Runtime', return_value=runtime), \
                patch.object(observer, '_path', lambda path, **unused: Path(path)), \
                patch.object(observer, 'replace_status', side_effect=replace):
            self.assertEqual(observer.run(config, sha, directory, control_id), 0)
        self.assertEqual(runtime.checks, 40)
        self.assertNotIn(1, attempted)
        self.assertIn(2, attempted)
        self.assertIn(3, attempted)
        self.assertEqual(json.loads((directory / 'status.json').read_bytes())['state'], 'closed')
        self.assertFalse(list(directory.glob('.status.json.*')))
        self.assertTrue((directory / 'closed.json').exists())

    def test_background_keeps_latest_candidate_during_blocked_write(self):
        entered, release, latest = (threading.Event() for _ in range(3))
        published = []

        def publish(raw):
            revision = json.loads(raw)['revision']
            published.append(revision)
            if revision == 0:
                entered.set()
                self.assertTrue(release.wait(5))
            else:
                latest.set()
            return True

        writer = BackgroundSnapshotPublisher(publish)
        try:
            writer.submit({'revision': 0})
            self.assertTrue(entered.wait(5))
            for revision in range(1, 101):
                writer.submit({'revision': revision})
            release.set()
            self.assertTrue(latest.wait(5))
            self.assertEqual(published, [0, 100])
        finally:
            release.set()
            writer.stop(5)

    def test_ready_control_receipt_conflict_remains_strict(self):
        directory = self.root / 'strict-control'
        runtime = BoundedRuntime(directory, {})
        original = entry._publish
        def deny_ready(directory, name, value, **kwargs):
            if name == 'ready.json':
                error = PermissionError(errno.EACCES, 'PRIVATE_READY_PATH')
                error.winerror = 32
                raise error
            return original(directory, name, value, **kwargs)
        with patch.object(entry, 'Runtime', return_value=runtime), \
                patch.object(entry, '_publish', side_effect=deny_ready):
            self.assertEqual(entry.run(self.configuration(), 'c' * 64, directory, str(uuid4())), 2)
        diagnostic = json.loads((directory / 'diagnostic.json').read_bytes())
        self.assertEqual(diagnostic['failure']['phase'], 'ready_publish')
        self.assertEqual(diagnostic['failure']['winerror'], 32)
        self.assertTrue((directory / 'failure.json').exists())
        self.assertFalse((directory / 'ready.json').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
