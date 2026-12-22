"""回归测试：市场观察 8 项采集修复。"""

from datetime import datetime
from decimal import Decimal
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import httpx
import pytest

from guanheng_app.observation import ant_bse_pb, institution_reports, sgx_reports
from guanheng_app.observation.simple_http import DEFAULT_USER_AGENT, SimpleHttpClient
from guanheng_app.observation.source_errors import SourceFailure
from guanheng_app.observation.tasks import (
    ant_backup,
    ashare_daily,
    common,
    eastmoney_disclosures,
    etf_and_cap,
    institutional,
    periodic_reports,
    stock_pool,
)


def _dummy_config(**overrides):
    defaults = dict(
        request_timeout_sec=5.0,
        start_date='2026-12-18',
        end_date='2026-12-21',
        overlap_days=7,
    )
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _fake_store(tables=None):
    tables = tables or {}

    class _Table:
        def __init__(self, rows):
            self._rows = rows

        def to_pylist(self):
            return [dict(r) for r in self._rows]

    class _Store:
        def read_table(self, identity):
            if identity not in tables:
                raise FileNotFoundError(identity)
            return _Table(tables[identity])

    return _Store()


def test_default_ssl_context_and_user_agent():
    seen_headers = {}

    def handler(request):
        seen_headers.update(dict(request.headers))
        return httpx.Response(200, json={'ok': True})

    captured = {}
    orig_client = httpx.Client

    def spy_client(*args, **kwargs):
        captured.update(kwargs)
        return orig_client(*args, **kwargs)

    with patch('guanheng_app.observation.simple_http.httpx.Client', side_effect=spy_client):
        with SimpleHttpClient(5.0, user_agent=DEFAULT_USER_AGENT) as client:
            assert client is not None
    assert 'verify' in captured
    assert 'Chrome/' in DEFAULT_USER_AGENT

    store = _fake_store()
    cfg = _dummy_config()
    orig_http = common.SimpleHttpClient
    used_ua = []

    def spy_http(timeout, *, user_agent=None, **kw):
        used_ua.append(user_agent)
        return orig_http(timeout, user_agent=user_agent, transport=httpx.MockTransport(handler))

    with patch.object(common, 'SimpleHttpClient', side_effect=spy_http):
        spec = common.task(store, cfg, 'ua.test', 'ua test', ('m1',), lambda http: ({'m1': [{'date': '2026-12-18', 'v': 1}]}, []))
        res = spec.run_fn()
    assert used_ua == [DEFAULT_USER_AGENT]
    assert 'm1' in res.datasets


def test_bse_pool_ant_fallback_on_403(monkeypatch):
    monkeypatch.setenv('FINANCIAL_DATA_API_KEY', 'test-key-placeholder')

    def failing_get(url, **kw):
        req = httpx.Request('GET', url)
        resp = httpx.Response(403, request=req)
        raise httpx.HTTPStatusError('403', request=req, response=resp)

    def ant_post(url, **kw):
        assert 'common_query' in url
        assert kw['headers']['X-API-Key'] == 'test-key-placeholder'
        return json.dumps({
            'status': 'SUCCESS',
            'results': [{
                'meta': {'fields': ['symbol', 'listed_status']},
                'data': [
                    ['920000.BJ', '2020-12-23 00:00:00'],
                    ['830799.BJ', '2021-11-15'],
                    ['INVALID.NQ', '2021-01-01'],
                    ['920001.BJ', 'bad-date'],
                ],
            }],
        })

    fake_http = SimpleNamespace(get_bytes=failing_get, post_text=ant_post)
    pool = stock_pool.bse_pool(fake_http)
    assert pool == {
        'bj.920000': ('2020-12-23', ''),
        'bj.830799': ('2021-11-15', ''),
    }


