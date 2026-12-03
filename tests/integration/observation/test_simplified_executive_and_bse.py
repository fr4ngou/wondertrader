"""高管增减持与北交所名单简化回归：不抓F10年报、不剔除CDR、不做历史退出PDF全量核验。"""
from time import monotonic
from types import SimpleNamespace

from guanheng_app.observation import bse_universe, executive_source
from guanheng_app.observation.runtime import build_legacy_reader as build_reader
from guanheng_app.observation.source_fetch import CollectionBudget
from guanheng_app.observation.storage import encode


def _bse_history():
    return dict(
        schema_version='guanheng.bse-history.v1',
        market_open='2021-11-15',
        verified_through='2026-10-30',
        exits=[dict(
            code='832317',
            listed_on='2021-11-15',
            delisted_on='2022-04-26',
            source_url='https://www.bse.cn/disclosure/2022/exit.pdf',
            source_sha256='0' * 64,
        )],
    )


def _mapping_html():
    return (
        '<table><tr><td>A</td><td>B</td><td>2021-11-15</td><td>830001</td><td>920001</td></tr></table>'
    ).encode('utf-8')


def test_executive_changes_skips_f10_reports_and_bse_disclosure_verification(tmp_path, monkeypatch):
    reader = build_reader(tmp_path)
    gets = []
    posts = []

    def fake_get(url, **_kwargs):
        gets.append(url)
        if url == bse_universe.MAPPING:
            return _mapping_html()
        raise AssertionError(f'unexpected GET URL: {url}')

    def fake_post_readonly(url, form, **_kwargs):
        posts.append(url)
        assert url == bse_universe.LIST_API
        payload = [dict(
            number=0, size=20, totalElements=1, totalPages=1, firstPage=True, lastPage=True,
            numberOfElements=1, content=[dict(xxzqdm='920001', fxssrq='20211115')],
        )]
        return b'guanhengBseList(' + encode(payload) + b');'

    fetch = SimpleNamespace(
        objects=reader.objects,
        records=[],
        timeout=20,
        budget=CollectionBudget(monotonic() + 20, max_bytes=4 * 1024 * 1024),
        get=fake_get,
        post_readonly=fake_post_readonly,
    )

    class FakeClient:
        def __init__(self, client_fetch, _timeout):
            self.fetch = client_fetch

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def table(self, kind):
            assert kind == 'stock_basic'
            return ['code', 'type', 'ipoDate', 'outDate'], [
                ['sh.600001', '1', '2020-01-01', ''],
                ['sh.689009', '1', '2020-10-29', ''],
                ['sz.000001', '1', '2020-01-01', ''],
            ]

    report_calls = []

    def fake_report_pages(_fetch, _url, *, report, **_kwargs):
        report_calls.append(report)
        assert report == executive_source.REPORT
        return [dict(
            SECURITY_CODE='600001',
            DERIVE_SECURITY_CODE='600001.SH',
            CHANGE_DATE='2026-12-02',
            CHANGE_SHARES=1000,
            CHANGE_AMOUNT=10000,
            CHANGE_REASON='二级市场买卖',
            HOLD_TYPE='A股',
            POSITION_NAME='总经理',
            PERSON_DSE_RELATION='本人',
            ORG_CODE='ORG001',
            GGEID=123456,
        )]

    monkeypatch.setattr(executive_source, 'BaostockClient', FakeClient)
    monkeypatch.setattr(executive_source, 'report_pages', fake_report_pages)

    cfg = dict(
        scope='ashare',
        url='https://datacenter-web.eastmoney.com/api/data/v1/get',
        max_pages=16,
        minimum_universe=3,
        minimum_bse_universe=1,
        bse_verify_disclosures=True,
        bse_history=_bse_history(),
    )
    result = executive_source.executive_changes(fetch, cfg, '2026-12-02', '2026-12-02')

    assert report_calls == [executive_source.REPORT]
    assert gets == [bse_universe.MAPPING]
    assert posts == [bse_universe.LIST_API]

    row = result['executive.companies.ashare'][0]
    assert row['market_stock_count'] == 4
    assert row['market_company_count'] == 4
    assert row['known_market_company_count'] == 4
    assert row['unresolved_market_identity_count'] == 0
    assert row['cdr_excluded_count'] == 0
    assert row['buy_company_count'] == 1
    assert row['buy_company_pct'] == 25.0
    assert row['changed_company_pct'] == 25.0
    assert row['universe_confirmed_through'] == '2026-12-02'


def test_bse_listings_strict_false_keeps_exit_intervals_without_pdf_fetch(tmp_path):
    reader = build_reader(tmp_path)

    def fake_get(url, **_kwargs):
        assert url == bse_universe.MAPPING
        return _mapping_html()

    def fake_post_readonly(url, _form, **_kwargs):
        assert url == bse_universe.LIST_API
        payload = [dict(
            number=0, size=20, totalElements=1, totalPages=1, firstPage=True, lastPage=True,
            numberOfElements=1, content=[dict(xxzqdm='920001', fxssrq='20211115')],
        )]
        return b'guanhengBseList(' + encode(payload) + b');'

    fetch = SimpleNamespace(
        objects=reader.objects,
        records=[],
        budget=CollectionBudget(monotonic() + 20, max_bytes=4 * 1024 * 1024),
        get=fake_get,
        post_readonly=fake_post_readonly,
    )
    intervals, aliases, _sha = bse_universe.listings(
        fetch, _bse_history(), as_of='2026-12-02', minimum=1, strict_history=False)
    assert aliases == {'830001': '920001'}
    assert intervals == {
        'bj.920001': ('2021-11-15', ''),
        'bj.832317': ('2021-11-15', '2022-04-26'),
    }
