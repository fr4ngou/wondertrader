"""原生依赖在无网络、无编译器的情况下也可验证。"""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.project_support import qmt_build_deps as deps


class NativeDependencies(unittest.TestCase):
    def test_explicit_sha256_locks(self):
        for platform in ('win', 'linux'):
            source = deps.LOCK.with_name(f'qmt_build_deps_{platform}64.txt')
            rows = [line for line in source.read_text().splitlines() if not line.startswith('#')]
            self.assertEqual(rows.pop(0), '@EXPLICIT')
            self.assertEqual(len(rows), len(set(rows)))
            for row in rows:
                self.assertRegex(row, rf'^https://conda\.anaconda\.org/conda-forge/({platform}-64|noarch)/'
                                      r'[^/]+\.(conda|tar\.bz2)#[0-9a-f]{64}$')
            for package in ('libgrpc', 'libprotobuf', 'cmake', 'ninja', 'libboost-devel', 'rapidjson', 'zlib'):
                self.assertTrue(any(f'/{package}-' in row for row in rows))

    def test_offline_reuse_is_bound_to_the_lock(self):
        with TemporaryDirectory() as folder, patch.object(deps.sys, 'platform', 'linux'), \
             patch.object(deps.platform, 'machine', return_value='x86_64'), \
             patch.object(deps, 'install') as install, patch.object(deps, 'ready', return_value=True):
            build = Path(folder)
            with self.assertRaisesRegex(ValueError, '离线'):
                deps.dependency_prefix(build, offline=True)
            install.assert_not_called()
            prefix = deps.dependency_prefix(build)
            self.assertEqual(deps.dependency_prefix(build, offline=True), prefix)
            install.assert_called_once()
            changed = build / 'changed.txt'
            changed.write_text('new recipe')
            with patch.object(deps, 'LOCK', changed):
                with self.assertRaisesRegex(ValueError, '离线'):
                    deps.dependency_prefix(build, offline=True)
                self.assertEqual(deps.dependency_prefix(build, prefix, offline=True), prefix)

    def test_build_lock_excludes_concurrent_publication_and_releases(self):
        with TemporaryDirectory() as folder:
            build = Path(folder)
            with deps.native_build_lock(build):
                with self.assertRaisesRegex(ValueError, '正在|正被'):
                    with deps.native_build_lock(build):
                        self.fail('lock taken twice')
            with deps.native_build_lock(build):
                pass