def test_annual_spec_filters_non_sh_sz_bj_codes():
    store = _fake_store({'source.cn_official_calendar': []})
    cfg = _dummy_config(start_date='2026-04-01', end_date='2026-12-21')
    records = [
        {
            'SECUCODE': '400001.NQ', 'SECURITY_CODE': '400001', 'ORG_CODE': 'O0',
            'REPORT_DATE': '2025-12-31 00:00:00', 'NOTICE_DATE': '2025-04-01 00:00:00',
            'UPDATE_DATE': '2025-04-01 00:00:00', 'CURRENCY': 'RMB', 'EPSJB': 0.1,
            'ROEJQ': 1.0, 'SECURITY_TYPE_CODE': '058001005', 'TOTALOPERATEREVE': 100.0,
        },
        {
            'SECUCODE': '600000.SH', 'SECURITY_CODE': '600000', 'ORG_CODE': 'O1',
            'REPORT_DATE': '2025-12-31 00:00:00', 'NOTICE_DATE': '2026-04-01 00:00:00',
            'UPDATE_DATE': '2026-04-01 00:00:00', 'CURRENCY': 'CNY', 'EPSJB': 1.5,
            'ROEJQ': 10.0, 'SECURITY_TYPE_CODE': '058001001', 'TOTALOPERATEREVE': 1000.0,
        },
    ]

    with (
        patch.object(eastmoney_disclosures, 'shsz_pool', return_value={'sh.600000': ('1999-11-10', '')}),
        patch.object(eastmoney_disclosures, 'bse_pool', return_value={}),
        patch.object(eastmoney_disclosures, 'report_rows', side_effect=lambda http, report, first, last, **kw: records if first == '2025-12-31' else []),
        patch.object(common, 'SimpleHttpClient', return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)),
    ):
        spec = eastmoney_disclosures.annual_spec(store, cfg)
        res = spec.run_fn()

    assert 'earnings.eps.shsz' in res.datasets
    assert res.datasets['earnings.eps.shsz'][-1]['mean'] == pytest.approx(1.5)


def test_insurance_rows_stops_cleanly_on_page_404():
    calls = []

    def fake_get_json(url):
        calls.append(url)
        if 'pageIndex=1,' in url:
            return {'data': {'total': 100, 'rows': [{'docTitle': '无关公告', 'publishDate': '2026-06-01', 'docId': '1'}]}}
        if 'pageIndex=2,' in url:
            req = httpx.Request('GET', url)
            raise httpx.HTTPStatusError('404', request=req, response=httpx.Response(404, request=req))
        raise AssertionError(url)

    http = SimpleNamespace(get_json=fake_get_json)
    collection, errors = institutional.insurance_rows(http, '2026-01-01', '2026-12-21')
    assert collection == {'holdings_life': [], 'holdings_property': []}
    assert errors == []
    assert len(calls) == 2


def test_pdf_text_skips_missing_contents_and_broker_falls_back_to_plain():
    class _Page:
        def __init__(self, has_contents, text=''):
            self._has = has_contents
            self._text = text

        def __contains__(self, key):
            return key == '/Contents' and self._has

        def extract_text(self, extraction_mode=None):
            return f'{extraction_mode}:{self._text}'

    class _Reader:
        def __init__(self, stream):
            self.pages = [_Page(False), _Page(True, 'ok')]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    with patch('pypdf.PdfReader', _Reader):
        assert institutional.pdf_text(b'%PDF', layout=True) == ['', 'layout:ok']
        assert institutional.pdf_text(b'%PDF', layout=False) == ['', 'None:ok']

    modes = []

    def fake_pdf_text(raw, *, layout=True):
        modes.append(layout)
        return ['layout' if layout else 'plain']

    def fake_citic(pages, year, published, *, annual=False):
        if pages == ['layout']:
            raise SourceFailure('citic_table_period_or_columns')
        return [{'date': f'{year}-06-30', 'available_at': published}]

    def fake_post_json(url, data):
        if 'topSearch' in url:
            return [{'code': '600030', 'orgId': 'org1'}]
        return {
            'hasMore': False,
            'announcements': [{
                'secCode': '600030',
                'orgId': 'org1',
                'announcementTitle': '中信证券股份有限公司2026年半年度报告',
                'adjunctUrl': 'finalpage/2026-08-21/1225486473.PDF',
            }],
        }

    http = SimpleNamespace(post_json=fake_post_json, get_bytes=lambda url: b'%PDF')
    with (
        patch.object(institutional, 'pdf_text', side_effect=fake_pdf_text),
        patch.object(institutional.reports, 'citic_text', side_effect=fake_citic),
    ):
        data, errors = institutional.broker_rows(http, '2026-01-01', '2026-12-21')

    assert modes == [True, False]
    assert errors == []
    assert data['holdings_broker'] == [{'date': '2026-06-30', 'available_at': '2026-08-21'}]


