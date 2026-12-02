"""实际子进程的输出从配置生成，隐藏入口保持隐藏。"""
import json
import os
from pathlib import Path
import sys
import subprocess
import unittest
from unittest.mock import patch

import test_storage_layout as fixtures

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'scripts'))
import storage


class StorageEntryTests(unittest.TestCase):
    def test_research_child_writes_to_two_configured_area_locations(self):
        fixture = fixtures.StorageLayoutTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        script = fixture.root / 'research.py'
        script.write_text('import sys,os,json\nfrom pathlib import Path\n'
                          'root=Path(sys.argv[sys.argv.index("--output")+1]);root.mkdir(parents=True)\n'
                          '(root/"result.json").write_text(json.dumps(dict(configuration=os.environ["GUANHENG_STORAGE_CONFIG"])))', encoding='utf-8')
        for name in ('alpha', 'beta'):
            config, value = fixture.configuration(name)
            value['work']['research'] = name + '-experiments'
            config.write_text(json.dumps(value), encoding='utf-8')
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(storage.main(['--storage-config', str(config), 'research', '--python', sys.executable,
                                               '--script', str(script), '--topic', 'topic', '--experiment', 'trial']), 0)
            target = Path(value['work_root']) / (name + '-experiments') / 'topic/trial/result.json'
            self.assertEqual(json.loads(target.read_text())['configuration'], str(config))

    @unittest.skipUnless(os.name == 'nt', 'Windows hidden entry')
    def test_pythonw_worker_does_not_open_an_extra_console(self):
        with patch.object(storage.sys, 'executable', 'pythonw.exe'), patch.object(storage.subprocess, 'call', return_value=0) as call:
            storage._call(['owner-python', 'owner-entry'])
        self.assertEqual(call.call_args.kwargs['creationflags'], storage.subprocess.CREATE_NO_WINDOW)

    def test_viewer_requires_utf8_before_opening_any_config_or_log(self):
        result = subprocess.run([sys.executable, '-X', 'utf8=0', '-B', str(ROOT / 'scripts/storage_viewer.py'),
                                 '--storage-config', 'missing-config.json', '--log-file', 'missing-log.txt'],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('storage_viewer_utf8_interpreter_required', result.stderr)
        self.assertNotIn('FileNotFoundError', result.stderr)
