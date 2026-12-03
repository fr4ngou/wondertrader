"""官方原XLS数值、后继季度识别与来源变化的根因回归；替身期次明确为合成。"""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import xlrd

from guanheng_app.observation.nfra_source import parse_workbook
from guanheng_app.observation.source_errors import SourceFailure


FIXTURES = Path(__file__).resolve().parents[2] / 'fixtures/observation/nfra'
TITLE = '2026年二季度保险公司资金运用情况表'
PUBLISHED = '2026-08-14 17:46:37'
RAW = (FIXTURES / 'funds-2026-q2.xls').read_bytes()


def test_original_official_two_groups_keep_full_precision_and_percentage():
    result = parse_workbook(RAW, TITLE, PUBLISHED)
    assert result['holdings_life'] == dict(date='2026-06-30', total=368690.956069265,
        bonds=188800.560366525, bond_pct=51.208351400693296, available_at=PUBLISHED)
    assert result['holdings_property'] == dict(date='2026-06-30', total=25349.9856317761,
        bonds=10268.5874149431, bond_pct=40.50727114445173, available_at=PUBLISHED)


def workbook_rows():
    book = xlrd.open_workbook(file_contents=RAW)
    try:
        sheet = book.sheet_by_index(0)
        return [sheet.row_values(i) for i in range(sheet.nrows)]
    finally:
        book.release_resources()


def substituted_book(monkeypatch, rows):
    closed = []
    sheet = SimpleNamespace(nrows=len(rows), ncols=4, row_values=lambda i: rows[i])
    book = SimpleNamespace(nsheets=1, sheet_by_index=lambda i: sheet,
                           release_resources=lambda: closed.append(True))
    monkeypatch.setattr(xlrd, 'open_workbook', lambda **kwargs: book)
    return closed


@pytest.mark.parametrize('mutation', ['unit', 'group', 'ratio', 'duplicate', 'nonfinite'])
def test_changed_table_contract_is_rejected_and_workbook_released(monkeypatch, mutation):
    rows = workbook_rows()
    if mutation == 'unit': rows[1][3] = '单位：万元，%'
    elif mutation == 'group': rows[11][0] = '其他公司'
    elif mutation == 'ratio': rows[13][3] = .9
    elif mutation == 'duplicate': rows.insert(14, deepcopy(rows[13]))
    else: rows[13][2] = float('nan')
    closed = substituted_book(monkeypatch, rows)
    with pytest.raises(SourceFailure) as caught:
        parse_workbook(RAW, TITLE, PUBLISHED)
    assert caught.value.code == 'nfra_workbook_schema' and closed == [True]


def test_missing_xls_dependency_is_explicit(monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, 'xlrd', None)
    with pytest.raises(SourceFailure) as caught:
        parse_workbook(RAW, TITLE, PUBLISHED)
    assert caught.value.code == 'nfra_xls_dependency_missing'