def test_sgx_reports_accepts_short_titles_and_ftse_prefix():
    assert sgx_reports.report_period('Feb 2017\t') == '2017-02-28'
    assert sgx_reports.report_period('Sept 2020') == '2020-09-30'
    assert sgx_reports.report_period('August 2026') == '2026-08-31'

    sample_text = '\n'.join([
        'SGX Monthly Market Statistics August 2026',
        'Equity Index Futures Volume',
        'FY2026 Q3 Jul 2026 Aug 2026 YoY%',
        'FTSE China A50 Index Futures 30,700,860 12,929,245 8,660,550 -17%',
    ])
    assert sgx_reports.table_value(sample_text, sgx_reports.TABLES['volume'], 'August 2026') == 8660550
    assert sgx_reports.table_value(sample_text, sgx_reports.TABLES['volume'], 'Aug 2026\t') == 8660550


def test_legu_pb_spec_uses_md5_token_when_env_missing(monkeypatch):
    monkeypatch.delenv('LEGULEGU_REQUEST_TOKEN', raising=False)
    store = _fake_store({'source.cn_official_calendar': []})
    cfg = _dummy_config(start_date='2026-12-18', end_date='2026-12-21')
    captured = {}

    class _FakeHttp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_text(self, url):
            return '<meta name="_csrf" content="csrf-abc">'

        def get_json(self, url, params=None, headers=None):
            captured['params'] = params
            captured['headers'] = headers
            return {'data': [{'date': '2026-12-18', 'equalWeightAveragePB': 2.5, 'middlePB': 2.1, 'close': 3900.0}]}

    expected_token = hashlib.md5(datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d').encode('ascii')).hexdigest()
    with patch.object(common, 'SimpleHttpClient', return_value=_FakeHttp()):
        spec = periodic_reports.legu_pb_spec(store, cfg)
        res = spec.run_fn()

    assert captured['params']['token'] == expected_token
    assert captured['headers']['X-CSRF-Token'] == 'csrf-abc'
    assert res.error_summary is None
    assert len(res.datasets['pb_all']) == 1


def test_cap_spec_uses_https_and_reuses_cached_caps():
    assert etf_and_cap.SZSE.startswith('https://')
    store = _fake_store({
        'source.cn_official_calendar': [],
        'etf_flow.510300': [{'date': '2026-12-18', 'shares': 100_000_000.0}],
        'csi300_etf_cap.ratio': [{
            'date': '2026-12-18',
            'index_close': 3990.0,
            'etf_cap': 5800.0,
            'index_free_float_cap': 233011.0,
            'ratio': 2.49,
        }],
    })
    cfg = _dummy_config(start_date='2026-12-18', end_date='2026-12-18')
    fetched_days = []

    def fake_inputs(http, symbols, days, errors, *, known_shares=None):
        prices = {s: {'2026-12-18': 4.0} for s in symbols}
        shares = {s: (dict(known_shares.get(s, {})) if known_shares and s == 'SSE.510300' else ({} if s == 'SSE.510300' else {'2026-12-18': Decimal('100000000')})) for s in symbols}
        return prices, shares

    with (
        patch.object(etf_and_cap, 'inputs', side_effect=fake_inputs),
        patch.object(etf_and_cap, 'closes', return_value={'2026-12-18': 3990.0}),
        patch.object(etf_and_cap, 'free_float_cap', side_effect=lambda http, day: fetched_days.append(day)),
        patch.object(common, 'SimpleHttpClient', return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)),
    ):
        spec = etf_and_cap.cap_spec(store, cfg)
        res = spec.run_fn()

    assert spec.timeout_sec == 300
    assert fetched_days == []
    assert res.error_summary is None
    assert len(res.datasets['csi300_etf_cap.ratio']) == 1


def test_ant_bse_pb_parse_accepts_multiple_groups_and_rejects_duplicates():
    body = json.dumps({
        'status': 'SUCCESS',
        'results': [
            {
                'url': ant_bse_pb.ENDPOINT,
                'meta': {'fields': ['symbol', 'trading_day', 'pb_mrq', 'pb_lf']},
                'data': [['920000.BJ', '2026-12-21 00:00:00', 1.8, 1.7]],
            },
            {
                'url': ant_bse_pb.ENDPOINT,
                'meta': {'fields': ['symbol', 'trading_day', 'pb_mrq', 'pb_lf']},
                'data': [['920001.BJ', '2026-12-21 00:00:00', 2.4, None]],
            },
        ],
    })
    parsed = ant_bse_pb._parse(body, '2026-12-21', {'920000.BJ', '920001.BJ'})
    assert parsed == {
        '920000.BJ': {'symbol': '920000.BJ', 'pb_mrq': 1.8, 'pb_lf': 1.7},
        '920001.BJ': {'symbol': '920001.BJ', 'pb_mrq': 2.4, 'pb_lf': None},
    }

    dup_body = json.dumps({
        'status': 'SUCCESS',
        'results': [
            {
                'url': ant_bse_pb.ENDPOINT,
                'meta': {'fields': ['symbol', 'trading_day', 'pb_mrq', 'pb_lf']},
                'data': [['920000.BJ', '2026-12-21 00:00:00', 1.8, 1.7]],
            },
            {
                'url': ant_bse_pb.ENDPOINT,
                'meta': {'fields': ['symbol', 'trading_day', 'pb_mrq', 'pb_lf']},
                'data': [['920000.BJ', '2026-12-21 00:00:00', 1.8, 1.7]],
            },
        ],
    })
    with pytest.raises(SourceFailure):
        ant_bse_pb._parse(dup_body, '2026-12-21', {'920000.BJ'})

    empty_body = json.dumps({'status': 'SUCCESS', 'results': []})
    with pytest.raises(SourceFailure):
        ant_bse_pb._parse(empty_body, '2026-12-21', {'920000.BJ'})


