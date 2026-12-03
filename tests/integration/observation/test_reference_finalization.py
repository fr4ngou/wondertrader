"""同日现货、期货与上证参考保持单位和日期。"""

import pytest

from guanheng_app.observation.tasks import derived_views
from guanheng_app.observation.tasks.derived_views import basis_rows
from guanheng_app.observation.tasks.common import merge_rows


def test_basis_uses_same_day_spot_and_preserves_existing_reference():
    """上证参考缺失时保留既有值，基差由同日新行情更新。"""
    day = '2026-11-03'
    old = [{'date': day, 'sse_reference': 3400.0}]
    rows = basis_rows([{'date': day, 'front_close': 4010.0, 'front_contract': 'IF2611'}],
                      [{'date': day, 'close': 4000.0}], [])
    result = merge_rows(old, rows)
    assert result[0]['sse_reference'] == 3400.0
    assert result[0]['basis_points'] == 10.0
    assert result[0]['basis_pct'] == pytest.approx(0.25)


def test_basis_requires_a_same_day_spot_price():
    assert basis_rows([{'date': '2026-11-03', 'front_close': 4010.0}],
                      [{'date': '2026-11-02', 'close': 4000.0}], []) == []



def test_partial_shenwan_projection_preserves_system_c_historical_turnover(monkeypatch):
    """申万只发布估值时，System C 保留历史成交额。"""
    monkeypatch.setattr(derived_views, 'comparison_model', lambda *_: None)
    monkeypatch.setattr(derived_views, 'continue_weekly', lambda *_: None)
    day = '2026-11-05'
    tables = {'market.' + symbol: [dict(date=day, close=3, provider_volume=123)]
              for symbol in ('sh000001', 'hkHSTECH', 'hkHSI', 'hkHSCEI')}
    tables['source.shenwan'] = [dict(date=day, weighted_pb=2)]
    datasets = {'system_c.research': [dict(date=day, a_all_volume_field=42)]}
    definitions = {'system_c.research': {}}
    derived_views.market_models(tables, datasets, definitions, dict(base_date=day), day)
    assert datasets['system_c.research'][0]['a_all_volume_field'] == 42
