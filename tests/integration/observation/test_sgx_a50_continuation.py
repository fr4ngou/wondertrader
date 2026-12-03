"""SGX真实官方月表、独立日/月游标及后继期次；合成未来记录只作自动接续回归。"""
from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from guanheng_app.observation.providers import sgx
from guanheng_app.observation.sgx_reports import table_value, TABLES
from guanheng_app.observation.source_errors import SourceFailure


FIXTURES = Path(__file__).resolve().parents[2] / 'fixtures/observation/sgx'
SOURCE = dict(url='https://www.sgx.com/config/appconfig.json', datasets=['sgx_a50_monthly'],
              window_mode='report_latest', max_pages=4)
TITLE = 'September 2026'


class OfficialCapture:
    """官网原件回放；保持原JSON嵌套与原完整PDF，用调用记录核真实读取对象。"""
    def __init__(self):
        self.config = json.loads((FIXTURES/'appconfig.json').read_bytes())  # 公开配置的必要字段投影。
        self.listing = json.loads((FIXTURES/'monthly-list.json').read_bytes())  # 原官网月报目录。
        self.calls = []  # 本轮URL与查询，用于核日/月来源隔离及分页。

    def get(self, url, params=None):
        self.calls.append((url, params))
        if 'appconfig.json' in url: return json.dumps(self.config).encode()
        if 'content-api' in url: return json.dumps(self.listing).encode()
        if url.endswith('.pdf'): return (FIXTURES/'sgx-202609.pdf').read_bytes()
        if '/history/cc/CN' in url: return (FIXTURES/'daily-latest.json').read_bytes()
        raise AssertionError(url)


def test_original_daily_product_aggregation_is_kept_separate():
    fetch = OfficialCapture()
    daily = sgx(fetch, dict(url='https://api.sgx.com/derivatives/v1.0/history/cc/CN',
                           datasets=['sgx_a50_daily']), '2026-10-23', '2026-11-03')
    assert daily == {'sgx_a50_daily': [dict(date='2026-10-30', oi=1043060, volume=496725,
                                          basis_points=None, available_at=None)]}
    assert len(fetch.calls)==1 and fetch.calls[0][1]['category']=='futures'


def test_noninteger_daily_source_value_keeps_original_unknown_unit_rule():
    data=dict(meta=dict(code='200'), data=[{'base-date':'20210827', 'total-volume':123.5,
                                         'open-interest':1000.}])
    fetch=SimpleNamespace(get=lambda *args: json.dumps(data).encode())
    row=sgx(fetch,dict(url='https://api.sgx.com/derivatives/v1.0/history/cc/CN'),
            '2021-08-27','2021-08-27')['sgx_a50_daily'][0]
    assert row['oi']==1000 and row['volume'] is None and row['source_volume_raw']==123.5
    assert row['source_volume_status']=='官方源非整手值，单位待核'


def test_continuation_page_without_a50_does_not_duplicate_or_fail_table():
    text=(FIXTURES/'volume-continuation.txt').read_text(encoding='utf8')
    assert table_value(text,TABLES['volume'],TITLE) is None


def test_current_month_column_is_selected_before_ytd_or_previous_year():
    text=(FIXTURES/'volume-page.txt').read_text(encoding='utf8')
    assert table_value(text,TABLES['volume'],TITLE)==8917354
    assert '91,886,267' in text and '11,298,690' in text


@pytest.mark.parametrize('change', ['missing_column','fractional','duplicate','missing_year'])
def test_changed_month_table_fails_without_guessing_columns(change):
    text=(FIXTURES/'volume-page.txt').read_text(encoding='utf8')
    if change=='missing_column': text=text.replace('Sep 2026','Oct 2026')
    elif change=='fractional': text=text.replace('8,917,354','8917354.5')
    elif change=='duplicate':
        line=next(l for l in text.splitlines() if l.startswith('SGX FTSE China A50 Index Futures '))
        text+='\n'+line
    else: text=text.replace('FYTD 2027','unknown aggregate')
    with pytest.raises(SourceFailure): table_value(text,TABLES['volume'],TITLE)
