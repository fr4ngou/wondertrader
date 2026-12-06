import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
from project_support import guanheng_release as release


class ReleaseTest(unittest.TestCase):
    def test_package_reuses_components_and_preserves_last_good_release(self):
        with tempfile.TemporaryDirectory() as directory:
            build = Path(directory)
            sample = build / 'sample'
            sample.write_bytes(b'example')
            with patch.object(release, 'native_identity', return_value='native-one'):
                release.publish(ROOT, build, 'native', dict.fromkeys(release.NATIVE, sample), native_inputs='native-one')
                for role in ('wtpy', 'observer'):
                    files = ({'strategies/strategy_v1_wtpy/'+name: sample for name in ('run_strategy.py', 'live_input.py')}
                             if role == 'wtpy' else {'fixture': sample})
                    release.publish(ROOT, build, role, files)
                target = release.assemble(ROOT, build, build / 'dist')
                before = target.read_bytes()
                with ZipFile(target) as package:
                    receipts = json.loads(package.read('RELEASE.json'))
                    self.assertEqual(set(receipts), {'observer', 'wtpy', 'native'})
                    self.assertEqual(package.read('native/sdk/QmtProxySdk.dll'), b'example')
                    self.assertIn('Backtest.cmd', package.namelist())
                    self.assertIn(b'launch.py" strategy %*', package.read('Run-Strategy.cmd'))
                    config = json.loads(package.read('strategy.example.json'))
                    self.assertEqual(config['binding_id'], '')
                    self.assertNotIn('current_input', config)
                    self.assertIn('wtpy/strategies/strategy_v1_wtpy/live_input.py', package.namelist())
            with patch.object(release, 'native_identity', return_value='native-two'):
                with self.assertRaisesRegex(ValueError, '原生输入'):
                    release.assemble(ROOT, build, target.parent)
            with ZipFile(release.component(build, 'wtpy'), 'a') as archive:
                archive.writestr('unexpected', 'extra')
            with patch.object(release, 'native_identity', return_value='native-one'):
                with self.assertRaisesRegex(ValueError, '清单'):
                    release.assemble(ROOT, build, target.parent)
            self.assertEqual(target.read_bytes(), before)

    def test_console_build_includes_current_typescript_sources(self):
        declaration = json.loads((ROOT / 'config/observer-source.json').read_bytes())['frontend']
        sources = subprocess.check_output(
            ['git', 'ls-files', declaration['project'] + '/src'], cwd=ROOT, text=True).splitlines()
        self.assertTrue(set(sources) <= set(declaration['files']))

if __name__ == '__main__':
    unittest.main()