def test_ant_bse_pool_excludes_delisted_and_unlisted(monkeypatch):
    monkeypatch.setenv('FINANCIAL_DATA_API_KEY', 'test-key-placeholder')

    def ant_post(url, **kw):
        return json.dumps({
            'status': 'SUCCESS',
            'results': [{
                'meta': {'fields': ['symbol', 'listed_status', 'trading_state']},
                'data': [
                    ['920000.BJ', '2020-12-23', '正常交易'],
                    ['920097.BJ', '2026-12-18', '上市首日'],
                    ['920305.BJ', '2021-11-15', '退市'],
                    ['920680.BJ', '2021-11-15', '退市'],
                    ['920316.BJ', '2026-12-25', '未上市'],
                ],
            }],
        })

    fake_http = SimpleNamespace(post_text=ant_post)
    assert stock_pool._ant_bse_pool(fake_http) == {
        'bj.920000': ('2020-12-23', ''),
        'bj.920097': ('2026-12-18', ''),
    }


def test_wealth_text_semi_annual_and_layout_fallback():
    pages = [
        '中国银行业理财市场半年报告（2026年上）',
        '截至2026年6月末，理财产品投资资产合计36.00万亿元。',
        '目录：图4：理财产品资产配置情况……12',
        '投向债券类、非标准化债权类2资产、权益类资产余额分别为18.06万亿元、1.82万亿元、0.67万亿元，'
        '分别占总投资资产的50.17%、5.06%、1.86%。',
        '图4：理财产品资产配置情况 债券,41.6% 同业存单,8.6% 现金及银行存款,25.0%',
    ]
    row = institution_reports.wealth_text(pages, '2026-06-30', '2026-07-28')
    assert row['date'] == '2026-06-30'
    assert row['direct_pct'] == pytest.approx(41.6)
    assert row['cd_pct'] == pytest.approx(8.6)
    assert row['broad_pct'] == pytest.approx(50.2)
    assert row['broad_status'] == 'rounded_components_sum'
    assert row['available_at'] == '2026-07-28'

    bad_pages = [
        *pages[:-1],
        '图4：理财产品资产配置情况 债券,40.0% 同业存单,8.6% 现金及银行存款,25.0%',
    ]
    with pytest.raises(SourceFailure):
        institution_reports.wealth_text(bad_pages, '2026-06-30', '2026-07-28')

    modes = []
    dir_html = (
        '<a href="detail.html">中国银行业理财市场半年报告（2026年上）</a>'.encode('utf-8')
    )
    detail_html = (
        b'<html>2026-07-28<div data-recurl="report.pdf"></div></html>'
    )

    def fake_get_bytes(url):
        if url.endswith('report.pdf'):
            return b'%PDF'
        if url.endswith('detail.html'):
            return detail_html
        return dir_html

    def fake_pdf_text(raw, *, layout=True):
        modes.append(layout)
        return ['layout interleaved'] if layout else pages

    http = SimpleNamespace(get_bytes=fake_get_bytes)
    with patch.object(institutional, 'pdf_text', side_effect=fake_pdf_text):
        data, errors = institutional.wealth_rows(http, '2026-01-01', '2026-12-21')
    assert modes == [True, False]
    assert errors == []
    assert data['holdings_wealth'] == [row]


