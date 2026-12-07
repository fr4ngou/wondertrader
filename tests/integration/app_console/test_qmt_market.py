"""实际观衡 HTTP 路由经过 mTLS Proxy 到模拟 QMT Agent，无需 WT 进程。"""
from datetime import datetime
from pathlib import Path
import sys

from fastapi.testclient import TestClient

from guanheng_app import qmt_market
from guanheng_app.app import create_app
from guanheng_app.settings import ConsoleSettings

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'qmt_cpp_adapters'))
from mock_qmt import test_contract as qmt_fixture


def test_observer_reads_qmt_with_no_strategy_and_blocks_unconfigured_symbols():
    qmt = qmt_fixture.MockQmt('test_history_and_reference')
    try:
        qmt.setUp()
        with TestClient(create_app(ConsoleSettings(
            qmt_market_pair_dir=str(qmt.work), qmt_market_client_config=str(qmt.work/'client.json'),
            wondertrader_market_timeout_seconds=3,
        ))) as browser:
            capabilities = browser.get('/v1/ui/capabilities').json()['features']
            assert capabilities['minute_chart']['available']
            assert capabilities['minute_chart']['source'] == 'qmt_proxy'
            assert capabilities['minute_chart']['periods'] == ['1m', '5m', '1d', '1w', '1mo']
            quote = browser.get('/v1/ui/market/quote/510300.SH').json()['quote']
            assert quote['source'] == 'qmt_proxy'
            assert quote['last_price'] == 2.1 and quote['bid_price_1'] == 2
            assert quote['stale'] and quote['freshness_state'] == 'expired'
            assert quote['captured_at'] == '2024-01-04T01:30:00+00:00'
            for period in ('1m', '5m', '1d', '1w', '1mo'):
                result = browser.get('/v1/ui/market/chart/510300.SH', params={
                    'period': period, 'before': '2024-01-05T15:00:00+08:00', 'limit': 3,
                })
                assert result.status_code == 200
                chart = result.json()
                assert chart['data_available'], (period, chart['missing_reason'])
                assert chart['source_kind'] == 'qmt_proxy'
                assert chart['source_period'] == (period if period in ('1m', '5m') else '1d')
                assert chart['native_source']['volume_unit'] == 'share'
                assert chart['native_source']['transport'] == 'qmt_proxy'
                assert chart['candles'][0]['close'] == 2.1
            bounds = browser.get('/v1/ui/market/chart/510300.SH', params={
                'period': '1d', 'limit': 1, 'archive_bounds': True,
            }).json()
            assert bounds['archive_window']['from_at'] < bounds['archive_window']['to_at']
            assert len(bounds['candles']) == 1
            status = browser.get('/v1/ui/operations/status').json()['query']
            assert status['source'] == 'QMT' and status['state'] == 'responding'
            bj = browser.get('/v1/ui/market/chart/920001.BJ').json()
            assert not bj['data_available'] and '沪深' in bj['missing_reason']
            qmt.term.missing = True
            reply = browser.get('/v1/ui/market/chart/510300.SH', params={
                'period': '1d', 'before': '2024-01-05T15:00:00+08:00',
            }).json()
            assert not reply['data_available'] and '暂无' in reply['missing_reason']
        assert not qmt.term.placed and not qmt.term.downloads and not qmt.term.handles
    finally:
        qmt.doCleanups()


def test_bad_market_configuration_degrades_only_market_routes(tmp_path):
    with TestClient(create_app(ConsoleSettings(qmt_market_pair_dir=str(tmp_path)))) as browser:
        assert browser.get('/health').status_code == 200
        chart = browser.get('/v1/ui/market/chart/510300.SH').json()
        assert chart['source_kind'] == 'qmt_proxy' and not chart['data_available']
        assert browser.get('/v1/ui/market/quote/510300.SH').status_code == 503
        status = browser.get('/v1/ui/operations/status').json()['query']
        assert status['state'] == 'unavailable'


def test_history_keeps_previous_sessions_if_agent_calendar_excludes_today(monkeypatch):
    now = datetime.fromisoformat('2024-01-05T12:00:00+08:00')
    monkeypatch.setattr(qmt_market, 'utc_now', lambda: now)
    qmt = qmt_fixture.MockQmt('test_history_and_reference')
    try:
        qmt.setUp()
        original = qmt.term.get_trading_calendar
        requested_ends = []

        def calendar(market, start, end):
            requested_ends.append(int(end))
            if int(end) >= 20240105:
                raise qmt.channel.namespace['SourceFault']('FAILED_PRECONDITION')
            return original(market, start, end)

        qmt.term.get_trading_calendar = calendar
        with TestClient(create_app(ConsoleSettings(
            qmt_market_pair_dir=str(qmt.work), qmt_market_client_config=str(qmt.work/'client.json'),
            wondertrader_market_timeout_seconds=3,
        ))) as browser:
            for period in ('1d', '1m'):
                output = browser.get('/v1/ui/market/chart/510300.SH', params={'period': period}).json()
                assert output['data_available'], output['missing_reason']
                assert output['native_source']['coverage'] == 'Partial'
                assert all(datetime.fromisoformat(row['occurred_at']) < now.replace(hour=0)
                           for row in output['candles'])
        assert requested_ends == [20240105, 20240104, 20240105, 20240104]
        assert not qmt.term.downloads
    finally:
        qmt.doCleanups()
