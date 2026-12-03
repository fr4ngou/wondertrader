"""北交所终止上市公告核验：风险提示公告排除与实际退市强校验。"""
from time import monotonic
import pytest

from guanheng_app.observation.bse_history_verification import URL, verify_history
from guanheng_app.observation.runtime import build_legacy_reader as build_reader
from guanheng_app.observation.source_fetch import CollectionBudget, SourceFailure
from guanheng_app.observation.storage import digest, encode


def _seed_history():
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


class _BseCapture:
    def __init__(self, reader, mutation=None):
        self.objects = reader.objects
        self.budget = CollectionBudget(monotonic() + 20, max_bytes=4 * 1024 * 1024)
        self.records = []
        self.mutation = mutation

    def post_readonly(self, url, form, **_kwargs):
        assert url == URL and form['keyword'] == '终止上市' and form['xxfcbj[]'] == '2' and form['disclosureType[]'] == '5'
        self.budget.request('http')
        page = int(form['page'])
        rows = [dict(
            companyCd='832317',
            disclosureCode=f'notice_{index}',
            disclosureTitle=f'股票终止上市{index}',
            publishDate='2022-04-25',
            xxfcbj='2',
            destFilePath='/disclosure/2022/' + ('exit.pdf' if index == 0 else f'aux-{index}.pdf'),
        ) for index in range(21)]
        value = dict(
            number=page, size=20, totalElements=21, totalPages=2,
            firstPage=page == 0, lastPage=page == 1,
            numberOfElements=len(rows[page * 20:(page + 1) * 20]),
            content=rows[page * 20:(page + 1) * 20],
        )
        if self.mutation is not None:
            self.mutation(value, page)
        body = b'guanhengBseHistory(' + encode([dict(status=0, listInfo=value)]) + b');'
        self.budget.consume(len(body))
        sha = self.objects.put(body)
        self.records.append(dict(kind='provider_http', sha256=sha, digest=digest(body)))
        return body


def test_risk_warning_announcement_does_not_trigger_registry_change(tmp_path):
    reader = build_reader(tmp_path)
    seed = _seed_history()
    def mutate(value, page):
        if page == 1:
            value['content'][0].update(
                companyCd='920023',
                publishDate='2026-10-31',
                disclosureTitle='关于公司股票存在可能因股价低于面值被终止上市的风险提示公告',
                destFilePath='/disclosure/2026/risk-warning.pdf',
            )
    fetch = _BseCapture(reader, mutate)
    qualified, proof = verify_history(fetch, seed, '2026-10-31', {})
    assert qualified['verified_through'] == '2026-10-31' and seed['verified_through'] == '2026-10-30'
    assert proof and any(row['kind'] == 'bse_history_verification' for row in fetch.records)


def test_unlisted_actual_delisting_notice_still_fails(tmp_path):
    reader = build_reader(tmp_path)
    def mutate(value, page):
        if page == 1:
            value['content'][0].update(
                companyCd='920023',
                publishDate='2026-10-31',
                disclosureTitle='关于公司股票终止上市暨摘牌的公告',
                destFilePath='/disclosure/2026/delisted.pdf',
            )
    with pytest.raises(SourceFailure, match='bse_history_registry_changed'):
        verify_history(_BseCapture(reader, mutate), _seed_history(), '2026-10-31', {})


def test_known_exit_risk_warning_new_notice_and_original_pdf_checks(tmp_path):
    reader = build_reader(tmp_path)
    def ok_warn(value, page):
        if page == 1:
            value['content'][0].update(
                companyCd='832317',
                publishDate='2026-10-31',
                disclosureTitle='关于公司股票将被终止上市的风险提示公告',
                destFilePath='/disclosure/2026/known-warn.pdf',
            )
    qualified, _ = verify_history(_BseCapture(reader, ok_warn), _seed_history(), '2026-10-31', {})
    assert qualified['verified_through'] == '2026-10-31'

    def new_notice(value, page):
        if page == 1:
            value['content'][0].update(
                companyCd='832317',
                publishDate='2026-10-31',
                disclosureTitle='关于公司股票终止上市的后续公告',
                destFilePath='/disclosure/2026/known-new.pdf',
            )
    with pytest.raises(SourceFailure, match='bse_history_new_announcement'):
        verify_history(_BseCapture(reader, new_notice), _seed_history(), '2026-10-31', {})

    def missing_orig(value, page):
        if page == 0:
            value['content'][0].update(disclosureTitle='关于公司股票可能被终止上市的风险提示公告')
    with pytest.raises(SourceFailure, match='bse_history_original_missing'):
        verify_history(_BseCapture(reader, missing_orig), _seed_history(), '2026-10-31', {})


def test_risk_warning_duplicate_pdf_path_still_rejected(tmp_path):
    reader = build_reader(tmp_path)
    def dup_path(value, page):
        if page == 1:
            value['content'][0].update(
                companyCd='920023',
                publishDate='2026-10-31',
                disclosureTitle='关于公司股票可能被终止上市的风险提示公告',
                destFilePath='/disclosure/2022/exit.pdf',
            )
    with pytest.raises(SourceFailure, match='bse_history_verification_schema'):
        verify_history(_BseCapture(reader, dup_path), _seed_history(), '2026-10-31', {})
