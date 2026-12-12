"""管理器交付物必须能脱离工作树校验；失败的离线构建保留上一发行包。"""
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from project_support import qmt_manager_build as builder
from qmt_build import build_runtime

spec = importlib.util.spec_from_file_location('release_launch', ROOT / builder.DIST / 'launch.py')
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class ManagerBuildTests(unittest.TestCase):
    def test_source_allowlist_covers_offline_setup_and_never_packs_instances(self):
        files = builder.release_sources(ROOT)
        expected = {'launch.py', 'Start-QmtManager.cmd', 'src/QmtAdapters/manager/desktop.py',
                    'src/QmtAdapters/examples/account_monitor.py',
                    'src/QmtAdapters/manager/web/favicon.svg', 'src/QmtAdapters/manager/web/favicon.ico',
                    'src/QmtAdapters/manager/appearance.py', 'src/QmtAdapters/manager/capabilities.py',
                    'src/QmtAdapters/manager/configuration.py', 'src/QmtAdapters/manager/onboarding.py',
                    'src/QmtAdapters/proxy/paper.py', 'src/QmtAdapters/proxy/paper_config.py',
                    'src/QmtAdapters/proxy/paper_ledger.py', 'src/QmtAdapters/proxy/pair.py', 'src/QmtAdapters/proxy/activity.py',
                    'src/QmtAdapters/proxy/collection_profile.py', 'src/QmtAdapters/proxy/exchange_calendar.py',
                    'proto/qmt/proxy/v1/history.proto', 'scripts/qmt_sdk_manifest.py',
                    'connectors/qmt_shm/host/guanheng_qmt_shm/memory_runtime.py'}
        self.assertFalse(expected.difference(files))
        self.assertNotIn('src/QmtAdapters/manager/collection.py', files)
        self.assertNotIn('src/QmtAdapters/proxy/collection_archive.py', files)
        self.assertFalse(any(name.startswith('dist/QuoteFactory/') for name in files))
        license_data = files['src/QmtAdapters/distribution/CPYTHON-3.6.8-LICENSE.txt'].read_bytes()
        self.assertEqual(sha256(license_data).hexdigest(),
                         'b9a6d9320b8f2693e8d41e496ce56caadacaddcca9be2a64a61749278f425cf2')
        public_basefiles = {'dist/common/stk_comms.json', 'dist/common/sessions.json', 'dist/common/holidays.json'}
        for name in files:
            self.assertNotIn('.qmt-runtime', name)
            self.assertNotIn(Path(name).suffix, ('.key', '.pem', '.db'))
            self.assertNotEqual(Path(name).name, 'strategy.py')
            if Path(name).suffix == '.json' and name not in public_basefiles:
                self.assertTrue(name.endswith('.example.json'))

    def test_offline_build_failure_preserves_previous_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            archive = output / builder.ARCHIVE
            archive.write_bytes(b'prior release')
            failure = subprocess.CalledProcessError(1, ['pip'])
            with patch.object(subprocess, 'run', side_effect=failure) as install, \
                    patch.object(builder, 'release_sources', return_value={}), \
                    self.assertRaises(subprocess.CalledProcessError):
                builder.build(ROOT, output, output)
            self.assertIn('--no-index', install.call_args.args[0])
            self.assertIn('--require-hashes', install.call_args.args[0])
            self.assertEqual(list(output.iterdir()), [archive])
            self.assertEqual(archive.read_bytes(), b'prior release')

    def test_mirror_fallback_keeps_hash_verification(self):
        mirror = 'https://mirror.example.org/simple'
        with tempfile.TemporaryDirectory() as folder, patch.object(builder, 'release_sources', return_value={}), \
                patch.object(subprocess, 'run', side_effect=subprocess.CalledProcessError(1, ['pip'])) as pip:
            with self.assertRaises(subprocess.CalledProcessError):
                builder.build(ROOT, Path(folder), index_url=mirror)
            self.assertEqual([c.args[0][-1] for c in pip.call_args_list], [mirror, 'https://pypi.org/simple'])
            for call in pip.call_args_list:
                self.assertIn('--require-hashes', call.args[0])

    def test_directory_build_is_verifiable_and_preserves_existing_install(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            sources = root / builder.DIST
            sources.mkdir(parents=True)
            wheel = b'wheel fixture'
            lock = sources / 'windows-cp312.lock'
            lock.write_text(f'fixture==1 --hash=sha256:{sha256(wheel).hexdigest()}\n')
            script = root / 'launch.py'
            script.write_text('first')
            output = root / 'output'

            def download(command, *, check):
                wheels = Path(command[command.index('--dest') + 1])
                wheels.mkdir()
                (wheels / 'fixture.whl').write_bytes(wheel)

            with patch.object(builder, 'release_sources', return_value={
                    builder.DIST.as_posix() + '/windows-cp312.lock': lock, 'launch.py': script}), \
                    patch.object(subprocess, 'run', side_effect=download) as pip:
                installed = builder.build(root, output, directory_only=True)
                self.assertEqual(installed, output / builder.DIRECTORY)
                self.assertFalse((output / builder.ARCHIVE).exists())
                self.assertEqual(launcher.verify(installed), installed / builder.DIST / lock.name)
                state = ('pair/client.key', 'manager-data/collection.json', 'collection/history/his/sample.dsb',
                         'runtimes/fixed/installed')
                for name in state:
                    (installed/name).parent.mkdir(parents=True, exist_ok=True)
                    (installed/name).write_text(name)
                script.write_text('second')
                self.assertEqual(builder.build(root, output, directory_only=True), installed)
                self.assertEqual(launcher.verify(installed), installed / builder.DIST / lock.name)
                self.assertEqual((installed/'launch.py').read_text(), 'second')
                self.assertTrue(all((installed/name).read_text() == name for name in state))
                self.assertEqual(pip.call_count, 2)

    def test_directory_update_rolls_back_on_a_locked_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            old, new = root/'old', root/'new'
            first = root/'first'
            first.write_text('first')
            second = root/'second'
            second.write_text('second')
            builder.write_directory(old, {'a.py': first, 'b.py': first})
            builder.write_directory(new, {'a.py': second, 'b.py': second})
            replace = builder.os.replace

            def locked(src, dst):
                if src == new/'b.py':
                    raise PermissionError('locked')
                replace(src, dst)

            with patch.object(builder.os, 'replace', side_effect=locked), self.assertRaises(PermissionError):
                builder.update_directory(new, old)
            self.assertEqual((old/'a.py').read_text(), 'first')
            self.assertEqual((old/'b.py').read_text(), 'first')
            launcher.verify(old)

    def test_rebuild_replaces_runtime_and_failed_build_preserves_it(self):
        with tempfile.TemporaryDirectory() as folder:
            build = Path(folder)
            (build/'sdk').mkdir()
            sources = [build/'ParserQmtProxy.dll', build/'TraderQmtProxy.dll', build/'sdk/QmtProxySdk.dll']

            def fake_build(release):
                def run(command, *, check):
                    output = Path(command[command.index('-RuntimeOutput') + 1])
                    output.mkdir()
                    (output/f'dependency-{release}.dll').write_text(release)
                    for source in sources:
                        source.write_text(release)
                return run

            for release in ('first', 'second'):
                with patch('qmt_build.subprocess.run', side_effect=fake_build(release)):
                    runtime = build_runtime(build, build)
                self.assertEqual({path.name for path in runtime.iterdir()},
                                 {path.name for path in sources} | {f'dependency-{release}.dll'})
                self.assertTrue(all(path.read_text() == release for path in runtime.iterdir()))
            with patch('qmt_build.subprocess.run', side_effect=subprocess.CalledProcessError(1, 'powershell')), \
                    self.assertRaises(subprocess.CalledProcessError):
                build_runtime(build, build)
            self.assertEqual((runtime/'TraderQmtProxy.dll').read_text(), 'second')

    def test_runtime_integrity_rejects_modified_or_external_payload(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            package = root / 'package'
            package.mkdir()
            source = package / 'module.py'
            source.write_bytes(b'pass')
            digest = sha256(source.read_bytes()).hexdigest()
            manifest = package / 'SHA256.json'
            manifest.write_text(json.dumps({'module.py': digest}), encoding='ascii')
            self.assertEqual(launcher.verify(package), package / builder.DIST / 'windows-cp312.lock')
            source.write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, '校验失败'):
                launcher.verify(package)
            (root/'external.py').write_bytes(b'pass')
            manifest.write_text(json.dumps({'../external.py': digest}), encoding='ascii')
            with self.assertRaisesRegex(ValueError, '校验失败'):
                launcher.verify(package)


if __name__ == '__main__':
    unittest.main()