def test_ant_bse_history_computes_turn_and_suspension(monkeypatch):
    monkeypatch.setenv('FINANCIAL_DATA_API_KEY', 'test-key-placeholder')

    def fake_post_text(url, **kw):
        reqs = kw['json']['requests']
        results = []
        for req in reqs:
            if req['url'] == '/api/v1/stock/daily-valuation-indicators':
                results.append({
                    'url': req['url'],
                    'meta': {'fields': ['symbol', 'trading_day', 'ab_float_market_cap']},
                    'data': [['920000.BJ', '2026-12-21 00:00:00', 500_000_000.0]],
                })
            elif req['url'] == '/api/v1/quote/kline-batch':
                results.append({
                    'url': req['url'],
                    'meta': {'fields': ['symbol', 'date', 'close', 'previous_close', 'volume', 'amount']},
                    'data': [
                        ['920000.BJ', '2026-12-21 00:00:00', 10.0, 9.8, 100000, 5_000_000.0],
                        ['920001.BJ', '2026-12-21 00:00:00', 5.0, 5.0, 0, 0.0],
                    ],
                })
        return json.dumps({'status': 'SUCCESS', 'results': results})

    fake_http = SimpleNamespace(post_text=fake_post_text)
    out = stock_pool.ant_bse_history(fake_http, ['bj.920000', 'bj.920001'], '2026-12-21', '2026-12-21')
    assert out['2026-12-21']['bj.920000']['tradestatus'] == '1'
    assert out['2026-12-21']['bj.920000']['turn'] == pytest.approx(1.0)
    assert out['2026-12-21']['bj.920001']['tradestatus'] == '0'
    assert out['2026-12-21']['bj.920001']['amount'] == pytest.approx(0.0)
    assert out['2026-12-21']['bj.920001']['turn'] == pytest.approx(0.0)


def test_ensure_cached_days_deduplicates_concurrent_day_fetches():
    import tempfile
    from threading import Barrier, Thread

    with tempfile.TemporaryDirectory() as tmp:
        store = SimpleNamespace(root=tmp, _read_only=False)
        cfg = _dummy_config()
        calls = []
        gate = Barrier(2)

        def fake_fetch(day, timeout):
            calls.append(day)
            return [{'date': day, 'code': 'sh.600000', 'close': 10.0, 'preclose': 9.9, 'volume': 100, 'amount': 1000.0, 'turn': 0.1, 'tradestatus': '1'}]

        results = []

        def worker():
            gate.wait()
            _, _, ready = ashare_daily._ensure_cached_days(None, cfg, store, ['2026-12-21'], require_bse=False, errors=[])
            results.append(ready['2026-12-21'])

        with (
            patch.object(ashare_daily, '_load_pools', return_value=({'sh.600000': ('1999-11-10', '')}, {}, {})),
            patch.object(ashare_daily, '_fetch_one_day', side_effect=fake_fetch),
        ):
            t1 = Thread(target=worker)
            t2 = Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

    assert calls == ['2026-12-21']
    assert len(results) == 2
    assert len(results[0]) == 1 and results[0][0]['code'] == 'sh.600000'
    assert len(results[1]) == 1 and results[1][0]['code'] == 'sh.600000'


def test_pb_backup_spec_stays_ok_when_all_days_already_complete(monkeypatch):
    monkeypatch.setenv('FINANCIAL_DATA_API_KEY', 'test-key-placeholder')
    saved_rows = [{
        'date': '2026-12-21',
        'securities': [{'symbol': '920000.BJ', 'pb_mrq': 1.8, 'pb_lf': 1.7}],
    }]
    store = _fake_store({
        'source.cn_official_calendar': [],
        ant_bse_pb.TABLE: saved_rows,
    })
    cfg = _dummy_config(start_date='2026-12-21', end_date='2026-12-21')
    with (
        patch.object(ant_backup, 'bse_pool', return_value={'bj.920000': ('2020-12-23', '')}),
        patch.object(ant_backup, 'ant_request', side_effect=AssertionError('should not fetch')),
        patch.object(common, 'SimpleHttpClient', return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)),
    ):
        spec = ant_backup.pb_backup_spec(store, cfg)
        res = spec.run_fn()

    assert res.error_summary is None
    assert res.datasets[ant_bse_pb.TABLE] == saved_rows


