"""蚂蚁指数与宏观备用源回归套件：覆盖无状态幂等补缺、主源优先叠加与恢复、单位换算及调度公开。"""

from datetime import datetime, timedelta, timezone
import json
from time import monotonic

import httpx
import pytest

from guanheng_app.observation import (
    ant_bse_pb,
    ant_indices,
    ant_macro,
    bond_mtm,
    calendars,
    collection,
    collection_config,
    refresh_models,
    scheduler,
    weekly,
)
from guanheng_app.observation.admission import admit_dataset
from guanheng_app.observation.contracts import ObservationError
from guanheng_app.observation.runtime import build_legacy_reader as build_reader
from guanheng_app.observation.source_fetch import CollectionBudget, Fetcher, SourceFailure
from guanheng_app.observation.storage import encode

DAY1 = '2024-12-27'
DAY2 = '2024-12-30'
KEY = 'fixture-ant-credential'


def _kline_payload(rows):
    return dict(
        status='SUCCESS',
        results=[
            dict(
                url=ant_indices.ENDPOINT,
                meta=dict(fields=['symbol', 'date', 'open', 'high', 'low', 'close', 'volume', 'amount']),
                data=rows,
            )
        ],
    )


def _macro_payload(groups):
    return dict(
        status='SUCCESS',
        results=[
            dict(
                url='/api/v1/macro',
                meta=dict(fields=['indicator_code', 'end_date', 'indicator_value']),
                data=rows,
            )
            for rows in groups
        ],
    )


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


def _fetcher_with_handler(objects, handler, max_requests=10):
    return Fetcher(
        objects,
        ['dfdatamcpnexus-prod.antgroup-inc.cn'],
        timeout=1,
        budget=CollectionBudget(monotonic() + 30, max_requests, 100000, 100000),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def test_ant_indices_collect_chunks_separates_calendars_refills_amount_and_handles_budget(tmp_path, monkeypatch):
    monkeypatch.setenv('FINANCIAL_DATA_API_KEY', KEY)
    calls = []

    def handle(request):
        assert request.headers['X-API-Key'] == KEY
        assert KEY.encode() not in request.content
        req = json.loads(request.content)['requests'][0]
        assert req['url'] == ant_indices.ENDPOINT
        params = req['params']
        assert params['period'] == 'P_Day1'
        assert params['split'] == 'S_Unsplit'
        assert len(params['symbols']) <= ant_indices.MAX_SYMBOLS_PER_REQUEST
        calls.append((list(params['symbols']), params['start_date'][:10], params['end_date'][:10]))
        target_day = '2024-12-28' if any(s.endswith('.HK') for s in params['symbols']) else DAY2
        data = [
            [ant_sym, f'{target_day} 00:00:00', 100.0, 105.0, 99.0, 102.0, 12345.0, 2.5e9]
            for ant_sym in params['symbols']
        ]
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(_kline_payload(data)).encode()))

    reader = build_reader(tmp_path / 'idx_store')
    source = dict(url=ant_indices.URL, symbols=list(ant_indices.SYMBOLS))
    previous = [
        dict(date=DAY1, items=[dict(symbol=s, open=100.0, high=102.0, low=99.0, close=101.0, volume=10.0, amount=1.0e9) for s in ant_indices.SYMBOLS]),
        dict(date=DAY2, items=[dict(symbol='csi932000', open=100.0, high=102.0, low=99.0, close=101.0, volume=10.0, amount=None)]),
    ]
    fetcher = _fetcher_with_handler(reader.objects, handle, max_requests=10)
    rows, missing = ant_indices.collect(fetcher, source, [DAY1, DAY2], ['2024-12-28'], previous)
    fetcher.close()

    assert len(calls) == 2
    assert set(calls[0][0]) == {ant_indices.SYMBOLS[s] for s in ant_indices.SYMBOLS if not ant_indices.is_hk(s)}
    assert calls[0][1:] == (DAY2, DAY2)
    assert calls[1][1:] == ('2024-12-28', '2024-12-28')
    assert missing == 0
    by_day = {r['date']: {item['symbol']: item for item in r['items']} for r in rows}
    assert by_day[DAY2]['csi932000']['close'] == 101.0
    assert by_day[DAY2]['csi932000']['amount'] == 2.5e9
    assert set(by_day['2024-12-28']) == set(ant_indices.HK_MARKET_SYMBOLS)

    # 预算在第二批（HK）耗尽时保留已得 CN 数据并记 missing > 0，下次幂等补齐 HK。
    calls.clear()
    tight = _fetcher_with_handler(reader.objects, handle, max_requests=1)
    partial_rows, partial_missing = ant_indices.collect(tight, source, [DAY2], ['2024-12-28'], [])
    tight.close()
    assert len(partial_rows) == 1 and partial_rows[0]['date'] == DAY2
    assert partial_missing == len(ant_indices.HK_MARKET_SYMBOLS)


