"""全新私有目录里生成配套的 QuoteFactory 与 CTA 配置，完全使用替身路径。"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ENTRY = Path(__file__).resolve().parents[3] / 'src/QmtAdapters/examples/minute_feed.py'


class MinuteFeedTests(unittest.TestCase):
    def test_writer_and_consumer_share_paths_and_matching_ports(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            (base/'asset.json').write_text('{}')
            assets = dict.fromkeys(('session', 'commodity', 'contract', 'holiday'), 'asset.json')
            (base/'base.json').write_text(json.dumps({'basefiles': assets}))
            (base/'client.json').write_text(json.dumps({'endpoint': 'localhost:1'}))
            args = [sys.executable, '-I', '-B', str(ENTRY), '--basefiles', str(base/'base.json'),
                    '--client', str(base/'client.json'), '--statemonitor', str(base/'asset.json'),
                    '--code', 'SSE.510300', '--storage', str(base/'shared store'), '--quote-port', '9011',
                    '--query-port', '4010', '--output', str(base/'pair')]
            subprocess.run(args, check=True)
            writer = json.loads((base/'pair/factory.json').read_bytes())
            cta = json.loads((base/'pair/cta-feed.json').read_bytes())
            self.assertFalse(writer['writer']['disablemin1'])
            self.assertEqual(writer['writer']['path'], cta['data']['store']['path'])
            self.assertEqual(writer['basefiles']['contract'], str((base/'asset.json').resolve()))
            self.assertEqual(writer['parsers'][0]['code'], 'SSE.510300')
            self.assertEqual(cta['parsers'][0]['module'], 'ParserUDP')
            broadcaster = writer['broadcaster']
            self.assertEqual(broadcaster['broadcast'], [dict(host='127.0.0.1', type=2, port=9011)])
            self.assertEqual(broadcaster['sport'], cta['parsers'][0]['sport'])
            self.assertEqual(9011, cta['parsers'][0]['bport'])
            reused = subprocess.run(args, capture_output=True)
            self.assertNotEqual(reused.returncode, 0)
