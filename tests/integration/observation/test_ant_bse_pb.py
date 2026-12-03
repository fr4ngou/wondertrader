"""备用 PB 路径覆盖逐股缺口、闭市日、原值复用与凭证边界。"""

import json
from datetime import datetime, timezone
from time import monotonic

import httpx
import pytest

from guanheng_app.observation import ant_bse_pb, collection
from guanheng_app.observation.runtime import build_legacy_reader as build_reader
from guanheng_app.observation.source_fetch import CollectionBudget, Fetcher, SourceFailure
from guanheng_app.observation.storage import ContentStore

DAY = '2024-12-27'
OLD = '920185.BJ'
NEW = '920799.BJ'
KEY = 'fixture-credential'
SOURCE = dict(id=ant_bse_pb.SOURCE_ID, kind=ant_bse_pb.KIND, url=ant_bse_pb.URL,
              symbols=[OLD, NEW], date_policy='cn-closed-day', history_from=DAY,
              overlap_days=3, tables=[ant_bse_pb.TABLE])


def response(rows):
    return dict(status='SUCCESS', results=[dict(url=ant_bse_pb.ENDPOINT,
        meta=dict(fields=['pb_lf', 'symbol', 'trading_day', 'pb_mrq']), data=rows)])


def test_collect_fills_missing_fields_without_overwriting_published_values(tmp_path, monkeypatch):
    monkeypatch.setenv('FINANCIAL_DATA_API_KEY', KEY)
    calls = []

    def handle(request):
        assert request.headers['X-API-Key'] == KEY
        assert KEY.encode() not in request.content
        params = json.loads(request.content)['requests'][0]['params']
        calls.append(params['symbols'])
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(
            response([[4, NEW, DAY + ' 00:00:00', 3]])).encode()))

    client = httpx.Client(transport=httpx.MockTransport(handle))
    fetch = Fetcher(ContentStore(tmp_path), ['dfdatamcpnexus-prod.antgroup-inc.cn'],
                    budget=CollectionBudget(monotonic()+5), client=client)
    try:
        prior = [dict(date=DAY,securities=[dict(symbol=OLD,pb_mrq=1,pb_lf=2),
                                          dict(symbol=NEW,pb_mrq=5,pb_lf=None)])]
        rows, missing = ant_bse_pb.collect(fetch, SOURCE, [DAY], prior)
        assert missing == 0 and calls == [[NEW]]
        assert rows == [dict(date=DAY,securities=[prior[0]['securities'][0],dict(symbol=NEW,pb_mrq=5,pb_lf=4)])]
        assert KEY not in json.dumps(fetch.records)
        assert ant_bse_pb.collect(fetch, SOURCE, [DAY], rows) == ([], 0)
        with pytest.raises(SourceFailure, match='ant_pb_credentials_invalid'):
            fetch.post_private_query('https://other.example/query', {}, ant_api_key=KEY)
        assert calls == [[NEW]]
    finally:
        fetch.close()


@pytest.mark.parametrize('symbol,day', [(NEW,'2024-12-26'),('600519.SH',DAY)])
def test_rejects_wrong_date_or_security(symbol, day):
    body = json.dumps(response([[2, symbol, day + ' 00:00:00', 1]]))
    with pytest.raises(SourceFailure, match='ant_pb_response_invalid'):
        ant_bse_pb._parse(body, DAY, {NEW})


def test_refresh_does_not_request_nontrading_days_and_records_missing_coverage(tmp_path, monkeypatch):
    reader = build_reader(tmp_path)
    reader.repository.initialize()
    manifest = dict(schema_version='market-observation/1',published_at=datetime.now(timezone.utc).isoformat(),
                    boards=[],preferences=dict(default_board='',default_datasets={}),datasets={},assets={})
    reader.repository.publish(manifest, None)
    monkeypatch.setenv('FINANCIAL_DATA_API_KEY', KEY)
    calendar = dict(coverage_start=DAY)
    config = dict(timeout_seconds=1,allowed_hosts=[],max_days_per_batch=7,
        models=dict(calendars=dict(cn=calendar)),sources=[SOURCE],
        budget=dict(seconds=60,max_requests=4,max_bytes=10000,response_bytes=10000))
    monkeypatch.setattr(collection, 'official_calendar', lambda *a, **k: ([
        dict(date=DAY,is_open=True),dict(date='2024-12-28',is_open=False),
        dict(date='2024-12-29',is_open=False),dict(date='2024-12-30',is_open=True)], {}))
    calls = []

    class TestFetcher:
        def __init__(self, _objects, _hosts, *, timeout, budget):
            self.budget, self.records = budget, []

        def post_private_query(self, _url, _payload, *, observation_date, ant_api_key):
            assert ant_api_key == KEY
            calls.append(observation_date)
            return json.dumps(response([[4, NEW, observation_date + ' 00:00:00', 3]]))

        def close(self):
            pass

    result = collection.refresh(reader, config, as_of='2024-12-30',deadline=monotonic()+60,
                                now=datetime.fromisoformat('2024-12-30T17:40:00+08:00'),
                                fetcher_factory=TestFetcher)
    assert calls == [DAY, '2024-12-30']
    assert result['sources'][0]['error_code'] == 'ant_pb_history_incomplete', result
    assert result['sources'][0]['status'] == 'partial'
    _, current = reader.snapshot()
    assert current['datasets'] == manifest['datasets']
    rows = reader.rows(current['source_tables'][ant_bse_pb.TABLE])
    assert [row['date'] for row in rows] == calls
    assert all(row['securities'] == [dict(symbol=NEW,pb_mrq=3,pb_lf=4)] for row in rows)