def test_ant_indices_rejects_malformed_payload_and_checks_credentials(tmp_path, monkeypatch):
    monkeypatch.delenv('FINANCIAL_DATA_API_KEY', raising=False)
    reader = build_reader(tmp_path / 'idx_err')
    fetcher = Fetcher(reader.objects, ['dfdatamcpnexus-prod.antgroup-inc.cn'], timeout=1, budget=CollectionBudget(monotonic() + 30, 5, 100000, 100000))
    source = dict(url=ant_indices.URL, symbols=['sh000300'])
    with pytest.raises(SourceFailure) as exc:
        ant_indices.collect(fetcher, source, [DAY2], [], [])
    assert exc.value.code == 'ant_indices_credentials_missing'
    fetcher.close()

    with pytest.raises(SourceFailure) as bad_ohlc:
        ant_indices._parse(
            json.dumps(_kline_payload([['1B0300.SH', DAY2, 100.0, 99.0, 95.0, 98.0, 10.0, 1e8]])).encode('utf8'),
            {'1B0300.SH'},
            {DAY2},
        )
    assert bad_ohlc.value.code == 'ant_indices_response_invalid'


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
    refresh_models.market_models(eff_models, ds, defs, cfg_models, days[-1])
    assert ds['system_c.research'][-1]['pressure'] is None
    markets_map = {k[7:]: {r['date']: r for r in v} for k, v in eff_models.items()}
    weekly.continue_weekly(markets_map, ds, defs, refresh_models.ema, days[-1])
    assert ds['system_c.weekly.pressure'][-1]['hstech_provider_volume'] is None
    assert ds['system_c.weekly.pressure'][-1]['pressure'] is None


def test_ant_macro_collect_all_groups_overlay_and_basis_null_contract(tmp_path, monkeypatch):
    monkeypatch.setenv('FINANCIAL_DATA_API_KEY', KEY)
    calls = []

    def handle(request):
        assert request.headers['X-API-Key'] == KEY
        payload = json.loads(request.content)
        assert payload['mode'] == 'macro_query'
        sub_tables = []
        for req in payload['requests']:
            codes = req['params']['indicator_codes']
            assert len(codes) <= ant_macro.MAX_CODES_PER_SUBREQUEST
            calls.append(codes)
            rows = []
            for code in codes:
                if code == '120013414':
                    rows.append([code, '2023-12-31 00:00:00', 1260582.1])
                elif code in ('110112517', '110112379', '176676650'):
                    rows.append([code, '2024-11-30 00:00:00', 1600000.0 if code != '176676650' else 350000.0])
                elif code in ant_macro.GROUPS['nfra_insurance']:
                    rows.append([code, '2024-09-30 00:00:00', 300000.0 if code in ('1530156960', '1530156979') else 120000.0])
                elif code == '110417890':
                    rows.append([code, DAY2, 1.71])
                elif code in ('601220002', '601250002'):
                    rows.append([code, DAY2, 1.85])
                elif code in ('110264661', '110264681'):
                    rows.append([code, DAY2, 95000.0 if code == '110264661' else 85000.0])
                elif code.startswith('6009300'):
                    rows.append([code, DAY2, 1.55])
                else:
                    rows.append([code, DAY2, 125000.0 if code in ('1530101611', '1530101615', '1530101616', '1530161092') else 4100.0])
            sub_tables.append(rows)
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(_macro_payload(sub_tables)).encode()))

    reader = build_reader(tmp_path / 'macro_store')
    fetcher = _fetcher_with_handler(reader.objects, handle, max_requests=10)
    source = dict(url=ant_macro.URL, groups=list(ant_macro.GROUPS), history_from='2024-09-01')
    rows, missing = ant_macro.collect(fetcher, source, [DAY2], [], low_freq_start='2024-12-01', low_freq_end=DAY2)
    fetcher.close()

    assert len(calls) == 4  # 日频按20码分2段 + 低频2段（月季与年度GDP）。
    assert missing == 0
    tables = {ant_macro.TABLE: rows, 'source.gov10y': [], 'source.gdp_annual': [], 'market.sh000300': [dict(date=DAY2, close=4000.0)]}
    eff = ant_macro.overlay_tables(tables, low_freq_end=DAY2)
    assert eff['source.gov10y'] == [dict(date=DAY2, gov10y_pct=1.71)]
    assert eff['source.gdp_annual'] == [dict(date='2023-12-31', value=1260582.1, available_at=None)]

    datasets = {
        'liquidity_repo_fixing': [],
        'northbound_turnover': [],
        'swap.mid_history': [],
        'liquidity_shibor3m_swap': [],
        'bond.custody': [],
        'holdings_life': [],
        'holdings_property': [],
        'valuation_marketcap_gdp_monthly': [],
        'cffex_if': [dict(date=DAY1, total_oi=120000, total_volume=80000, total_oi_change=100, front_contract='IF2501', roll_changed=0.0, front_oi=90000, front_volume=60000, front_close=4010.0, front_settlement=4012.0, available_at=None)],
    }
    overlaid = ant_macro.overlay_datasets(tables, datasets, eff, low_freq_end=DAY2)
    assert set(datasets) == set(overlaid)
    assert datasets['northbound_turnover'][0]['sse_turnover'] == pytest.approx(950.0)
    assert datasets['northbound_turnover'][0]['total_turnover'] == pytest.approx(1800.0)
    assert datasets['bond.custody'][0]['custody'] == pytest.approx(160.0)
    assert datasets['valuation_marketcap_gdp_monthly'][0]['ratio'] == pytest.approx(1600000.0 / 1260582.1)

    # cffex 备用行 front_close=None 时 basis_points / roll_changed 显式为 None，不伪造换月或零基差。
    defs = {
        'basis_if': _dataset_definition('basis_if', 'basis_points', {'basis_points': ('基差', '指数点')}),
        'csi300_daily.reference': _dataset_definition('csi300_daily.reference', 'close', {'close': ('收盘', '指数点')}),
    }
    refresh_models.market_models(
        eff, datasets, defs,
        dict(base_date=DAY1, calendars=dict(cn={}, hk={}), closed_dates={}),
        DAY2,
    )
    assert datasets['basis_if'][-1]['front_close'] is None
    assert datasets['basis_if'][-1]['basis_points'] is None
    assert datasets['basis_if'][-1]['roll_changed'] is None

    # 校验非法配对约束会被拦截（负债/债券不得大于总资产）。
    assert not ant_macro._valid_low_freq_bucket({'110112379': 100.0, '176676650': 120.0}, ('110112379', '176676650'))


