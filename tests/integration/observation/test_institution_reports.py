"""机构原报告单位、表列和游标的回归；完整PDF及HTTP主链另由冻结隔离验收证明。"""
from pathlib import Path
import json

import pytest

from guanheng_app.observation import institution_reports as reports
from guanheng_app.observation.source_errors import SourceFailure

FIXTURES=Path(__file__).resolve().parents[2]/'fixtures/observation/institutions'


def test_real_wealth_q3_keeps_reported_components_and_rounded_sum():
    text = (FIXTURES/'wealth-q3-report.txt').read_text(encoding='utf8')
    row = reports.wealth_text([text], '2026-09-30', '2026-10-21')
    assert row==dict(date='2026-09-30',direct_pct=41.0,cd_pct=9.3,broad_pct=50.3,
                    broad_status='rounded_components_sum',available_at='2026-10-21')
    assert row['direct_pct']!=15.37/37.50*100


@pytest.mark.parametrize('old,new',[
    ('15.37','150.37'),('41.0%','99.0%'),('37.50','3.75'),('万亿元','亿元'),
])
def test_wealth_value_unit_denominator_and_ratio_changes_fail(old,new):
    text=(FIXTURES/'wealth-q3-report.txt').read_text(encoding='utf8');assert old in text
    with pytest.raises(SourceFailure):
        reports.wealth_text([text.replace(old, new)], '2026-09-30', '2026-10-21')


@pytest.mark.parametrize('name,expected',[
    ('citic-h1-report',{'2026-06-30':336803374744.06,'2025-12-31':316445911608.65}),
    ('citic-last',{'2025-06-30':400312389025.07,'2024-12-31':338997747988.89}),
    ('citic-annual-2025',{'2025-12-31':316445911608.65,'2024-12-31':338997747988.89}),
    ('citic-annual-2024',{'2024-12-31':338997747988.89,'2023-12-31':218365346534.60}),
])
def test_actual_citic_note8_headers_fair_value_total_and_comparison_dates(name,expected):
    data=json.loads((FIXTURES/(name+'-excerpts.json')).read_bytes())
    result = reports.citic_text(data['pages'], data['year'], data['published'], annual=data['annual'])
    assert {row['date']:row['trading_bonds_cny'] for row in result}==expected
    for row in result:
        assert row['bond_pct']==pytest.approx(100*row['trading_bonds_cny']/row['trading_assets_cny'])
        assert row['within_pct']==pytest.approx(100*row['trading_bonds_cny']/(row['trading_bonds_cny']+row['trading_stocks_cny']))


@pytest.mark.parametrize('old,new',[
    ('金额单位均为人民币元','金额单位均为美元'),('合并资产负债表','母公司资产负债表'),
    ('公允价值合计','摊余成本合计'),('336,803,374,744.06','336,803,374,740.06'),
    ('2026 年 6 月 30 日','2027 年 6 月 30 日'),
])
def test_citic_wrong_scope_unit_column_sum_and_period_fail(old,new):
    data=json.loads((FIXTURES/'citic-h1-report-excerpts.json').read_bytes());pages=data['pages']
    # 单位说明在PDF中含空白；先固定原文本形态再作语义变更。
    import re
    if old in ['金额单位均为人民币元','合并资产负债表']:
        pages=[re.sub(r'\s+','',p) if i==1 else p for i,p in enumerate(pages)]
    assert any(old in p for p in pages)
    with pytest.raises(SourceFailure):
        reports.citic_text([page.replace(old,new) for page in pages], 2026, '2026-08-21')
