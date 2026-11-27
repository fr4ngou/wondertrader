"""仓库示例必须通过正式配置准入；可选实机 SDK 用例覆盖真实 CLI 配对/核验。"""
from contextlib import redirect_stdout
from copy import deepcopy
import io
from hashlib import sha256
import json
import os
from pathlib import Path, PureWindowsPath
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / 'connectors/qmt_shm/agent'), str(ROOT / 'connectors/qmt_shm/host')]
from guanheng_qmt_shm import private_files, trade_pair
from guanheng_qmt_shm.trade_cli import main
from guanheng_qmt_shm.trade_pair import _admit_pair_storage, _require_pair_volume, _snapshot, verify_product_pair
from guanheng_qmt_shm_agent.protocol import canonical

EXAMPLES = ROOT / 'connectors/qmt_shm/examples'


class PairStorageTests(unittest.TestCase):
    def test_standalone_pair_accepts_writes_under_configured_instance(self):
        with patch.object(trade_pair, 'Path', PureWindowsPath), patch.object(
                PureWindowsPath, 'resolve', lambda path: path, create=True), patch.object(
                trade_pair, '_inspect', side_effect=FileNotFoundError):
            for drive in ('C:', 'F:'):
                pair = PureWindowsPath(drive + '/instance/pair')
                cfg = dict(listen_host='127.0.0.1', journal_path=str(pair.parent / 'journal.sqlite'))
                for enabled in (False, True):
                    with self.subTest(drive=drive, writes_enabled=enabled):
                        _admit_pair_storage(pair, dict(cfg, writes_enabled=enabled))
                for journal in ('D:/foreign/journal.sqlite', str(pair.parent / 'other/journal.sqlite'),
                                str(pair), str(pair.parent / 'journal.sqlite:stream')):
                    with self.subTest(journal=journal), self.assertRaisesRegex(ValueError, 'instance parent'):
                        _admit_pair_storage(pair, dict(cfg, writes_enabled=True, journal_path=journal))
                with self.assertRaisesRegex(ValueError, 'loopback'):
                    _admit_pair_storage(pair, dict(cfg, writes_enabled=True, listen_host='0.0.0.0'))

    def test_writable_standalone_pair_rejects_aliases_before_sqlite_open(self):
        pair = PureWindowsPath('C:/instance/pair')
        canonical = pair.parent / 'communication.sqlite'
        for alias, resolved in (('COMMUN~1.SQL', canonical),
                                ('communication.sqlite.', canonical.with_name('communication.sqlite.')),
                                ('communication.sqlite ', canonical.with_name('communication.sqlite '))):
            with self.subTest(alias=alias), patch.object(trade_pair, 'Path', PureWindowsPath), patch.object(
                    PureWindowsPath, 'resolve', return_value=resolved, create=True), patch.object(
                    trade_pair, '_inspect', side_effect=FileNotFoundError):
                config = dict(writes_enabled=True, listen_host='127.0.0.1',
                              journal_path=str(pair.parent / alias))
                with self.assertRaisesRegex(ValueError, 'canonical journal path'):
                    _admit_pair_storage(pair, config)

    def test_writable_standalone_pair_rejects_resolved_sidecar_alias(self):
        pair = PureWindowsPath('C:/instance/pair')
        journal = pair.parent / 'db.sqlite'
        wal = journal.with_name('db.sqlite-wal')
        config = dict(writes_enabled=True, listen_host='127.0.0.1', journal_path=str(journal))

        def resolve(path):
            return path.with_name('another-file') if path == wal else path

        with patch.object(trade_pair, 'Path', PureWindowsPath), patch.object(
                PureWindowsPath, 'resolve', resolve, create=True), patch.object(trade_pair, '_inspect'):
            with self.assertRaisesRegex(ValueError, 'canonical journal path'):
                _admit_pair_storage(pair, config)

    def test_legacy_pair_retains_separate_journal_location(self):
        _admit_pair_storage(PureWindowsPath('E:/installation/pair'), dict(
            writes_enabled=True, listen_host='127.0.0.1', journal_path='D:/state/journal.sqlite'))

    def test_writable_standalone_pair_rejects_linked_journal_and_sidecars(self):
        pair = PureWindowsPath('C:/instance/pair')
        journal = pair.parent / 'journal.sqlite'
        config = dict(writes_enabled=True, listen_host='127.0.0.1', journal_path=str(journal))
        inspect = trade_pair._inspect
        # 验证 C 卷准入，并在本机临时卷上使用真实文件身份和硬链接。
        with tempfile.TemporaryDirectory() as folder, patch.object(
                trade_pair, 'Path', PureWindowsPath), patch.object(
                PureWindowsPath, 'resolve', lambda path: path, create=True), patch.object(
                trade_pair, '_inspect', side_effect=lambda path: inspect(parent / path.name)):
            parent = Path(folder).resolve()
            source = parent / 'other'
            source.write_bytes(b'independent original')
            for suffix in ('', '.owner', '-wal', '-shm', '-journal'):
                with self.subTest(suffix=suffix):
                    artifact = parent / (journal.name + suffix)
                    artifact.write_bytes(b'ordinary existing file')
                    _admit_pair_storage(pair, config)
                    self.assertEqual(artifact.read_bytes(), b'ordinary existing file')
                    artifact.unlink()
                    os.link(source, artifact)
                    with self.assertRaises(ValueError):
                        _admit_pair_storage(pair, config)
                    self.assertEqual(source.read_bytes(), b'independent original')
                    artifact.unlink()

    def test_pair_volume_rejects_shared_or_missing_acl_support(self):
        pair = PureWindowsPath('C:/instance/pair')
        with patch.object(private_files, 'os', SimpleNamespace(name='nt')), patch.object(
                private_files.ctypes, 'WinDLL', create=True) as win:
            drive_type = win.return_value.GetDriveTypeW
            get_volume_info = win.return_value.GetVolumeInformationW

            def volume_info(_root, _volume_name, _volume_size, _serial, _max_component, flags, _fs_name, _fs_size):
                flags._obj.value = 0x00000008  # FILE_PERSISTENT_ACLS
                return True

            drive_type.return_value = 3  # DRIVE_FIXED
            get_volume_info.side_effect = volume_info
            _require_pair_volume(pair)
            drive_type.assert_called_with(pair.anchor)
            for volume_type in (1, 2, 4):
                drive_type.return_value = volume_type
                with self.subTest(volume_type=volume_type), self.assertRaisesRegex(ValueError, 'fixed volume'):
                    _require_pair_volume(pair)
            drive_type.return_value = 3
            get_volume_info.side_effect = None
            get_volume_info.return_value = True  # 固定卷报告成功，但没有持久 ACL 能力。
            with patch.object(trade_pair, 'Path', PureWindowsPath), patch.object(trade_pair, '_inspect') as inspect:
                with self.assertRaisesRegex(ValueError, 'persistent ACLs'):
                    verify_product_pair(pair)
                inspect.assert_not_called()