def test_collection_e2e_backup_fallback_primary_recovery_bond_mtm_and_scheduler(tmp_path, monkeypatch):
    monkeypatch.setenv('FINANCIAL_DATA_API_KEY', KEY)
    sessions = [
        dict(date=(datetime(2024, 12, 23).date() + timedelta(days=i)).isoformat(),
             is_open=((datetime(2024, 12, 23).date() + timedelta(days=i)).weekday() < 5))
        for i in range(10)
    ]
    cal_meta = {
        'kind': 'official-exchange-calendar/v1',
        'coverage_start': '2024-12-01', 'coverage_end': '2025-01-15', 'verified_through': '2025-01-15',
        'method': 'verified_official', 'evidence': [],
    }
    monkeypatch.setattr(collection, 'official_calendar', lambda *_a, **_k: (sessions, cal_meta))
    monkeypatch.setattr(calendars, 'official_calendar', lambda *_a, **_k: (sessions, cal_meta))
    monkeypatch.setattr(calendars, 'last_open_day', lambda _c, end, **_k: max((r['date'] for r in sessions if r['is_open'] and r['date'] <= end), default=end))
    monkeypatch.setattr(collection, 'last_open_day', lambda _c, end, **_k: max((r['date'] for r in sessions if r['is_open'] and r['date'] <= end), default=end))

    idx_fields = {
        'open': ('开盘', '指数点'), 'high': ('最高', '指数点'), 'low': ('最低', '指数点'), 'close': ('收盘', '指数点'),
        'provider_volume': ('成交量', '手'), 'provider_volume_unit': ('单位', '文本'),
    }
    reader = build_reader(tmp_path / 'e2e_store')
    reader.repository.initialize()
    reader.repository.publish(dict(
        schema_version='market-observation/1',
        published_at=datetime.now(timezone.utc).isoformat(),
        boards=[dict(id='liquidity', label='流动性'), dict(id='breadth', label='市场广度')],
        preferences=dict(default_board='liquidity', default_datasets=dict(liquidity='liquidity_repo_fixing', breadth='hkHSI')),
        datasets={
            'liquidity_repo_fixing': admit_dataset(
                reader.objects, _dataset_definition('liquidity_repo_fixing', 'fr007', {'fr007': ('FR007', '%'), 'fdr007': ('FDR007', '%')}, board='liquidity'),
                [dict(date=DAY1, fr007=1.80, fdr007=1.78, available_at=None)], [],
            ),
            'hkHSI': admit_dataset(
                reader.objects, _dataset_definition('hkHSI', 'close', idx_fields, board='breadth'),
                [dict(date=DAY1, open=20000.0, high=20150.0, low=19950.0, close=20100.0, provider_volume=2e5, provider_volume_unit='hand', available_at=None)], [],
            ),
        },
        source_tables={
            'market.hkHSI': reader.objects.put(collection.parquet_bytes([
                dict(date=DAY1, open=20000.0, high=20150.0, low=19950.0, close=20100.0, provider_volume=2e5, provider_volume_unit='hand'),
            ]), kind='standard'),
        },
        # 校验迁移清理：旧版残留游标字段会在新快照发布后自动清除。
        ant_macro_gap_turns={'primary.tencent': True},
        ant_macro_hist_state={'_legacy': {'cursor': DAY1}},
        assets={},
    ), None)

    primary_ok = [False]

    class MixedFetcher:
        def __init__(self, objects, _hosts, *, timeout, budget):
            self.objects, self.budget, self.records = objects, budget, []

        def get(self, url, params=None):
            self.budget.request()
            if not primary_ok[0]:
                raise SourceFailure('source_fetch_failed')
            if 'qt.example' in url:
                body = json.dumps(dict(code=0, data={'hkHSI': dict(day=[[DAY2, '20120.0', '20250.0', '20300.0', '20080.0', '220000']])})).encode('utf8')
            else:
                body = json.dumps([dict(date=DAY2, fr007=1.91, fdr007=1.88)]).encode('utf8')
            sha = self.objects.put(body, kind='raw')
            self.records.append(dict(url=url, method='GET', sha256=sha, retrieved_at=datetime.now(timezone.utc).isoformat()))
            return body

        def post_private_query(self, url, payload, *, observation_date, ant_api_key, ant_error_code=None):
            self.budget.request()
            sha = self.objects.put(encode(payload), kind='standard')
            self.records.append(dict(url=url, method='POST', sha256=sha, retrieved_at=datetime.now(timezone.utc).isoformat()))
            req = payload['requests'][0]
            if req.get('url') == ant_indices.ENDPOINT:
                return json.dumps(_kline_payload([['HSI.HK', f'{DAY2} 00:00:00', 20100.0, 20220.0, 20050.0, 20180.0, None, 4.0e8]]))
            return json.dumps(_macro_payload([[['601220002', DAY2, 1.82], ['601250002', DAY2, 1.79]]]))

        def close(self):
            pass

    from urllib.parse import urlsplit
    monkeypatch.setitem(collection.PARSERS, 'repo_fixing', lambda fetch, source, s, e: {
        'liquidity_repo_fixing': [dict(date=r['date'], fr007=r['fr007'], fdr007=r['fdr007'], available_at=None)
                                  for r in json.loads(fetch.get(source['url']))]
    })

    cfg = dict(
        schema_version='guanheng.observation-sources.v1',
        timeout_seconds=1,
        max_days_per_batch=10,
        allowed_hosts=['qt.example', 'repo.example', urlsplit(ant_indices.URL).hostname],
        models=dict(base_date='2024-12-23', calendars=dict(cn=cal_meta, hk=cal_meta)),
        schedule=dict(timezone='Asia/Shanghai', times=['09:00', '17:30'], poll_seconds=5, date_policy='source-aware-v1'),
        sources=[
            dict(id='primary.tencent', kind='tencent', url='https://qt.example/kline',
                 symbols=['hkHSI'], overlap_days=0, date_policy='hk-closed-day', tables=['market.hkHSI']),
            dict(id='primary.repo', kind='repo_fixing', url='https://repo.example/rf',
                 overlap_days=0, date_policy='cn-closed-day', datasets=['liquidity_repo_fixing']),
            dict(id=ant_indices.SOURCE_ID, kind=ant_indices.KIND, url=ant_indices.URL,
                 symbols=['hkHSI'], history_from='2024-12-27', overlap_days=0,
                 date_policy='cn-closed-day', tables=[ant_indices.TABLE]),
            dict(id=ant_macro.SOURCE_ID, kind=ant_macro.KIND, url=ant_macro.URL,
                 groups=['repo_fixing'], history_from='2024-12-27', overlap_days=0,
                 date_policy='cn-closed-day', tables=[ant_macro.TABLE]),
        ],
        budget=dict(seconds=60, max_requests=20, max_bytes=100000, response_bytes=100000),
        retry_seconds=60,
        max_window_attempts=3,
    )
    collection_config.validate_configuration(cfg)

    # 第1轮：两主源均失败，蚂蚁兜底；原始主表保持纯净，派生数据集采用蚂蚁叠加值。
    res1 = collection.refresh(
        reader, cfg, as_of=DAY2, deadline=monotonic() + 60,
        now=datetime.fromisoformat('2024-12-30T17:40:00+08:00'), fetcher_factory=MixedFetcher,
    )
    assert res1['status'] == 'partial'
    _, snap1 = reader.snapshot()
    assert [r['date'] for r in reader.rows(snap1['source_tables']['market.hkHSI'])] == [DAY1]
    assert snap1['ant_macro_overlay_dates'] == {'liquidity_repo_fixing': [DAY2]}
    assert 'ant_macro_gap_turns' not in snap1 and 'ant_macro_hist_state' not in snap1
    repo_rows1 = reader.rows(snap1['datasets']['liquidity_repo_fixing']['partition'])
    assert [r['fr007'] for r in repo_rows1] == [1.80, 1.82]
    assert 'ant.macro' in [r['source_id'] for r in snap1['datasets']['liquidity_repo_fixing']['definition']['freshness']['source_results']]

    # 第2轮：主源恢复后自动移除旧叠加并采用主源新值，清理 ant_macro_overlay_dates。
    primary_ok[0] = True
    res2 = collection.refresh(
        reader, cfg, as_of=DAY2, deadline=monotonic() + 60,
        now=datetime.fromisoformat('2024-12-30T17:45:00+08:00'), fetcher_factory=MixedFetcher,
    )
    assert res2['status'] == 'success'
    _, snap2 = reader.snapshot()
    assert [r['date'] for r in reader.rows(snap2['source_tables']['market.hkHSI'])] == [DAY1, DAY2]
    assert 'ant_macro_overlay_dates' not in snap2
    assert [r['fr007'] for r in reader.rows(snap2['datasets']['liquidity_repo_fixing']['partition'])] == [1.80, 1.91]

    # history_start 验证与 bond_mtm 缺失修复重算。
    with pytest.raises(ObservationError) as bad_hs:
        collection.refresh(reader, cfg, as_of=DAY2, source_ids=[ant_indices.SOURCE_ID], history_start='2024-12-01', deadline=monotonic() + 60)
    assert bad_hs.value.code == 'invalid_structure_backfill'

    mtm_ds = {bond_mtm.METRIC: [dict(date='2024-01-01', ratio=1.0, anchor_date=None, stock_index_base=None)]}
    mtm_ds['holdings_fund'] = [dict(date='2024-01-01', stock_pct=20.0, bond_pct=60.0, cash_pct=10.0, fund_records=1200)]
    mtm_tables = {
        'market.sh000001': [dict(date='2024-01-01', close=3000.0), dict(date='2024-04-01', close=3100.0)],
        'source.csi_all': [dict(date='2024-01-01', close=4000.0), dict(date='2024-04-01', close=4200.0)],
        bond_mtm.TABLE: [dict(date='2024-01-01', close=200.0), dict(date='2024-04-01', close=205.0)],
    }
    bond_mtm.extend(mtm_tables, mtm_ds, check=lambda: None)
    assert [r['date'] for r in mtm_ds[bond_mtm.METRIC]] == ['2024-01-01', '2024-04-01']

    # 调度心跳公开三类蚂蚁备用源开关。
    from guanheng_app.observation.storage import SnapshotRepository
    with pytest.raises(ValueError):
        SnapshotRepository._scheduler_fields(dict(enabled=True, state='running', phase='waiting', last_heartbeat='x', heartbeat_max_age_seconds=10, schedule={}, error_code=None, ant_indices_enabled='yes'))
    with reader.repository.scheduler_lease() as lease:
        reader.repository.record_scheduler(dict(
            enabled=True, state='running', phase='waiting',
            last_heartbeat=datetime.now(timezone.utc).isoformat(),
            heartbeat_max_age_seconds=65,
            schedule=dict(timezone='Asia/Shanghai', times=['09:00', '17:30']),
            error_code=None,
            ant_bse_pb_enabled=False, ant_indices_enabled=True, ant_macro_enabled=True,
        ), lease=lease)
    st = reader.repository.scheduler_status()
    assert st['ant_indices_enabled'] is True and st['ant_macro_enabled'] is True and st['ant_bse_pb_enabled'] is False


