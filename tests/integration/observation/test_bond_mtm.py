"""原45自然日假定、季度基准、指数身份与不改旧模型数值的定向回归。"""
from copy import deepcopy

import pytest

from guanheng_app.observation import bond_mtm
from guanheng_app.observation.source_errors import SourceFailure


def inputs():
    quarters=[dict(date='2026-06-30',fund_records=1200,bond_pct=60,stock_pct=20,cash_pct=10),
              dict(date='2026-09-30',fund_records=1400,bond_pct=50,stock_pct=30,cash_pct=10)]
    stocks={'2026-06-30':100,'2026-09-30':120,'2026-11-13':110,'2026-11-14':108}
    bonds={'2026-06-30':100,'2026-09-30':102,'2026-11-13':103,'2026-11-14':104}
    return quarters,stocks,bonds,sorted(stocks)


def test_day44_uses_old_quarter_and_day45_switches_to_new_quarter():
    q,s,b,c=inputs();old=bond_mtm.calculate('2026-11-13',q,s,b,c);new=bond_mtm.calculate('2026-11-14',q,s,b,c)
    assert old['anchor_period']=='2026-06-30' and old['model_eligible_date']=='2026-08-14'
    assert new['anchor_period']=='2026-09-30' and new['model_eligible_date']=='2026-11-14'
    assert old['estimate']==pytest.approx(100*(60*1.03)/(60*1.03+20*1.1+10+10))
    assert new['estimate']==pytest.approx(100*(50*104/102)/(50*104/102+30*108/120+10+10))


def test_common_source_base_is_last_real_date_not_later_than_quarter_end():
    q,s,b,c=inputs();s['2026-09-29']=s.pop('2026-09-30');b['2026-09-29']=b.pop('2026-09-30');c=sorted(s)
    value=bond_mtm.calculate('2026-11-14',q,s,b,c)
    assert value['anchor_date']=='2026-09-29'
    assert value['stock_index_base']==120 and value['bond_index_base']==102


def test_partial_fund_sample_is_not_used_as_a_complete_quarter():
    q,s,b,c=inputs();q[-1]['fund_records']=999
    assert bond_mtm.calculate('2026-11-14',q,s,b,c)['anchor_period']=='2026-06-30'


def test_missing_current_day_or_quarter_does_not_fill_an_estimate():
    q,s,b,c=inputs();assert bond_mtm.calculate('2026-11-12',q,s,b,c) is None
    assert bond_mtm.calculate('2026-11-14',[],s,b,c) is None


def test_append_keeps_old_values_and_adds_only_actual_common_dates():
    q,s,b,c=inputs();old=dict(date='2026-11-13',estimate=62.5,reference=3333,available_at=None,csi_all_reference=110)
    tables={'source.csi_all':[dict(date=d,close=v) for d,v in s.items()],bond_mtm.TABLE:[dict(date=d,close=v) for d,v in b.items()]}
    datasets={bond_mtm.METRIC:[deepcopy(old)],'holdings_fund':q}
    bond_mtm.extend(tables,datasets,check=lambda:None)
    assert datasets[bond_mtm.METRIC][0]==old
    assert [r['date'] for r in datasets[bond_mtm.METRIC]]==['2026-11-13','2026-11-14']
    assert datasets[bond_mtm.METRIC][-1]['reference'] is None
    saved=deepcopy(datasets);bond_mtm.extend(tables,datasets,check=lambda:None);assert datasets==saved


def test_expired_calculation_does_not_partly_append_rows():
    q,s,b,c=inputs();datasets={bond_mtm.METRIC:[],'holdings_fund':q};before=deepcopy(datasets)
    tables={'source.csi_all':[dict(date=d,close=v) for d,v in s.items()],bond_mtm.TABLE:[dict(date=d,close=v) for d,v in b.items()]}
    def expired():raise SourceFailure('collection_timeout')
    with pytest.raises(SourceFailure):bond_mtm.extend(tables,datasets,check=expired)
    assert datasets==before
