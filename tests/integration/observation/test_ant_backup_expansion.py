"""蚂蚁指数与宏观备用源回归套件：覆盖无状态幂等补缺、主源优先叠加与恢复、单位换算及调度公开。"""

from datetime import datetime, timedelta

import pytest

from guanheng_app.observation import ant_indices, weekly
from guanheng_app.observation.tasks import derived_views

DAY1 = '2024-12-27'
DAY2 = '2024-12-30'
KEY = 'fixture-ant-credential'


def _field(label, unit, *, required=False, nullable=True):
    return dict(
        label=label,
        unit=unit,
        required=required,
        nullable=nullable,
        value_kind='observed',
        source='测试夹具',
        formula='原值',
        missing='缺失时为null',
    )


def _dataset_definition(metric_id, primary_field, schema_fields, *, board='derivatives'):
    field_schema = {
        'date': _field('日期', '日期', required=True, nullable=False),
        'available_at': _field('可用时间', '时间，未知留空'),
    }
    for name, (label, unit) in schema_fields.items():
        field_schema[name] = _field(label, unit, required=(name == primary_field))
    unit = schema_fields[primary_field][1] or '无量纲'
    return dict(
        id=metric_id,
        board=board,
        label=metric_id,
        definition_version=metric_id + '/1',
        frequency='交易日日终',
        unit=unit,
        parameters=False,
        primary_field=primary_field,
        overlay=False,
        source='测试夹具',
        source_url='',
        formula='测试公式',
        reading='测试阅读说明',
        limitations=[],
        lines=[dict(key=primary_field, name=metric_id, unit=unit, color='#1f2937', formula='测试公式', reading='测试阅读说明')],
        field_schema=field_schema,
    )


def test_ant_indices_overlay_and_weekly_system_c_unknown_volume_safety():
    tables = {
        'market.sh000001': [dict(date=DAY1, open=3400.0, high=3410.0, low=3390.0, close=3405.0, provider_volume=100.0, provider_volume_unit='hand')],
        'source.csi_all': [dict(date=DAY1, close=5000.0)],
        'source.market_structure.932000': [dict(date=DAY1, close=2500.0, amount_billion=120.0), dict(date=DAY2, close=2520.0, amount_billion=None)],
        ant_indices.TABLE: [
            dict(date=DAY1, items=[
                dict(symbol='sh000001', open=9999.0, high=9999.0, low=9999.0, close=9999.0, volume=1.0, amount=None),
                dict(symbol='sh000985', open=9999.0, high=9999.0, low=9999.0, close=9999.0, volume=1.0, amount=None),
                dict(symbol='csi932000', open=1.0, high=2.0, low=1.0, close=2.0, volume=1.0, amount=9.9e11),
            ]),
            dict(date=DAY2, items=[
                dict(symbol='sh000001', open=3405.0, high=3420.0, low=3400.0, close=3415.0, volume=110.0, amount=None),
                dict(symbol='sh000985', open=5010.0, high=5030.0, low=5000.0, close=5020.0, volume=None, amount=None),
                dict(symbol='csi932000', open=2510.0, high=2530.0, low=2500.0, close=2520.0, volume=None, amount=3.5e10),
                dict(symbol='hkHSI', open=20000.0, high=20100.0, low=19900.0, close=20050.0, volume=None, amount=5.0e10),
                dict(symbol='hkHSCEI', open=7200.0, high=7250.0, low=7150.0, close=7220.0, volume=None, amount=2.0e10),
                dict(symbol='hkHSTECH', open=4500.0, high=4550.0, low=4480.0, close=4520.0, volume=None, amount=3.0e10),
            ]),
        ],
    }
    changed = set()
    eff = ant_indices.overlay_tables(tables, changed=changed)
    # 主源优先：DAY1 保留主源数值；DAY2 由蚂蚁补充（含 932000 成交额亿元换算）。
    assert [r['close'] for r in eff['market.sh000001']] == [3405.0, 3415.0]
    assert eff['market.sh000001'][1]['provider_volume_unit'] == 'unknown'
    assert eff['market.hkHSI'][0]['provider_volume'] == 5.0e10
    assert [r['close'] for r in eff['source.csi_all']] == [5000.0, 5020.0]
    assert eff['source.market_structure.932000'][0]['amount_billion'] == 120.0
    assert eff['source.market_structure.932000'][1]['amount_billion'] == pytest.approx(350.0)
    assert 'source.ant_indices' in eff and len(tables['market.sh000001']) == 1

    # unknown 单位成交量在 weekly 与 system_c.research 不污染周量及情绪放大因子。
    days = []
    d = datetime(2024, 9, 2).date()
    while len(days) < 35:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    mk_series = lambda unit='hand', none_last=False: [
        dict(date=day, open=100.0, high=102.0, low=99.0, close=101.0 + i * 0.1,
             provider_volume=None if (none_last and i == len(days) - 1) else 1000.0 + i,
             provider_volume_unit='unknown' if i == len(days) - 1 and unit == 'unknown' else 'hand')
        for i, day in enumerate(days)
    ]
    eff_models = {
        'market.sh000001': mk_series(),
        'market.hkHSI': mk_series(),
        'market.hkHSCEI': mk_series(),
        'market.hkHSTECH': mk_series(unit='unknown'),
    }
    ds = {
        'system_c.weekly.oversold': [dict(date='2024-08-30', week_monday='2024-08-26', hsi_close=100.0, hstech_close=100.0, hstech_provider_volume=1000.0)],
        'system_c.weekly.pressure': [],
        'system_c.research': [],
        'crossmarket.hk_a': [],
    }
    defs = {
        'crossmarket.hk_a': _dataset_definition('crossmarket.hk_a', 'a_close', {'a_close': ('收盘', '指数点')}),
        'system_c.research': _dataset_definition('system_c.research', 'pressure', {'pressure': ('压力', '无量纲')}),
        'system_c.weekly.oversold': _dataset_definition('system_c.weekly.oversold', 'oversold', {'oversold': ('超卖', '无量纲')}),
        'system_c.weekly.pressure': _dataset_definition('system_c.weekly.pressure', 'pressure', {'pressure': ('压力', '无量纲')}),
    }
    cfg_models = dict(base_date=days[0], calendars=dict(cn={}, hk={}), closed_dates={})
    derived_views.market_models(eff_models, ds, defs, cfg_models, days[-1])
    assert ds['system_c.research'][-1]['pressure'] is None
    markets_map = {k[7:]: {r['date']: r for r in v} for k, v in eff_models.items()}
    weekly.continue_weekly(markets_map, ds, defs, derived_views.ema, days[-1])
    assert ds['system_c.weekly.pressure'][-1]['hstech_provider_volume'] is None
    assert ds['system_c.weekly.pressure'][-1]['pressure'] is None