def test_legu_pb_spec_retains_full_history_when_start_date_none(monkeypatch):
    monkeypatch.delenv('LEGULEGU_REQUEST_TOKEN', raising=False)
    store = _fake_store({'source.cn_official_calendar': []})
    cfg = _dummy_config(start_date=None, end_date='2026-12-21', overlap_days=7)

    class _FakeHttp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_text(self, url):
            return '<meta name="_csrf" content="csrf-123">'

        def get_json(self, url, params=None, headers=None):
            return {'data': [
                {'date': '2022-01-31', 'equalWeightAveragePB': 3.1, 'middlePB': 2.6, 'close': 3300.0},
                {'date': '2026-12-21', 'equalWeightAveragePB': 3.4, 'middlePB': 2.35, 'close': 3613.0},
            ]}

    with patch.object(common, 'SimpleHttpClient', return_value=_FakeHttp()):
        spec = periodic_reports.legu_pb_spec(store, cfg)
        res = spec.run_fn()

    assert res.error_summary is None
    assert [r['date'] for r in res.datasets['pb_all']] == ['2022-01-31', '2026-12-21']


def test_legu_gdp_spec_combines_history_api_with_page_snapshot(monkeypatch):
    monkeypatch.delenv('LEGULEGU_REQUEST_TOKEN', raising=False)
    store = _fake_store({'source.cn_official_calendar': []})
    cfg = _dummy_config(start_date='2022-01-01', end_date='2026-12-21')
    snap_row = {
        'date': '2026-12-21',
        'ratio': 0.8231,
        'marketcap_trillion': 115.4,
        'gdp_trillion': 140.19,
        'gdp_year': 2025,
        'available_at': None,
    }

    class _FakeHttp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get_bytes(self, url):
            return b'<html><meta name="_csrf" content="csrf-gdp"></html>'

        def get_json(self, url, params=None, headers=None):
            assert 'get-marketcap-gdp' in url
            assert headers['X-CSRF-Token'] == 'csrf-gdp'
            return [
                {'date': '2021-12-31', 'marketCap': 900000.0, 'gdp': 1100000.0},
                {'date': '2022-01-04', 'marketCap': 920000.0, 'gdp': 1140000.0},
                {'date': '2026-12-21', 'marketCap': 1153954.0, 'gdp': 1401879.0},
            ]

    with (
        patch.object(periodic_reports.legulegu_gdp, 'page_snapshot', return_value=snap_row),
        patch.object(common, 'SimpleHttpClient', return_value=_FakeHttp()),
    ):
        spec = periodic_reports.legu_gdp_spec(store, cfg)
        res = spec.run_fn()

    assert res.error_summary is None
    rows = res.datasets[periodic_reports.legulegu_gdp.METRIC]
    assert [r['date'] for r in rows] == ['2022-01-04', '2026-12-21']
    assert rows[-1] == snap_row
    assert rows[0]['marketcap_trillion'] == pytest.approx(92.0)


def test_szse_shares_chunks_ranges_over_180_days():
    seen = []

    def fake_get_bytes(url, params=None, headers=None):
        seen.append((params['txtStart'], params['txtEnd']))
        return b'PK\x03\x04fake'

    fake_http = SimpleNamespace(get_bytes=fake_get_bytes)
    with patch.object(
        etf_and_cap,
        'xlsx_rows',
        side_effect=lambda raw: iter([
            ['日期', '基金代码', '基金简称', '基金规模(份)'],
            [seen[-1][0], '159919', '沪深300ETF', '1,000,000'],
        ]),
    ):
        out = etf_and_cap.szse_shares(fake_http, '2026-01-01', '2026-12-21')

    assert len(seen) == 2
    assert seen[0] == ('2026-01-01', '2026-06-29')
    assert seen[1] == ('2026-06-30', '2026-12-21')
    assert out['SZSE.159919']['2026-01-01'] == Decimal('1000000')


def test_quotes_chunks_ranges_over_730_days():
    seen = []

    def fake_get_json(url, params=None):
        sym, kind, start, end, limit, mode = params['param'].split(',')
        seen.append((start, end, limit))
        return {
            'data': {
                sym: {
                    'day': [[start, '10', '11', '12', '9', '100'], [end, '11', '12', '13', '10', '200']],
                }
            }
        }

    fake_http = SimpleNamespace(get_json=fake_get_json)
    rows = common.quotes(fake_http, 'sh000300', '2022-01-01', '2026-12-21')

    assert len(seen) == 3
    assert seen[0] == ('2022-01-01', '2023-12-31', '640')
    assert seen[1] == ('2024-01-01', '2025-12-30', '640')
    assert seen[2] == ('2025-12-31', '2026-12-21', '640')
    assert rows[0]['date'] == '2022-01-01'
    assert rows[-1]['date'] == '2026-12-21'
    assert len(rows) == 6


