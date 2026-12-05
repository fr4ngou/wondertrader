"""以合成配对和独立 QMT 模型目录验证桌面安装路径，不接触券商。"""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT/'src/QmtAdapters'), str(ROOT/'connectors/qmt_shm/host'), str(ROOT/'connectors/qmt_shm/agent')]
from manager import install, setup
from proxy.manifest import build_manifest


class InstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.pair = root/'pair'
        self.qmt = root/'qmt'
        (self.qmt/'python').mkdir(parents=True)
        (self.pair/'sdk').mkdir(parents=True)
        (self.pair/'sdk/api.py').write_bytes(b'# synthetic')
        self.data = b'# synthetic agent\r\n'
        (self.pair/'strategy.py').write_bytes(self.data)
        (self.pair/'pair.json').write_text(json.dumps(build_manifest(self.pair, '0'*64)))
        self.target = self.qmt/'python/Model.py'

    def run_install(self, expected=None):
        return install.install_agent(self.pair, self.qmt, 'Model', expected)

    def test_new_template_update_and_repeat(self):
        self.run_install()
        self.assertEqual(self.target.read_bytes(), self.data)
        self.assertIsNone(self.run_install(install.digest(self.data))[1])
        self.target.write_bytes(b'custom template')
        _, backup = self.run_install(install.digest(b'custom template'))
        self.assertEqual(backup.read_bytes(), b'custom template')
        self.assertEqual(backup.parent, self.pair)
        self.assertEqual(self.target.read_bytes(), self.data)

    def test_changed_model_and_changed_pair_refused(self):
        self.target.write_bytes(b'edited')
        with self.assertRaises(ValueError):
            self.run_install(install.digest(b'old'))
        (self.pair/'strategy.py').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            self.run_install(install.digest(b'edited'))
        self.assertEqual(self.target.read_bytes(), b'edited')

    def test_failed_publish_keeps_original_and_backup(self):
        self.target.write_bytes(b'original')
        with patch.object(install.os,'replace',side_effect=PermissionError), self.assertRaises(PermissionError):
            self.run_install(install.digest(b'original'))
        self.assertEqual(self.target.read_bytes(), b'original')
        self.assertEqual(next(self.pair.glob('*.bak')).read_bytes(), b'original')
        self.assertFalse(list(self.target.parent.glob('*.tmp')))

    def test_rejects_model_paths(self):
        for name in ('..', 'a/b', 'a\\b', 'NUL', 'C:foo', 'name.', ''):
            with self.subTest(name=name), self.assertRaises(ValueError):
                install.model_path(self.qmt, name)

    def test_register_existing_and_reopen(self):
        store = setup.Instances(self.qmt.parent/'prefs')
        store.save(self.pair,self.qmt,'A')
        store.save(self.pair,self.qmt,'B')
        self.assertEqual([(q,m) for _,q,m in setup.Instances(self.qmt.parent/'prefs').rows()], [(str(self.qmt),'B')])

    def test_install_directory_isolation_and_missing_pair_recovery(self):
        base = self.pair.parent
        first = setup.Instances(base/'program-one'/'manager-data')
        second = setup.Instances(base/'program-two'/'manager-data')
        first.save(self.pair, self.qmt, 'Model')
        registered = first.rows()
        self.assertEqual(len(registered), 1)
        self.assertEqual(second.rows(), [])
        moved = self.pair.rename(base/'moved')
        self.assertEqual(first.rows(), [])
        self.pair.mkdir()
        (self.pair/'pair.json').write_text('{}')
        self.assertEqual(first.rows(), [])
        self.pair.rename(base/'replacement')
        moved.rename(self.pair)
        self.assertEqual(first.rows(), registered)

    def test_restart_retains_first_handshake_and_different_route_starts_pending(self):
        home = self.qmt.parent/'prefs'
        store = setup.Instances(home)
        self.assertIsNone(store.first_handshake('route-one'))
        self.assertEqual(store.first_handshake('route-one',1000),1000)
        self.assertEqual(setup.Instances(home).first_handshake('route-one',2000),1000)
        self.assertIsNone(store.first_handshake('route-two'))

    def test_wizard_passes_confirmed_profile_snapshot_to_pair(self):
        from types import SimpleNamespace
        profile = self.qmt.parent/'profile.json'
        approved = b'{"writes_enabled":false}'
        profile.write_bytes(b'{"writes_enabled":true}')
        def check_call(command,**kwargs):
            if '--profile' in command:
                frozen = Path(command[command.index('--profile')+1])
                self.assertEqual(frozen.read_bytes(),approved)
            return SimpleNamespace(returncode=0)
        with patch.object(setup.subprocess,'run',side_effect=check_call) as run, patch.object(setup,'verify_manifest'):
            setup.new_pair(self.qmt.parent/'new-pair',profile,profile,profile,'127.0.0.1','localhost',4400,
                           approved_profile=approved)
        self.assertEqual(run.call_count,2)

    def test_account_agent_has_writes_without_symbol_rules(self):
        config = setup.account_profile(setup.BASE_PROFILE,'test-account','simulation')
        self.assertTrue(config['writes_enabled'])
        self.assertNotIn('symbol_rules',config['trade_binding'])
        self.assertIn('PollTradeReports', config['operations'])
        self.assertIn('PlaceLimitOrder', config['operations'])
        self.assertEqual(config['trade_binding']['account_id'],config['account_binding']['account_id'])
        self.assertEqual(config['account_binding']['account_environment'],'simulation')

    def test_stock_account_preserves_environment_and_rejects_mismatch(self):
        from agent.account_currency import configured_account_currency
        from guanheng_qmt_shm_agent.trading_contract import validate_trade_binding
        for env in ('live', 'simulation'):
            profile = setup.account_profile(setup.BASE_PROFILE, 'sample', env)
            self.assertNotIn('symbol_rules', validate_trade_binding(profile['trade_binding'], allow_simulation=True))
            self.assertEqual(configured_account_currency(profile), 'CNY')
            profile['account_binding']['account_environment'] = 'simulation' if env == 'live' else 'live'
            with self.assertRaises(ValueError):
                configured_account_currency(profile)


