"""验证观衡只请求 WtMonSvr 的公开读取路由，复用会话并处理过期。"""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from unittest.mock import patch
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, time_ns
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'apps/guanheng'))
from guanheng_app.native_wt_monitor import NativeWtMonitor


class MonitorTest(unittest.TestCase):
    def test_session_and_strategy_group_projection(self):
        calls, expired = [], set()
        state = dict(running=True, watched=False)

        class Monitor(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append(self.path)
                match self.path:
                    case '/mgr/login':
                        self.send_response(200)
                        self.send_header('Set-Cookie', 'session=mock')
                        self.end_headers()
                        self.wfile.write(b'{"result": 0, "userinfo": {"products": "demo,other,dormant"}}')
                        return
                    case '/mgr/startgrp' | '/mgr/stopgrp' if body.get('groupid') == 'demo':
                        state['running'] = self.path.endswith('startgrp')
                        data = {}
                    case '/mgr/qrygrp':
                        data = {'groups': [
                            dict(id='demo', running=state['running'], path='private-wt-path'),
                            dict(id='other', name='Other', running=True),
                            dict(id='dormant', running=False),
                            dict(id='private', name='Private', running=True),
                        ]}
                    case '/mgr/qrystras' if body.get('groupid') == 'demo':
                        data = {'strategies': ['mock_strategy']}
                    case '/mgr/qrymon':
                        data = {'config': {'id': 'demo'}} if state['watched'] else {}
                    case '/mgr/qrymons':
                        data = {'schedules': {}}
                    case '/mgr/qrytrds' if body.get('strategyid') == 'mock_strategy':
                        data = {'trades': [dict(code='SSE.ETF.510300', time=202404101330,
                                                direction='LONG', offset='OPEN', price=4.2, volume=100, fee=1,
                                                private='must not reach observer')]}
                    case '/mgr/qrychnls' if body.get('groupid') == 'demo':
                        data = {'channels': ['mock_channel']}
                    case _:
                        self.send_error(404)
                        return
                if self.headers.get('Cookie') != 'session=mock' or self.path in expired:
                    data = {'result': -999}
                    expired.discard(self.path)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({'result': 0, **data}).encode())

        with TemporaryDirectory() as directory, HTTPServer(('127.0.0.1', 0), Monitor) as server:
            worker = Thread(target=server.serve_forever)
            worker.start()
            try:
                path = Path(directory) / 'observer.json'
                path.write_text(json.dumps(dict(endpoint='http://127.0.0.1:'+str(server.server_port),
                    group_id='demo', loginid='observer', password='mock-only')))
                monitor = NativeWtMonitor(path)
                expected = dict(state='available', group_id='demo', running=True,
                                strategies=['mock_strategy'], channels=['mock_channel'])
                self.assertEqual(monitor.read(monotonic()+3), expected)
                self.assertEqual(monitor.read(monotonic()+3), expected)
                self.assertEqual(calls.count('/mgr/login'), 1)
                expired.add('/mgr/qrygrp')
                self.assertEqual(monitor.read(monotonic()+3), expected)
                self.assertEqual(calls.count('/mgr/login'), 2)
                expired.add('/mgr/qrymons')
                self.assertEqual(monitor.read(monotonic()+3, include_portfolios=True)['portfolios'][-1]['running'], None)
                self.assertEqual(calls.count('/mgr/qrymons'), 2)
                self.assertEqual(calls.count('/mgr/login'), 3)
                state['running'] = False
                self.assertIsNone(monitor.read(monotonic()+3)['running'])
                state['watched'] = True
                self.assertFalse(monitor.read(monotonic()+3)['running'])

                from fastapi.testclient import TestClient
                from guanheng_app.app import create_app
                with patch.dict('os.environ', {'GUANHENG_NATIVE_WT_MONITOR_CONFIG': str(path),
                                              'GUANHENG_ACCOUNT_SOURCE': 'qmt_proxy',
                                              'GUANHENG_QMT_ACCOUNT_SNAPSHOT_FILE': str(Path(directory) / 'account.json')}):
                    timestamp = time_ns() // 1_000_000
                    groups = {kind: dict(received_ms=timestamp, trading_day='2024-04-10', rows=[])
                              for kind in ('account', 'position', 'order', 'deal')}
                    groups['account']['rows'].append(dict(identity={}, fields={'available': '700.00'}))
                    groups['position']['rows'].append(dict(
                        identity={'m_strInstrumentID': '510300', 'm_strExchangeID': 'SH'},
                        fields={'quantity': 100}))
                    (Path(directory) / 'account.json').write_text(json.dumps(dict(
                        schema='guanheng.qmt-proxy-account.v1', scope='5' * 32, environment='simulation',
                        revision=1, published_ms=timestamp, groups=groups)))
                    with TestClient(create_app(), base_url='http://localhost', client=('127.0.0.1',50124),
                                    headers={'origin':'http://localhost'}) as client:
                        route = '/v1/ui/native-wt/monitor'
                        params = dict(scope='strategy', panel='trades')
                        response = client.get(route, params=params)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json()['rows'][0]['volume'], 100)
                        self.assertEqual(response.json()['member'], 'mock_strategy')
                        self.assertNotIn('private', response.text)
                        self.assertEqual(client.get(route, params=dict(params, member='all')).json()['state'], 'member_missing')
                        self.assertEqual(client.get(route, params=dict(params, group_id='private')).json()['state'], 'missing')
                        self.assertEqual(client.get(route, params=dict(params, panel='startgrp')).status_code, 422)
                        control = '/v1/ui/strategy-control'
                        start = dict(group_id='demo',action='start')
                        self.assertFalse(client.get(control).json()['enabled'])
                        self.assertEqual(client.post(control,json=start).status_code,422)
                        path.write_text(json.dumps(dict(json.loads(path.read_bytes()), allow_group_control=True)))
                        self.assertTrue(client.get(control).json()['enabled'])
                        self.assertEqual(client.post(control,json=dict(start,group_id='another')).status_code,422)
                        self.assertEqual(client.post(control,json=start,headers={'origin':'http://elsewhere'}).status_code,422)
                        self.assertEqual(calls.count('/mgr/startgrp'),0)
                        self.assertEqual(calls.count('/mgr/stopgrp'),0)
                        ops = client.get('/v1/ui/operations/status').json()
                        self.assertEqual(ops['native_wt_monitor']['portfolios'], [
                            dict(id='demo', name='demo', running=False),
                            dict(id='other', name='Other', running=True),
                            dict(id='dormant', name='dormant', running=None),
                        ])
                        self.assertNotIn('private', str(ops['native_wt_monitor']))
                        features = client.get('/v1/ui/capabilities').json()['features']
                        self.assertTrue(features['account']['available'])
                        self.assertTrue(features['execution']['available'])
                        self.assertIsNone(features['execution']['reason'])
                        overview = client.get('/v1/ui/account/overview').json()
                        self.assertEqual(overview['status'], 'complete')
                        self.assertEqual(overview['groups']['account']['rows'][0]['fields']['available']['value'], '700.00')
                        self.assertEqual(overview['groups']['position']['rows'][0]['fields']['quantity']['value'], 100)
                        catalog = client.get('/v1/ui/strategy-catalog').json()
                        self.assertTrue({'mock_strategy', 'dual_thrust_etf', 'hft_if', 'resonance_v1'}
                                        <= {row['strategy_id'] for row in catalog['strategies']})
                        self.assertEqual(next(row['strategy_version'] for row in catalog['strategies']
                                              if row['strategy_id'] == 'resonance_v1'), 'resonance-regime-v1')
                        response = client.get('/v1/ui/native-wt/strategy-trades', params={'strategy_id': 'mock_strategy'})
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json()['trades'][0]['volume'], 100)
                        self.assertNotIn('private', response.json()['trades'][0])
                        self.assertEqual(client.get('/v1/ui/native-wt/strategy-trades',
                                                    params={'strategy_id': 'another'}).status_code, 404)
            finally:
                server.shutdown()
                worker.join()