@unittest.skipUnless(os.name == 'nt', '示例面向 Windows QMT，使用 Windows 绝对路径')
class ConfigExampleTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((EXAMPLES / 'qmt-trade-config.example.json').read_bytes())
        self.policy = (EXAMPLES / 'qmt-operation-policy.example.json').read_bytes()
        self.credentials = dict(ipc_secret=b'synthetic-example-ipc-secret-0001',
            http_keys={self.config['http_key_id']: 'synthetic-independent-http-secret'})

    def test_example_has_complete_host_and_product_configuration(self):
        admitted = _snapshot(self.config, self.credentials, self.policy, .2)[5]
        self.assertFalse(admitted.writes_enabled)
        self.assertEqual(admitted.profile['read_operations'], ['account.trade_detail'])

    def test_changed_account_requires_matching_read_binding_and_digest(self):
        changed = deepcopy(self.config)
        changed['trade_binding']['account_id'] = 'OTHER-SYNTHETIC'
        with self.assertRaises(ValueError):
            _snapshot(changed, self.credentials, self.policy, .2)
        changed['trade_profile']['binding_sha256'] = sha256(canonical(changed['trade_binding'])).hexdigest()
        with self.assertRaises(ValueError):
            _snapshot(changed, self.credentials, self.policy, .2)
        changed['operation_profiles']['account.trade_detail']['limits']['account_binding']['account_id'] = 'OTHER-SYNTHETIC'
        self.assertEqual(_snapshot(changed, self.credentials, self.policy, .2)[5].trade_binding['account_id'],
                         'OTHER-SYNTHETIC')

    def test_missing_event_storage_is_rejected_by_product_pair(self):
        changed = deepcopy(self.config)
        del changed['event_storage']
        del changed['event_poll_seconds']
        with self.assertRaises(ValueError):
            _snapshot(changed, self.credentials, self.policy, .2)

    @unittest.skipUnless(os.environ.get('QMT_EXAMPLE_SDK_MANIFEST') and os.environ.get('QMT_EXAMPLE_LICENSE'),
                         '完整 CLI 回归需要已核 SDK 清单和 CPython 许可证')
    def test_cli_pair_and_verify_using_real_sdk_without_starting_services(self):
        import guanheng_qmt_shm_agent
        # 默认沿 Windows 临时目录，可传本机固定卷上的既有私有父目录。
        parent = os.environ.get('QMT_EXAMPLE_PAIR_PARENT')
        environment = {self.config['ipc_secret_env']: self.credentials['ipc_secret'].hex(),
            self.config['http_secret_env']: self.credentials['http_keys'][self.config['http_key_id']]}
        with tempfile.TemporaryDirectory(prefix='qmt-example-', dir=parent) as folder:
            test_root = Path(folder).resolve()
            for enabled in (False, True):
                with self.subTest(writes_enabled=enabled):
                    root = test_root / ('writable' if enabled else 'readonly')
                    root.mkdir()
                    policy = root / 'input-policy.json'
                    policy.write_bytes(self.policy)
                    journal = root / 'must-not-create.sqlite'
                    config = root / 'input-config.json'
                    inputs = dict(self.config, operation_policies_path=str(policy),
                                  journal_path=str(journal), writes_enabled=enabled)
                    config.write_text(json.dumps(inputs), encoding='utf-8')
                    pair = root / 'pair'
                    with patch.dict(os.environ, environment), redirect_stdout(io.StringIO()):
                        self.assertEqual(main(['pair', '--config', str(config), '--memory-sdk-manifest',
                            os.environ['QMT_EXAMPLE_SDK_MANIFEST'], '--stdlib-license', os.environ['QMT_EXAMPLE_LICENSE'],
                            '--reconnect-seconds', '.2', '--source-mode', 'strategy_tick', '--output', str(pair)]), 0)
                        self.assertEqual(main(['verify', '--directory', str(pair), '--installed-agent',
                            str(Path(guanheng_qmt_shm_agent.__file__).resolve().parent)]), 0)
                    self.assertTrue((pair / 'strategy.py').is_file())
                    deployment = json.loads((pair / 'deployment.json').read_bytes())
                    self.assertIs(deployment['host']['writes_enabled'], enabled)
                    self.assertEqual(Path(deployment['host']['journal_path']), journal)
                    self.assertFalse(journal.exists())



if __name__ == '__main__':
    unittest.main()