class CapabilityTests(unittest.TestCase):
    def test_default_and_all_supported_capabilities(self):
        from manager.capabilities import MARKET, PERIODS, compose
        base = json.loads(setup.BASE_PROFILE.read_bytes())
        default = compose(base, MARKET, [], '', 'simulation')
        self.assertEqual(set(default['operations']), set(base['operations']))
        self.assertNotIn('trade_binding', default)
        for env in ('simulation', 'live'):
            full = compose(base, MARKET, PERIODS, 'sample', env)
            self.assertTrue(full['writes_enabled'])
            self.assertEqual(set(full['operations']) - set(default['operations']), {
                'PrepareHistory', 'GetAccount', 'ListPositions', 'ListOrders', 'ListFills',
                'PollTradeReports', 'PlaceLimitOrder', 'CancelOrder'})
            self.assertEqual(full['trade_binding']['account_environment'], env)
            self.assertNotIn('symbol_rules', full['trade_binding'])
            self.assertEqual(full['download_periods'], list(PERIODS))
            full['interactive_user_sid'] = 'old-session'
            query = compose(full, MARKET, [], 'sample', env)
            self.assertNotIn('interactive_user_sid', query)
            self.assertTrue(query['writes_enabled'])
            self.assertNotIn('symbol_rules', query['trade_binding'])
            self.assertIn('PlaceLimitOrder', query['operations'])
            self.assertIn('PollTradeReports', query['operations'])
            self.assertNotIn('GetAccount', compose(query, MARKET, [], '', env)['operations'])
            self.assertTrue(full['writes_enabled'])

    def test_incomplete_capabilities_rejected(self):
        from manager.capabilities import compose
        base = json.loads(setup.BASE_PROFILE.read_bytes())
        for market, periods in [(['QueryBars'], []), ([], ['1m']),
                                       (['SetSymbols'], []), (['SetSymbols', 'PollQuotes'], [])]:
            with self.subTest(market=market), self.assertRaises(ValueError):
                compose(base, market, periods, '', 'simulation')


class NetworkTests(unittest.TestCase):
    def setUp(self):
        import uuid
        from proxy.identity import credentials
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pair = Path(tmp.name).resolve()
        (self.pair/'sdk').mkdir()
        (self.pair/'sdk/api.py').write_bytes(b'# mock')
        credentials(lambda name,data:(self.pair/name).write_bytes(data), str(uuid.uuid4()))
        for name,endpoint in [('proxy','127.0.0.1:12345'),('client','localhost:12345')]:
            (self.pair/(name+'.json')).write_text(json.dumps({'endpoint':endpoint}))
        (self.pair/'pair.json').write_text(json.dumps(build_manifest(self.pair,'0'*64)))

    def test_same_pair_rebind_resign_and_stale_edit(self):
        from cryptography import x509
        from manager import network
        from proxy.manifest import verify_manifest
        start = network.settings(self.pair)
        network.save_settings(self.pair, '127.0.0.1','localhost',23456,network.revision(start))
        bound, cert = network.effective_network(self.pair,{})
        self.assertEqual((bound, cert),('127.0.0.1:23456', (self.pair/'server.pem').read_bytes()))
        current = network.settings(self.pair)
        network.save_settings(self.pair, '0.0.0.0','wt.test',34567,network.revision(current))
        bound, cert = network.effective_network(self.pair,{})
        self.assertEqual(bound,'0.0.0.0:34567')
        names = x509.load_pem_x509_certificate(cert).extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        self.assertIn('wt.test',names.get_values_for_type(x509.DNSName))
        with self.assertRaisesRegex(ValueError,'已经|已被'):
            network.save_settings(self.pair, '127.0.0.1','localhost',12345,network.revision(start))
        verify_manifest(self.pair)

    def test_remote_with_loopback_advertisement_rejected(self):
        from manager import network
        start = network.settings(self.pair)
        with self.assertRaises(ValueError):
            network.save_settings(self.pair,'0.0.0.0','127.0.0.1',12345,network.revision(start))
        self.assertEqual(start,network.settings(self.pair))
