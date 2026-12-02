"""冻结版本换址后仍按原SHA读取；当前源码更新不能替代历史版本。"""
import hashlib
import json
from pathlib import Path
import sys
import unittest

import test_storage_layout as fixtures

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'scripts'))
from research_inputs import ResearchInputs
from storage import StorageLayout


class ResearchInputTests(unittest.TestCase):
    def test_moved_snapshot_keeps_signal_identity_and_old_metadata_bytes(self):
        fixture = fixtures.StorageLayoutTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        config, _ = fixture.configuration('research')
        layout = StorageLayout.load(config, environment={})
        old = fixture.root / 'old/run_cross_market.py'
        old.parent.mkdir()
        old.write_bytes(b'new, different version')
        snapshot = layout.path('work_root') / 'research/moved/0-run_cross_market.py'
        snapshot.parent.mkdir(parents=True)
        snapshot.write_bytes(b'frozen version')
        sha = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        proof = fixture.root / 'inputs.json'
        proof.write_text(json.dumps({'sources': [{'path': str(old), 'snapshot': str(snapshot), 'sha256': sha}],
                                     'reference': str(fixture.root / 'old')}), encoding='utf-8')
        before = proof.read_bytes()
        registry = fixture.root / 'registry.json'
        registry.write_text(json.dumps({'schema': 'guanheng.research-inputs.v1', 'named_inputs': {},
            'directories': {'reference': {'old': str(old.parent), 'target': str(snapshot.parent)}},
            'entries': [{'old': str(old), 'sha256': sha, 'candidates': [str(old), str(snapshot)]}]}), encoding='utf-8')
        reader = ResearchInputs(layout, registry)
        value = reader.proof(proof)
        self.assertEqual(value['signal_path'], str(snapshot))
        self.assertEqual(value['sources'][0]['origin_path'], str(old))
        self.assertEqual(value['reference'], str(snapshot.parent))
        self.assertEqual(reader.signal_path(value, requested=old), snapshot)
        self.assertEqual(proof.read_bytes(), before)
        snapshot.write_bytes(b'another different version')
        with self.assertRaises(FileNotFoundError):
            reader.resolve(old, sha)


if __name__ == '__main__':
    unittest.main()