def test_p1_regressions_noncontiguous_gap_gdp_observed_preservation_and_weekly_lineage(tmp_path, monkeypatch):
    monkeypatch.setenv('FINANCIAL_DATA_API_KEY', KEY)
    d1, d2, d3 = '2024-12-24', '2024-12-25', '2024-12-27'

    # 1) P1-1: 指数缺失首尾两天（d1, d3）而中间日 d2 已存，供应商返回完整三日日线须正常接纳并跳过中间原值。
    calls = []

    def handle_gap(request):
        req = json.loads(request.content)['requests'][0]
        p = req['params']
        calls.append((p['start_date'][:10], p['end_date'][:10]))
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(_kline_payload([
            ['1B0300.SH', f'{day} 00:00:00', 3900.0, 3950.0, 3890.0, 3920.0 + i, 1e5, 8e8]
            for i, day in enumerate((d1, d2, d3))
        ])).encode()))

    r_idx = build_reader(tmp_path / 'idx_noncontig')
    f_gap = _fetcher_with_handler(r_idx.objects, handle_gap, max_requests=5)
    src_idx = dict(url=ant_indices.URL, symbols=['sh000300'])
    prev_mid = [dict(date=d2, items=[dict(symbol='sh000300', open=1111.0, high=1112.0, low=1110.0, close=1111.5, volume=5.0, amount=1.0)])]
    rows, missing = ant_indices.collect(f_gap, src_idx, [d1, d2, d3], [], prev_mid)
    f_gap.close()
    assert calls == [(d1, d3)]
    assert missing == 0
    assert [r['date'] for r in rows] == [d1, d3]
    merged_idx = [rows[0], prev_mid[0], rows[1]]
    f_again = _fetcher_with_handler(r_idx.objects, handle_gap, max_requests=5)
    assert ant_indices.collect(f_again, src_idx, [d1, d2, d3], [], merged_idx) == ([], 0)
    f_again.close()
    assert len(calls) == 1

    # 2) P1-2 & P1-3: observed 已有主源行不被 monthly 备用日期误删，且周线数据集正确登记 ant.indices 血缘。
    sessions = [
        dict(date=(datetime(2024, 12, 2).date() + timedelta(days=i)).isoformat(),
             is_open=((datetime(2024, 12, 2).date() + timedelta(days=i)).weekday() < 5))
        for i in range(30)
    ]
    cal_meta = {
        'kind': 'official-exchange-calendar/v1',
        'coverage_start': '2024-11-01', 'coverage_end': '2025-01-15', 'verified_through': '2025-01-15',
        'method': 'verified_official', 'evidence': [],
    }
    monkeypatch.setattr(collection, 'official_calendar', lambda *_a, **_k: (sessions, cal_meta))
    monkeypatch.setattr(calendars, 'official_calendar', lambda *_a, **_k: (sessions, cal_meta))
    monkeypatch.setattr(calendars, 'last_open_day', lambda _c, end, **_k: max((r['date'] for r in sessions if r['is_open'] and r['date'] <= end), default=end))
    monkeypatch.setattr(collection, 'last_open_day', lambda _c, end, **_k: max((r['date'] for r in sessions if r['is_open'] and r['date'] <= end), default=end))

    idx_fields = {
        'open': ('开盘', '指数点'), 'high': ('最高', '指数点'), 'low': ('最低', '指数点'), 'close': ('收盘', '指数点'),
        'provider_volume': ('成交量', '手'), 'provider_volume_unit': ('单位', '文本'),
    }
    weekly_fields = {
        'week_monday': ('周一', '日期'), 'source_sse_date': ('上证日', '日期'),
        'source_hsi_date': ('恒指日', '日期'), 'source_hstech_date': ('恒科日', '日期'),
        'open': ('开盘', '指数点'), 'close': ('收盘', '指数点'), 'high': ('最高', '指数点'), 'low': ('最低', '指数点'),
        'hsi_close': ('恒指收盘', '指数点'), 'hstech_close': ('恒科收盘', '指数点'),
        'hstech_provider_volume': ('恒科量', '手'), 'oversold': ('超卖', '无量纲'), 'pressure': ('压力', '无量纲'),
    }
    research_fields = {
        'pressure': ('压力', '无量纲'), 'repair': ('修复', '无量纲'), 'dual_activity_pressure': ('双活跃压力', '无量纲'),
        'reference': ('上证参考', '指数点'), 'hstech_close': ('恒科收盘', '指数点'), 'hstech_volume': ('恒科量', '手'),
        'a_provider_volume': ('上证量', '手'), 'a_all_volume_field': ('全A成交', '亿元'), 'a_all_activity': ('全A活跃', '倍'),
    }
    cross_fields = {
        f'{p}_{s}': (f'{p}_{s}', '手' if s == 'provider_volume' else '指数点')
        for p in ('a', 'hscei', 'hsi', 'hstech')
        for s in ('close', 'provider_volume', 'activity', 'rebased')
    }
    gdp_fields = {
        'ratio': ('比值', '倍'), 'sh_marketcap_yi': ('沪市', '亿元'), 'sz_marketcap_yi': ('深市', '亿元'),
        'total_marketcap_yi': ('总市值', '亿元'), 'gdp_previous_year_yi': ('上年GDP', '亿元'), 'gdp_year': ('GDP年', '年'),
    }
    reader = build_reader(tmp_path / 'gdp_weekly_lineage')
    reader.repository.initialize()
    open_days = [r['date'] for r in sessions if r['is_open'] and r['date'] <= d3]
    reader.repository.publish(dict(
        schema_version='market-observation/1',
        published_at=datetime.now(timezone.utc).isoformat(),
        boards=[dict(id='breadth', label='市场广度')],
        preferences=dict(default_board='breadth', default_datasets=dict(breadth='system_c.weekly.pressure')),
        datasets={
            'valuation_marketcap_gdp_monthly': admit_dataset(
                reader.objects, _dataset_definition('valuation_marketcap_gdp_monthly', 'ratio', gdp_fields, board='breadth'),
                [], [],
            ),
            'valuation_marketcap_gdp_observed': admit_dataset(
                reader.objects, _dataset_definition('valuation_marketcap_gdp_observed', 'ratio', gdp_fields, board='breadth'),
                [dict(date='2024-11-30', ratio=9.99, available_at=None)], [],
            ),
            'system_c.weekly.oversold': admit_dataset(
                reader.objects, _dataset_definition('system_c.weekly.oversold', 'oversold', weekly_fields, board='breadth'),
                [dict(date='2024-11-29', week_monday='2024-11-25', hsi_close=19500.0, hstech_close=4400.0, hstech_provider_volume=1000.0, oversold=0.1, pressure=0.0, available_at=None)], [],
            ),
            'system_c.weekly.pressure': admit_dataset(
                reader.objects, _dataset_definition('system_c.weekly.pressure', 'pressure', weekly_fields, board='breadth'),
                [dict(date='2024-11-29', week_monday='2024-11-25', hsi_close=19500.0, hstech_close=4400.0, hstech_provider_volume=1000.0, oversold=0.1, pressure=0.0, available_at=None)], [],
            ),
            'system_c.research': admit_dataset(
                reader.objects, _dataset_definition('system_c.research', 'pressure', research_fields, board='breadth'),
                [], [],
            ),
            'crossmarket.hk_a': admit_dataset(
                reader.objects, _dataset_definition('crossmarket.hk_a', 'a_close', cross_fields, board='breadth'),
                [], [],
            ),
        },
        source_tables={
            'market.sh000001': reader.objects.put(collection.parquet_bytes([
                dict(date=day, open=3400.0, high=3410.0, low=3390.0, close=3405.0, provider_volume=100.0, provider_volume_unit='hand')
                for day in open_days
            ]), kind='standard'),
            'market.hkHSI': reader.objects.put(collection.parquet_bytes([
                dict(date=day, open=20000.0, high=20100.0, low=19900.0, close=20050.0, provider_volume=100.0, provider_volume_unit='hand')
                for day in open_days
            ]), kind='standard'),
            'market.hkHSCEI': reader.objects.put(collection.parquet_bytes([
                dict(date=day, open=7200.0, high=7250.0, low=7150.0, close=7220.0, provider_volume=100.0, provider_volume_unit='hand')
                for day in open_days
            ]), kind='standard'),
            'market.hkHSTECH': reader.objects.put(collection.parquet_bytes([
                dict(date=day, open=4500.0, high=4550.0, low=4480.0, close=4520.0, provider_volume=100.0, provider_volume_unit='hand')
                for day in open_days if day < d3
            ]), kind='standard'),
        },
        assets={},
    ), None)

    class BackupOnlyFetcher:
        def __init__(self, objects, _hosts, *, timeout, budget):
            self.objects, self.budget, self.records = objects, budget, []

        def post_private_query(self, url, payload, *, observation_date, ant_api_key, ant_error_code=None):
            self.budget.request()
            sha = self.objects.put(encode(payload), kind='standard')
            self.records.append(dict(url=url, method='POST', sha256=sha, retrieved_at=datetime.now(timezone.utc).isoformat()))
            req = payload['requests'][0]
            if req.get('url') == ant_indices.ENDPOINT:
                return json.dumps(_kline_payload([['HZ2083.HK', f'{d3} 00:00:00', 4510.0, 4560.0, 4490.0, 4555.0, None, 3.0e9]]))
            return json.dumps(_macro_payload([
                [['110112379', '2024-11-30 00:00:00', 1600000.0], ['176676650', '2024-11-30 00:00:00', 350000.0]],
                [['120013414', '2023-12-31 00:00:00', 1260582.1]],
            ]))

        def close(self):
            pass

    from urllib.parse import urlsplit
    cfg = dict(
        schema_version='guanheng.observation-sources.v1',
        timeout_seconds=1,
        max_days_per_batch=30,
        allowed_hosts=[urlsplit(ant_indices.URL).hostname],
        models=dict(base_date='2024-12-02', calendars=dict(cn=cal_meta, hk=cal_meta)),
        schedule=dict(timezone='Asia/Shanghai', times=['09:00', '17:30'], poll_seconds=5, date_policy='source-aware-v1'),
        sources=[
            dict(id=ant_indices.SOURCE_ID, kind=ant_indices.KIND, url=ant_indices.URL,
                 symbols=['hkHSTECH'], history_from=d3, overlap_days=0,
                 date_policy='cn-closed-day', tables=[ant_indices.TABLE]),
            dict(id=ant_macro.SOURCE_ID, kind=ant_macro.KIND, url=ant_macro.URL,
                 groups=['marketcap_gdp'], history_from='2024-11-01', overlap_days=0,
                 date_policy='cn-closed-day', tables=[ant_macro.TABLE]),
        ],
        budget=dict(seconds=60, max_requests=20, max_bytes=100000, response_bytes=100000),
        retry_seconds=60,
        max_window_attempts=3,
    )
    collection_config.validate_configuration(cfg)

    for ts in ('2024-12-27T17:40:00+08:00', '2024-12-27T17:45:00+08:00'):
        res = collection.refresh(reader, cfg, as_of=d3, deadline=monotonic() + 60,
                                 now=datetime.fromisoformat(ts), fetcher_factory=BackupOnlyFetcher)
        assert res['status'] == 'success', (res.get('error_code'), res.get('sources'))
        _, snap = reader.snapshot()
        obs_rows = reader.rows(snap['datasets']['valuation_marketcap_gdp_observed']['partition'])
        assert [r for r in obs_rows if r['date'] == '2024-11-30'][0]['ratio'] == pytest.approx(9.99)
        assert 'valuation_marketcap_gdp_observed' not in snap.get('ant_macro_overlay_dates', {})
        assert 'valuation_marketcap_gdp_monthly' in snap.get('ant_macro_overlay_dates', {})
        ant_idx_parent = set(snap['source_table_parents'][ant_indices.TABLE])
        for ds_key in ('system_c.weekly.oversold', 'system_c.weekly.pressure'):
            meta = snap['datasets'][ds_key]
            assert 'ant.indices' in [r['source_id'] for r in meta['definition']['freshness']['source_results']]
            assert ant_idx_parent <= set(meta['parents'])
            assert reader.rows(meta['partition'])[-1]['hstech_close'] == pytest.approx(4555.0)

    # Round-2 P1-1: 回退较早 as_of 时 preserved_macro_overlay 不覆盖同日主源 observed。
    res_earlier = collection.refresh(
        reader, cfg, as_of='2024-12-20', deadline=monotonic() + 60,
        now=datetime.fromisoformat('2024-12-27T17:50:00+08:00'), fetcher_factory=BackupOnlyFetcher,
    )
    assert res_earlier['status'] == 'success'
    _, snap_earlier = reader.snapshot()
    obs_rows_earlier = reader.rows(snap_earlier['datasets']['valuation_marketcap_gdp_observed']['partition'])
    assert [r for r in obs_rows_earlier if r['date'] == '2024-11-30'][0]['ratio'] == pytest.approx(9.99)