def test_szse_shares_retries_non_zip_payload():
    payloads = [b'<html>busy</html>', b'PK\x03\x04valid']
    calls = 0

    def fake_get_bytes(url, params=None, headers=None):
        nonlocal calls
        raw = payloads[calls]
        calls += 1
        return raw

    fake_http = SimpleNamespace(get_bytes=fake_get_bytes)
    with (
        patch.object(etf_and_cap, 'sleep') as fake_sleep,
        patch.object(
            etf_and_cap,
            'xlsx_rows',
            side_effect=lambda raw: iter([
                ['日期', '基金代码', '基金简称', '基金规模(份)'],
                ['2026-12-18', '159919', '沪深300ETF', '2,000,000'],
            ]),
        ),
    ):
        out = etf_and_cap.szse_shares(fake_http, '2026-12-18', '2026-12-18')

    assert calls == 2
    fake_sleep.assert_called_once_with(1.0)
    assert out['SZSE.159919']['2026-12-18'] == Decimal('2000000')


def test_shareholders_spec_fills_calendar_days_and_backfills_indexes():
    store = _fake_store({
        'source.cn_official_calendar': [],
        'shareholder.net.ashare': [
            {
                'date': '2026-12-17',
                'net_amount_cny': -100_000.0,
                'priced_trade_count': 1,
                'estimated_count': 0,
                'timing_conflict_count': 0,
                'unpriced_count': 0,
                'csi_close': None,
                'sse_close': None,
                'chinext_close': None,
                'star_close': None,
            },
            {
                'date': '2026-12-21',
                'net_amount_cny': 50_000.0,
                'priced_trade_count': 1,
                'estimated_count': 0,
                'timing_conflict_count': 0,
                'unpriced_count': 0,
                'csi_close': 5000.0,
                'sse_close': 3500.0,
                'chinext_close': 2200.0,
                'star_close': 1100.0,
            },
        ],
        'source.csi_all': [{'date': '2026-12-17', 'close': 4900.0}, {'date': '2026-12-18', 'close': 4950.0}, {'date': '2026-12-21', 'close': 5000.0}],
        'market.sh000001': [{'date': '2026-12-17', 'close': 3400.0}, {'date': '2026-12-18', 'close': 3450.0}, {'date': '2026-12-21', 'close': 3500.0}],
        'market.sz399006': [{'date': '2026-12-17', 'close': 2100.0}, {'date': '2026-12-18', 'close': 2150.0}, {'date': '2026-12-21', 'close': 2200.0}],
        'market.sh000688': [{'date': '2026-12-17', 'close': 1000.0}, {'date': '2026-12-18', 'close': 1050.0}, {'date': '2026-12-21', 'close': 1100.0}],
    })
    cfg = _dummy_config(start_date=None, end_date='2026-12-21', overlap_days=1)
    entries = [
        {
            'NOTICE_DATE': '2026-12-17 00:00:00',
            'SECURITY_CODE': '600000',
            'TRADE_DATE': '2026-12-16 00:00:00',
            'HOLDER_NAME': 'H1',
            'CHANGE_NUM_SYMBOL': -1.0,
            'TRADE_AVERAGE_PRICE': 10.0,
            'CLOSE_PRICE': None,
        },
        {
            # 仅缺价公告日：保留 unpriced_count 且 net_amount_cny=0.0，不能被丢弃
            'NOTICE_DATE': '2026-12-19 00:00:00',
            'SECURITY_CODE': '600000',
            'TRADE_DATE': '2026-12-18 00:00:00',
            'HOLDER_NAME': 'H2',
            'CHANGE_NUM_SYMBOL': 2.0,
            'TRADE_AVERAGE_PRICE': None,
            'CLOSE_PRICE': None,
        },
    ]
    seen_range = []

    def fake_report_rows(http, report, first, last, **kw):
        seen_range.append((report, first, last))
        return entries

    with (
        patch.object(eastmoney_disclosures, 'report_rows', side_effect=fake_report_rows),
        patch.object(common, 'reference_close', return_value=None),
        patch.object(common, 'SimpleHttpClient', return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)),
    ):
        spec = eastmoney_disclosures.shareholders_spec(store, cfg)
        res = spec.run_fn()

    assert seen_range == [('RPT_SHARE_HOLDER_INCREASE', '2026-12-17', '2026-12-21')]
    rows = res.datasets['shareholder.net.ashare']
    assert [r['date'] for r in rows] == ['2026-12-17', '2026-12-18', '2026-12-19', '2026-12-20', '2026-12-21']
    by_day = {r['date']: r for r in rows}
    assert by_day['2026-12-17']['net_amount_cny'] == pytest.approx(-100_000.0)
    assert by_day['2026-12-17']['csi_close'] == pytest.approx(4900.0)
    assert by_day['2026-12-17']['sse_close'] == pytest.approx(3400.0)
    assert by_day['2026-12-17']['chinext_close'] == pytest.approx(2100.0)
    assert by_day['2026-12-17']['star_close'] == pytest.approx(1000.0)
    assert by_day['2026-12-18']['net_amount_cny'] == 0.0
    assert by_day['2026-12-18']['priced_trade_count'] == 0
    assert by_day['2026-12-18']['csi_close'] == pytest.approx(4950.0)
    assert by_day['2026-12-19']['net_amount_cny'] == 0.0
    assert by_day['2026-12-19']['unpriced_count'] == 1
    assert by_day['2026-12-20']['net_amount_cny'] == 0.0
    assert by_day['2026-12-20']['csi_close'] is None
    assert by_day['2026-12-21']['net_amount_cny'] == 0.0
    assert by_day['2026-12-21']['csi_close'] == pytest.approx(5000.0)
    assert '2026-12-19 股东披露缺参考价格 1 笔' in (res.error_summary or '')
    assert spec.timeout_sec == 300


