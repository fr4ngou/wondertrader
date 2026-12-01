"""部署边界校验真实支持的来源包装，错误路径不得到达原start入口。"""
import importlib.util
import json
from pathlib import Path
import sys
import unittest

import test_storage_layout as fixtures

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'scripts'))
import storage_runtime
from storage import StorageLayout


class StorageRuntimeTests(unittest.TestCase):
    def test_nested_source_base_cannot_hide_an_inconsistent_native_store(self):
        fixture = fixtures.StorageLayoutTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        filename, _ = fixture.configuration('nested')
        layout = StorageLayout.load(filename, environment={})
        source = fixture.root / 'source.json'
        value = {'history': {'base': {'collection': {'storage_root': str(layout.path('market.native_store'))},
                                   'minute_native': {'storage_root': str(layout.path('market.native_store'))}}}}
        source.write_text(json.dumps(value), encoding='utf-8')
        import hashlib
        config = {'source_configuration': {'path': str(source), 'sha256': hashlib.sha256(source.read_bytes()).hexdigest()}}
        storage_runtime._verify_market(layout, config)
        value['history']['base']['collection']['storage_root'] = str(fixture.root / 'wrong')
        source.write_text(json.dumps(value), encoding='utf-8')
        config['source_configuration']['sha256'] = hashlib.sha256(source.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, 'binding_mismatch'):
            storage_runtime._verify_market(layout, config)


if __name__ == '__main__':
    unittest.main()