def test_round2_p1_cffex_spot_lineage_and_bond_mtm_preserve(tmp_path, monkeypatch):
    from guanheng_app.observation import bond_mtm

    monkeypatch.setenv('FINANCIAL_DATA_API_KEY', 'test-ant-key')
    day = '2024-12-27'
    sessions = [dict(date='2024-12-26', is_open=True), dict(date=day, is_open=True)]
    cal_meta = {
        'kind': 'official-exchange-calendar/v1',
        'coverage_start': '2024-12-01', 'coverage_end': '2025-01-15', 'verified_through': '2025-01-15',
        'method': 'verified_official', 'evidence': [],
    }
    monkeypatch.setattr(collection, 'official_calendar', lambda *_a, **_k: (sessions, cal_meta))
    monkeypatch.setattr(calendars, 'official_calendar', lambda *_a, **_k: (sessions, cal_meta))
    monkeypatch.setattr(calendars, 'last_open_day', lambda _c, end, **_k: max((r['date'] for r in sessions if r['is_open'] and r['date'] <= end), default=end))
    monkeypatch.setattr(collection, 'last_open_day', lambda _c, end, **_k: max((r['date'] for r in sessions if r['is_open'] and r['date'] <= end), default=end))

    cffex_fields = {
        'close': ('主连收盘', '指数点'), 'open_interest': ('持仓量', '手'),
        'front_close': ('近月收盘', '指数点'), 'front_contract': ('近月合约', '合约代码'),
        'spot_close': ('现货收盘', '指数点'), 'basis_points': ('基差点数', '指数点'),
        'basis_pct': ('基差率', '%'), 'roll_changed': ('换月', '无量纲'),
        'reference': ('现货收盘', '指数点'), 'sse_reference': ('上证参考', '指数点'),
    }
    csi_fields = {
        'open': ('开盘', '指数点'), 'high': ('最高', '指数点'), 'low': ('最低', '指数点'), 'close': ('收盘', '指数点'),
        'provider_volume': ('成交量', '手'), 'provider_volume_unit': ('单位', '文本'),
    }
    reader = build_reader(tmp_path / 'cffex_lineage')
    reader.repository.initialize()
    reader.repository.publish(dict(
        schema_version='market-observation/1',
        published_at=datetime.now(timezone.utc).isoformat(),
        boards=[dict(id='breadth', label='市场广度')],
        preferences=dict(default_board='breadth', default_datasets=dict(breadth='cffex_if')),
        datasets={
            'cffex_if': admit_dataset(
                reader.objects, _dataset_definition('cffex_if', 'open_interest', cffex_fields, board='breadth'),
                [dict(date='2024-12-26', close=3900.0, open_interest=100000, available_at=None),
                 dict(date=day, close=3950.0, open_interest=101000, available_at=None)],
                [],
            ),
            'basis_if': admit_dataset(
                reader.objects, _dataset_definition('basis_if', 'basis_points', cffex_fields, board='breadth'),
                [], [],
            ),
            'csi300_daily.reference': admit_dataset(
                reader.objects, _dataset_definition('csi300_daily.reference', 'close', csi_fields, board='breadth'),
                [], [],
            ),
        },
        source_tables={
            'market.sh000001': reader.objects.put(collection.parquet_bytes([
                dict(date='2024-12-26', open=3400.0, high=3410.0, low=3390.0, close=3405.0, provider_volume=100.0, provider_volume_unit='hand'),
                dict(date=day, open=3410.0, high=3420.0, low=3400.0, close=3415.0, provider_volume=100.0, provider_volume_unit='hand'),
            ]), kind='standard'),
            'market.sh000300': reader.objects.put(collection.parquet_bytes([
                dict(date='2024-12-26', open=3900.0, high=3910.0, low=3890.0, close=3905.0, provider_volume=100.0, provider_volume_unit='hand'),
            ]), kind='standard'),
        },
        assets={},
    ), None)

    class Only300Fetcher:
        def __init__(self, objects, _hosts, *, timeout, budget):
            self.objects, self.budget, self.records = objects, budget, []

        def post_private_query(self, url, payload, *, observation_date, ant_api_key, ant_error_code=None):
            self.budget.request()
            self.records.append(dict(url=url, method='POST', sha256=self.objects.put(encode(payload), kind='standard'),
                                      retrieved_at=datetime.now(timezone.utc).isoformat()))
            return json.dumps(_kline_payload([['1B0300.SH', f'{day} 00:00:00', 3940.0, 3960.0, 3930.0, 3955.0, 1e5, 8e8]]))

        def close(self):
            pass

    from urllib.parse import urlsplit
    cfg = dict(
        schema_version='guanheng.observation-sources.v1',
        timeout_seconds=1, max_days_per_batch=30,
        allowed_hosts=[urlsplit(ant_indices.URL).hostname],
        models=dict(base_date='2024-12-26', calendars=dict(cn=cal_meta)),
        schedule=dict(timezone='Asia/Shanghai', times=['09:00', '17:30'], poll_seconds=5, date_policy='source-aware-v1'),
        sources=[dict(id=ant_indices.SOURCE_ID, kind=ant_indices.KIND, url=ant_indices.URL,
                      symbols=['sh000300'], history_from=day, overlap_days=0,
                      date_policy='cn-closed-day', tables=[ant_indices.TABLE])],
        budget=dict(seconds=60, max_requests=10, max_bytes=100000, response_bytes=100000),
        retry_seconds=60, max_window_attempts=3,
    )
    res = collection.refresh(reader, cfg, as_of=day, deadline=monotonic() + 60,
                             now=datetime.fromisoformat('2024-12-27T17:40:00+08:00'), fetcher_factory=Only300Fetcher)
    assert res['status'] == 'success', (res.get('error_code'), res.get('sources'))
    _, snap = reader.snapshot()
    meta = snap['datasets']['cffex_if']
    assert 'ant.indices' in [r['source_id'] for r in meta['definition']['freshness']['source_results']]
    assert reader.rows(meta['partition'])[-1]['spot_close'] == pytest.approx(3955.0)

    # Round-2 P1-3: bond_mtm.extend 在输入暂缺时保留已发布计算行，有效输入恢复后可重算覆盖。
    published_calc = dict(date='2024-12-20', bond_mtm45=101.2, anchor_period='2024Q3',
                          anchor_date='2024-09-30', model_eligible_date='2024-11-14',
                          bond_index_value=110.0, bond_index_base=100.0, stock_index_base=4000.0,
                          csi_all_reference=4100.0, reference=3400.0, available_at=None)
    ds = {'holdings_fund': [], bond_mtm.METRIC: [dict(published_calc)]}
    tbls = {bond_mtm.TABLE: [dict(date='2024-12-20', close=110.0)], 'source.csi_all': [], 'market.sh000001': []}
    bond_mtm.extend(tbls, ds, check=lambda: None)
    assert [r['date'] for r in ds[bond_mtm.METRIC]] == ['2024-12-20']
    assert ds[bond_mtm.METRIC][0]['bond_mtm45'] == pytest.approx(101.2)