def test_executive_spec_fills_calendar_days_for_net_only():
    store = _fake_store({
        'source.cn_official_calendar': [],
    })
    cfg = _dummy_config(start_date='2026-12-18', end_date='2026-12-21', overlap_days=7)
    rows = [
        {
            'CHANGE_DATE': '2026-12-18 00:00:00',
            'DERIVE_SECURITY_CODE': '600000.SH',
            'HOLD_TYPE': 'A股',
            'GGEID': '1',
            'PERSON_DSE_RELATION': '本人',
            'POSITION_NAME': '总经理',
            'CHANGE_REASON': '竞价交易',
            'CHANGE_SHARES': 1000,
            'CHANGE_AMOUNT': 10000,
            'ORG_CODE': 'ORG1',
        },
        {
            # 缺金额高管事件：executive.net.* 必须保留该日且 net_amount_cny=None
            'CHANGE_DATE': '2026-12-20 00:00:00',
            'DERIVE_SECURITY_CODE': '600000.SH',
            'HOLD_TYPE': 'A股',
            'GGEID': '2',
            'PERSON_DSE_RELATION': '本人',
            'POSITION_NAME': '总经理',
            'CHANGE_REASON': '竞价交易',
            'CHANGE_SHARES': 500,
            'CHANGE_AMOUNT': None,
            'ORG_CODE': 'ORG1',
        },
    ]

    with (
        patch.object(eastmoney_disclosures, 'report_rows', return_value=rows),
        patch.object(eastmoney_disclosures, 'shsz_pool', return_value={'sh.600000': ('1999-11-10', '')}),
        patch.object(eastmoney_disclosures, 'bse_pool', return_value={'bj.920000': ('2020-12-23', '')}),
        patch.object(common, 'SimpleHttpClient', return_value=MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)),
    ):
        spec = eastmoney_disclosures.executive_spec(store, cfg)
        res = spec.run_fn()

    assert spec.timeout_sec == 300
    for key in ('executive.net.shsz', 'executive.net.ashare'):
        by_day = {r['date']: r for r in res.datasets[key]}
        assert list(by_day) == ['2026-12-18', '2026-12-19', '2026-12-20', '2026-12-21']
        assert by_day['2026-12-18']['net_amount_cny'] == pytest.approx(10000.0)
        assert by_day['2026-12-19']['net_amount_cny'] == 0.0
        assert by_day['2026-12-19']['reported_event_count'] == 0
        assert by_day['2026-12-20']['net_amount_cny'] is None
        assert by_day['2026-12-20']['missing_amount_count'] == 1
        assert by_day['2026-12-21']['net_amount_cny'] == 0.0
    ashare_empty = {r['date']: r for r in res.datasets['executive.net.ashare']}['2026-12-19']
    assert ashare_empty['bse_market_count'] == 1
    assert ashare_empty['shsz_market_count'] == 1
    assert ashare_empty['universe_confirmed_through'] == '2026-12-19'
    assert [r['date'] for r in res.datasets['executive.ratio.shsz']] == ['2026-12-18']
    assert [r['date'] for r in res.datasets['executive.companies.shsz']] == ['2026-12-18', '2026-12-20']
