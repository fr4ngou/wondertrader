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
                    'src/QmtAdapters/manager/appearance.py', 'src/QmtAdapters/manager/capabilities.py',
                    'src/QmtAdapters/manager/configuration.py', 'src/QmtAdapters/manager/onboarding.py',
                    'src/QmtAdapters/proxy/paper.py', 'src/QmtAdapters/proxy/paper_config.py',
                    'src/QmtAdapters/proxy/paper_ledger.py', 'src/QmtAdapters/proxy/pair.py', 'src/QmtAdapters/proxy/activity.py',
                    'proto/qmt/proxy/v1/history.proto', 'scripts/qmt_sdk_manifest.py',
                    'connectors/qmt_shm/host/guanheng_qmt_shm/memory_runtime.py'}
        self.assertFalse(expected.difference(files))
        license_data = files['src/QmtAdapters/distribution/CPYTHON-3.6.8-LICENSE.txt'].read_bytes()
        self.assertEqual(sha256(license_data).hexdigest(),
                         'b9a6d9320b8f2693e8d41e496ce56caadacaddcca9be2a64a61749278f425cf2')
        for name in files:
            self.assertNotIn('.qmt-runtime', name)
            self.assertNotIn(Path(name).suffix, ('.key', '.pem', '.db'))
            self.assertNotEqual(Path(name).name, 'strategy.py')
            if Path(name).suffix == '.json':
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

    def test_directory_build_is_verifiable_and_preserves_existing_install(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            sources = root / builder.DIST
            sources.mkdir(parents=True)
            wheel = b'wheel fixture'
            lock = sources / 'windows-cp312.lock'
            lock.write_text(f'fixture==1 --hash=sha256:{sha256(wheel).hexdigest()}\n')
            output = root / 'output'

            def download(command, *, check):
                wheels = Path(command[command.index('--dest') + 1])
                wheels.mkdir()
                (wheels / 'fixture.whl').write_bytes(wheel)

            with patch.object(builder, 'release_sources', return_value={builder.DIST.as_posix() + '/windows-cp312.lock': lock}), \
                    patch.object(subprocess, 'run', side_effect=download) as pip:
                installed = builder.build(root, output, directory_only=True)
                self.assertEqual(installed, output / builder.DIRECTORY)
                self.assertFalse((output / builder.ARCHIVE).exists())
                self.assertEqual(launcher.verify(installed), installed / builder.DIST / lock.name)
                pair = installed / 'pair'
                pair.mkdir()
                with self.assertRaises(FileExistsError):
                    builder.build(root, output, directory_only=True)
                self.assertTrue(pair.is_dir())
                self.assertEqual(pip.call_count, 1)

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
