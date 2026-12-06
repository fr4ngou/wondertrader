import hashlib
import io
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from project_support import qmt_build_deps as deps


def installed(prefix, cache):
    for file in ('conda-meta/history', 'Library/include/grpcpp/grpcpp.h',
                 'Library/include/spdlog/spdlog.h', 'Library/include/rapidjson/document.h',
                 'Library/include/google/protobuf/message.h', 'Library/bin/cmake.exe', 'Library/bin/ninja.exe'):
        path = prefix / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()


class DependencyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.build = Path(temporary.name).resolve() / 'custom build'

    def test_first_build_offline_reuse_and_recovery(self):
        with patch.object(deps, 'install', side_effect=installed) as install:
            first = deps.dependency_prefix(self.build)
            self.assertEqual(first.parent, self.build / 'qmt-deps')
            self.assertEqual(first, deps.dependency_prefix(self.build))
            install.assert_called_once()
            (first / 'Library/bin/cmake.exe').unlink()
            self.assertNotEqual(first, deps.dependency_prefix(self.build))
            self.assertEqual(2, install.call_count)

    def test_failed_setup_can_retry(self):
        with patch.object(deps, 'install', side_effect=OSError('interrupted')):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                deps.dependency_prefix(self.build)
        self.assertEqual(list((self.build / 'qmt-deps').iterdir()), [])
        with patch.object(deps, 'install', side_effect=installed):
            self.assertTrue(deps.ready(deps.dependency_prefix(self.build)))

    def test_existing_prefix_never_bootstraps(self):
        prefix = self.build.parent / 'existing'
        prefix.mkdir()
        with patch.object(deps, 'install') as install:
            self.assertEqual(prefix.resolve(), deps.dependency_prefix(self.build, prefix))
            with self.assertRaises(FileNotFoundError):
                deps.dependency_prefix(self.build, prefix / 'missing')
            self.assertFalse(self.build.exists())
            install.assert_not_called()

    def test_bootstrap_verifies_archive_before_running_win64_solver(self):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w:bz2') as archive:
            data = b'mock exe'
            member = tarfile.TarInfo('Library/bin/micromamba.exe')
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        archive = stream.getvalue()
        self.build.mkdir()
        prefix = self.build / 'env'
        with patch.object(deps, 'urlopen', side_effect=lambda *a, **k: io.BytesIO(archive)), \
                patch.object(deps.subprocess, 'run') as run:
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                deps.install(prefix, self.build)
            run.assert_not_called()
            with patch.object(deps, 'BOOTSTRAP_SHA256', hashlib.sha256(archive).hexdigest()):
                deps.install(prefix, self.build)
            args = run.call_args.args[0]
            self.assertEqual(args[args.index('--prefix') + 1], str(prefix))
            self.assertEqual(args[args.index('--platform') + 1], 'win-64')
            self.assertEqual(args[args.index('--channel') + 1], deps.CHANNEL)
            self.assertEqual(tuple(args[-len(deps.PACKAGES):]), deps.PACKAGES)


if __name__ == '__main__':
    unittest.main()
