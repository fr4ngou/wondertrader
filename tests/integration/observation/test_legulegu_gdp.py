"""乐咕原页面快照、展示舍入与独立历史范围的根因回归。"""
from decimal import localcontext
from pathlib import Path

import pytest

from guanheng_app.observation.legulegu_gdp import METRIC, URL, page_snapshot
from guanheng_app.observation.source_errors import SourceFailure
from guanheng_app.observation.tasks.common import merge_rows


FIXTURES = Path(__file__).resolve().parents[2] / 'fixtures/observation/legu-gdp'
CURRENT = (FIXTURES/'page-20261102.html').read_bytes()
OLD = (FIXTURES/'page-20261016.html').read_bytes()
SOURCE = dict(id='legulegu.marketcap_gdp', kind='legulegu_gdp', url=URL,
              datasets=[METRIC], window_mode='report_latest')


def parse(body=CURRENT):
    return page_snapshot(body)


def test_actual_page_keeps_both_cny_trillion_values_and_page_percentage():
    row=parse()
    assert row==dict(date='2026-11-02',ratio=.8298,marketcap_trillion=116.32,
                    gdp_trillion=140.19,gdp_year=2025,available_at=None)
    assert row['ratio'] != row['marketcap_trillion']/row['gdp_trillion']
    assert 'csi300_reference' not in row and 'csi300_source_date' not in row


def test_actual_old_archive_reproduces_original_numbers_and_keeps_existing_reference():
    old=parse(OLD)
    assert old==dict(date='2026-10-16',ratio=.8562,marketcap_trillion=120.02,
                    gdp_trillion=140.19,gdp_year=2025,available_at=None)
    previous=dict(old,csi300_reference=4170.61,csi300_source_date='2026-10-16')
    assert merge_rows([previous], [old]) == [previous]


@pytest.mark.parametrize('change', ['header_date','description_ratio','unit','denominator','scope','duplicate',
                                   'missing_gdp','negative','nonfinite','missing_description'])
def test_changed_page_identity_units_and_required_values_fail_whole_snapshot(change):
    text=CURRENT.decode('utf8')
    if change=='header_date': text=text.replace('>2026-11-02<','>2026-11-03<')
    elif change=='description_ratio': text=text.replace('值为：82.98%','值为：80.01%')
    elif change=='unit': text=text.replace('116.32万亿','116.32亿元')
    elif change=='denominator': text=text.replace('上一年度的全年GDP数值','滚动四季度GDP数值')
    elif change=='scope': text=text.replace('上交所、深交所、北交所已上市股票','上交所、深交所已上市股票')
    elif change=='duplicate': text=text.replace('class="metric-item metric-gdp"','class="metric-item metric-gdp metric-market-cap"')
    elif change=='missing_gdp': text=text.replace('140.19万亿','--')
    elif change=='negative': text=text.replace('116.32万亿','-116.32万亿')
    elif change=='nonfinite': text=text.replace('116.32万亿','NaN万亿')
    else: text=text.replace('id="data-description"','id="unknown-description"')
    with pytest.raises(SourceFailure):parse(text.encode())


def test_next_actual_observation_uses_new_page_values_without_replaying_old_day():
    text=CURRENT.decode().replace('2026-11-02','2026-11-03').replace('2026年11月02日','2026年11月03日').replace('116.32万亿','117.43万亿').replace('82.98%','83.77%')
    row=parse(text.encode())
    assert row['date']=='2026-11-03' and row['marketcap_trillion']==117.43 and row['ratio']==.8377
    assert row['gdp_trillion']==140.19 and row['gdp_year']==2025


def test_external_decimal_context_does_not_change_published_percentage_conversion():
    with localcontext() as context:
        context.prec=2
        assert parse()['ratio']==.8298
