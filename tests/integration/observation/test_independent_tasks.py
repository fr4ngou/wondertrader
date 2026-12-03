"""验证独立来源登记、日期合并和任务间故障隔离。"""

from dataclasses import replace
from datetime import datetime
from io import BytesIO
from zipfile import ZipFile

import httpx
import pytest

from guanheng_app.observation.simple_config import ObservationConfig
from guanheng_app.observation.simple_http import SimpleHttpClient
from guanheng_app.observation.simple_store import SimpleObservationReader, SimpleStore
from guanheng_app.observation.task_runner import TaskRunner
from guanheng_app.observation.tasks import build_tasks, common
from guanheng_app.observation.tasks.eastmoney_disclosures import report_rows
from guanheng_app.observation.tasks.etf_and_cap import SSE, SZSE
from guanheng_app.observation.tasks.common import merge_rows


def test_empty_directory_catalog_and_task_ownership(tmp_path):
    """空根目录立即返回完整看板契约，任务写入职责唯一。"""
    store = SimpleStore(tmp_path)
    config = ObservationConfig(tmp_path)
    specs = build_tasks(store, config)
    catalog = SimpleObservationReader(store).catalog()
    assert len(catalog['boards']) == 26
    assert len(catalog['datasets']) == 85
    assert catalog['preferences']['default_datasets']['etf_flow'] == 'etf_flow.512890'
    owned = [key for spec in specs for key in spec.dataset_ids]
    assert len(owned) == len(set(owned))
    assert {item['id'] for item in catalog['datasets']} <= set(owned)
    assert len(specs) > 20
    version = store.catalog_version()
    build_tasks(store, config)
    assert store.catalog_version() == version


def test_catalog_recovers_revision_after_meta_replace(tmp_path, monkeypatch):
    """目录 JSON 已替换、SQLite 尚未提交时，启动续登原修订。"""
    store = SimpleStore(tmp_path)
    config = ObservationConfig(tmp_path)

    def fail_commit(*_):
        """模拟元数据原子替换后中断。"""
        raise RuntimeError('目录状态写入中断')

    with monkeypatch.context() as scoped:
        scoped.setattr(store, '_save_state', fail_commit)
        with pytest.raises(RuntimeError):
            build_tasks(store, config)
    original = store.metadata.read_bytes()
    assert store.catalog_version() == '0'
    build_tasks(store, config)
    assert store.metadata.read_bytes() == original
    catalog = SimpleObservationReader(store).catalog()
    assert catalog['snapshot_id'] == '1'
    assert len(catalog['datasets']) == 85


def test_recent_events_use_default_calendar_in_fresh_store(tmp_path):
    """空库启动后，盘后事件可以直接用内置交易日窗口显示。"""
    store = SimpleStore(tmp_path)
    build_tasks(store, ObservationConfig(tmp_path))
    store.write_dataset('structure.broker_heat', [{'date': '2026-12-02', 'event_code': 1}])
    reader = SimpleObservationReader(store)
    metadata = store.read_catalog_meta()
    marker = metadata['datasets']['structure.broker_heat']['definition']['event_markers']['values'][0]
    states = reader.recent_events(metadata, as_of=datetime.fromisoformat('2026-12-03T16:00:00+08:00'))
    assert states['structure.broker_heat'] == {
        'state': 'incomplete', 'events': [{'date': '2026-12-02', 'label': marker['label']}]}


def test_merge_revises_supplied_fields_and_keeps_existing_dates():
    """修订只应用已收到的字段，其他日期和同日已知输入继续保留。"""
    old = [{'date': '2026-12-01', 'close': 2.0, 'basis': 1.5}, {'date': '2026-12-02', 'close': 2.3}]
    new = [{'date': '2026-12-01', 'close': 2.1, 'basis': None}, {'date': '2026-12-03', 'close': 2.5}]
    assert merge_rows(old, new) == [
        {'date': '2026-12-01', 'close': 2.1, 'basis': 1.5}, old[-1], new[-1]]


def xlsx_fixture(dates):
    """以深交所导出的四列构造最小 XLSX。"""
    rows = [['日期', '基金代码', '基金简称', '基金规模(份)']]
    rows.extend([day, code, 'ETF', str(amount)]
                for day, amount in dates.items() for code in ('159949', '159781'))
    body = []
    for index, row in enumerate(rows, 1):
        cells = ''.join(f'<c r="{col}{index}" t="inlineStr"><is><t>{value}</t></is></c>'
                        for col, value in zip('ABCD', row))
        body.append(f'<row r="{index}">{cells}</row>')
    stream = BytesIO()
    with ZipFile(stream, 'w') as archive:
        namespace = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
        archive.writestr('xl/worksheets/sheet1.xml',
                         f'<worksheet xmlns="{namespace}"><sheetData>{"".join(body)}</sheetData></worksheet>')
    return stream.getvalue()


def test_etf_public_partial_failure_keeps_dates_and_previous_values(tmp_path, monkeypatch):
    """上交所单日拦截时仍发布两市已计算日期和深交所较晚结果。"""
    dates = {'2026-11-30': 10_000, '2026-12-01': 20_000, '2026-12-02': 35_000, '2026-12-03': 40_000}

    def response(request):
        """上交所 403、深交所 XLSX 和腾讯原始 K 线共用同一公开入口。"""
        url = str(request.url).split('?')[0]
        if url == SSE:
            day = request.url.params['STAT_DATE']
            if day == '2026-12-03':
                return httpx.Response(403)
            return httpx.Response(200, json={'pageHelp': {'pageCount': 1}, 'result': [
                dict(STAT_DATE=day, SEC_CODE=code, TOT_VOL=str(dates[day]/10000))
                for code in ('512890', '510050', '510300', '588000')]})
        if url == SZSE:
            assert request.url.params['txtStart'] == '2026-11-30'
            assert request.url.params['txtEnd'] == '2026-12-03'
            return httpx.Response(200, content=xlsx_fixture(dates))
        assert url == common.TENCENT
        symbol = request.url.params['param'].split(',')[0]
        days = [[day, '2', '2.5', '2.7', '2', '20000'] for day in dates]
        return httpx.Response(200, json={'data': {symbol: {'day': days}}})

    monkeypatch.setattr(common, 'SimpleHttpClient',
                        lambda *args, **kwargs: SimpleHttpClient(*args, **kwargs, transport=httpx.MockTransport(response)))
    store = SimpleStore(tmp_path)
    store.write_dataset('etf_flow.512890', [dict(date='2026-12-03', shares=100_000, close=2.5, flow=.001)])
    config = ObservationConfig(tmp_path, start_date='2026-12-01', end_date='2026-12-03')
    runner = TaskRunner(store, config, build_tasks(store, config))
    try:
        run = runner.run_one('etf_flow')
        assert run['status'] == 'partial'
        assert '403' in run['error_summary']
        sh = store.read_table('etf_flow.512890').to_pylist()
        sz = store.read_table('etf_flow.159949').to_pylist()
        assert [row['date'] for row in sh] == list(dates)[1:]
        assert sh[-1]['flow'] == .001
        assert sh[-2]['flow'] == pytest.approx(.000375)
        assert sz[-1]['flow'] == pytest.approx(.000125)
        assert store.task_runs()[0]['status'] == 'partial'
    finally:
        runner.close()


def test_registered_task_failure_isolation(tmp_path):
    """一个任务报错时，其余登记任务的模拟结果都独立写入原子文件。"""
    store = SimpleStore(tmp_path)
    config = ObservationConfig(tmp_path, max_workers=6)
    specs = build_tasks(store, config)

    def failed():
        """模拟一个来源在返回结果前失败。"""
        raise ValueError('样本源失败')

    def observed(spec):
        """保留生产注册表的任务和表归属，提供可写入的样本。"""
        return {key: [dict(date='2026-12-02', sample=1)] for key in spec.dataset_ids}

    scheduled = [replace(spec, run_fn=failed if i == 0 else lambda spec=spec: observed(spec))
                 for i, spec in enumerate(specs)]
    runner = TaskRunner(store, config, scheduled)
    try:
        rows = runner.run_all()
        assert rows[0]['status'] == 'error'
        assert '样本源失败' in rows[0]['error_summary']
        assert len(rows) > 21
        assert all(row['status'] == 'ok' for row in rows[1:])
        assert len(store.task_runs()) == len(rows)
        for spec in specs[1:]:
            for key in spec.dataset_ids:
                assert store.read_table(key).to_pylist() == [dict(date='2026-12-02', sample=1)]
        assert not list(store.directory.glob('*.tmp'))
    finally:
        runner.close()


def test_report_pagination_accepts_changed_count():
    """跨页出现新的公告时保留已读页，继续接纳当前页。"""
    def response(request):
        """第二页的总量与第一页不同，日期窗口保持一致。"""
        page = int(request.url.params['pageNumber'])
        data = dict(count=500+page, pages=2, data=[dict(DATE=f'2026-12-0{page}', value=page)])
        return httpx.Response(200, json=dict(result=data))

    with SimpleHttpClient(transport=httpx.MockTransport(response)) as client:
        rows = report_rows(client, 'sample', '2026-12-01', '2026-12-02', date_field='DATE')
    assert [item['value'] for item in rows] == [1, 2]


def test_late_day_stays_in_next_window(tmp_path):
    """较晚日期先到时，下一轮仍重查已缺的前一个交易日。"""
    store = SimpleStore(tmp_path)
    store.write_dataset('example', [dict(date='2026-12-01', value=1), dict(date='2026-12-03', value=3)])
    config = ObservationConfig(tmp_path, end_date='2026-12-03', overlap_days=2)
    days, first = common.window(store, config, ('example',))
    assert first == '2026-12-01'
    assert days == ['2026-12-01', '2026-12-02', '2026-12-03']


def test_reference_close_uses_last_actual_price_on_weekend(monkeypatch):
    """公告交易截止日为周六时使用此前最近的实际收盘。"""
    def close_prices(client, symbol, first, cutoff):
        assert cutoff == '2026-10-31'
        assert first == '2026-10-01'
        return {'2026-10-29': 15.0, '2026-10-30': 16.2}

    monkeypatch.setattr(common, 'closes', close_prices)
    assert common.reference_close(None, 'sz300096', '2026-10-31') == 16.2


def test_breadth_reads_only_configured_plain_daily_root(tmp_path, monkeypatch):
    """两个配置根的同日 Parquet 分别决定实际广度，公开通道无需启用。"""
    import pyarrow as pa
    import pyarrow.parquet as pq
    from guanheng_app.observation.tasks import ashare_daily

    def unavailable(*args, **kwargs):
        pytest.fail('已配置的本地日线应足以完成该日计算')

    monkeypatch.setattr(ashare_daily, 'bs_batch', unavailable)
    day = '2026-12-02'
    for index, closing in enumerate((9.0, 12.0)):
        root = tmp_path / str(index)
        daily = root / 'daily'
        daily.mkdir(parents=True)
        rows = [dict(date=day, code=code, close=closing if code == 'bj.920021' else 11.0,
                     preclose=10.0, volume=20, amount=200.0, turn=0.1,
                     tradestatus='1', pbMRQ=1.1, peTTM=12.0)
                for code in ('sh.600000', 'sz.000002', 'bj.920021')]
        pq.write_table(pa.Table.from_pylist(rows), daily / (day + '.parquet'))
        output = root / 'output'
        config = ObservationConfig(output, wt_daily_root=daily, start_date=day, end_date=day)
        target = SimpleStore(output)
        with_runner = TaskRunner(target, config, build_tasks(target, config))
        try:
            run = with_runner.run_one('ashare_breadth')
            assert run['status'] == 'partial'  # 单日样本不足以预热 MSI。
            assert target.read_table('breadth.shsz')['advancing_count'].to_pylist() == [2]
            assert target.read_table('breadth.ashare')['advancing_count'].to_pylist() == [2 + index]
        finally:
            with_runner.close()

def test_ipo_window_keeps_trade_date_when_index_quote_is_missing(tmp_path, monkeypatch):
    """科创 50 缺收盘当天不能产出指标，但公告仍归正确交易日。"""
    from guanheng_app.observation.tasks import structure_and_supply as source

    target = SimpleStore(tmp_path)
    config = ObservationConfig(tmp_path)
    sessions = ['2026-11-27', '2026-11-30', '2026-12-01', '2026-12-02']
    monkeypatch.setattr(source.ipo_supply, 'PERIOD', 2)
    monkeypatch.setattr(source, 'window', lambda *args, **kw: (sessions, '2026-12-01'))
    monkeypatch.setattr(source, 'closes', lambda *args: {'2026-11-30': 1000.0, '2026-12-02': 1010.0})

    def reductions(http, days, previous):
        """披露计价查窗包含行情缺失的 12 月 1 日。"""
        assert days == sessions[1:] and previous == sessions[0]
        return dict.fromkeys(days, 1e8)

    def buyback(http, store, days, errors):
        """回购采集范围包含周末，且只按所确认的公告金额汇总。"""
        assert days == ['2026-11-28', '2026-11-29', *sessions[1:]]
        amounts = dict.fromkeys(days, 1e8)
        return amounts, [dict(date=day, amount_cny=value) for day, value in amounts.items()]

    monkeypatch.setattr(source, 'ipo_amounts', lambda http, days: dict.fromkeys(days, 2e8))
    monkeypatch.setattr(source, 'reduction_amounts', reductions)
    monkeypatch.setattr(source, 'buyback_amounts', buyback)
    runner = TaskRunner(target, config, build_tasks(target, config))
    try:
        result = runner.run_one('ipo_supply')
        assert result['status'] == 'partial'
        row, = target.read_table('structure.ipo_supply').to_pylist()
        assert row['date'] == '2026-12-02' and row['ratio'] == 3
    finally:
        runner.close()


def test_adjusted_quotes_follow_tencent_fund_contract():
    """ETF 无复权序列时，腾讯仍在复权查询中返回 day。"""

    def respond(request):
        assert request.url.params['param'].endswith(',qfq')
        return httpx.Response(200, json={'data': {'sh512880': {
            'day': [['2026-12-03', '1.25', '1.29', '1.31', '1.24', '100']]
        }}})

    with SimpleHttpClient(transport=httpx.MockTransport(respond)) as client:
        rows = common.quotes(client, 'sh512880', '2026-12-03', '2026-12-03', adjusted=True)
    assert rows[0]['close'] == 1.29


def test_eastmoney_quote_has_public_referer():
    """东财备用源收到行情页 Referer 与原前复权参数。"""

    def respond(request):
        assert request.headers['Referer'] == 'https://quote.eastmoney.com/'
        assert request.url.params['fqt'] == '1'
        return httpx.Response(200, json={'data': {'klines': ['2026-12-03,1.25,1.29,1.31,1.24,100,200']}})

    with SimpleHttpClient(transport=httpx.MockTransport(respond)) as client:
        rows = common.eastmoney_quotes(client, 'sh512880', '2026-12-03', '2026-12-03', adjusted=True)
    assert rows[0]['close'] == 1.29


def test_csindex_pdf_falls_back_to_range_chunks_on_timeout():
    """完整读取中证日报超时时自动切换 HTTP Range 分片下载。"""
    from guanheng_app.observation.tasks.etf_and_cap import CSI_REPORT, fetch_pdf

    payload = b'%PDF-1.4\n' + (b'0123456789abcdef' * 3)
    range_headers = []

    def respond(request):
        rng = request.headers.get('Range')
        if rng is None:
            raise httpx.ReadTimeout('read timed out', request=request)
        range_headers.append(rng)
        assert rng.startswith('bytes=')
        start_str, end_str = rng[6:].split('-')
        start = int(start_str)
        end = min(int(end_str), len(payload) - 1)
        chunk = payload[start:end + 1]
        return httpx.Response(
            206,
            content=chunk,
            headers={'Content-Range': f'bytes {start}-{start + len(chunk) - 1}/{len(payload)}'},
        )

    url = CSI_REPORT.format('20261202')
    with SimpleHttpClient(transport=httpx.MockTransport(respond)) as client:
        got = fetch_pdf(client, url, chunk_size=16)
    assert got == payload
    assert range_headers == ['bytes=0-15', 'bytes=16-31', 'bytes=32-47', 'bytes=48-63']


def test_reconstruct_qfq_and_shared_daily_cache(tmp_path, monkeypatch):
    """验证除权比值前复权推算与同目录共享日线缓存避免重复拉取 BaoStock。"""
    import pyarrow as pa
    import pyarrow.parquet as pq
    from guanheng_app.observation.tasks import ashare_daily

    # 2026-12-02 发生 2 拆 1：前日原始收 20.0，次日交易所前收 10.0、收 10.5
    qfq = ashare_daily.reconstruct_qfq({
        'sh.600000': {
            '2026-12-01': (20.0, 20.0),
            '2026-12-02': (10.5, 10.0),
        }
    })
    assert qfq['sh.600000']['2026-12-02'] == pytest.approx(10.5)
    assert qfq['sh.600000']['2026-12-01'] == pytest.approx(10.0)

    store = SimpleStore(tmp_path)
    day = '2026-12-03'
    cache_dir = tmp_path / 'daily_cache'
    cache_dir.mkdir(parents=True)
    cached_rows = [dict(date=day, code=c, close=11.0, preclose=10.0, volume=100, amount=1100.0,
                        turn=1.0, tradestatus='1', pbMRQ=1.2, peTTM=12.0)
                   for c in ('sh.600000', 'sz.000002', 'bj.920000')]
    pq.write_table(pa.Table.from_pylist(cached_rows), cache_dir / f'{day}.parquet')
    (cache_dir / 'pools.json').write_text(
        __import__('json').dumps({
            'tag': day,
            'shsz': {'sh.600000': ['2020-01-01', ''], 'sz.000002': ['2020-01-01', '']},
            'bse': {'bj.920000': ['2020-01-01', '']},
        }),
        encoding='utf-8',
    )

    def fail_bs(*_args, **_kwargs):
        pytest.fail('命中共享日线缓存后不应再次调用 BaoStock')

    monkeypatch.setattr(ashare_daily, 'bs_batch', fail_bs)
    seen = []
    errors = ashare_daily.ao_day(None, ObservationConfig(tmp_path), [day],
                                 lambda d, rows, members, prov: seen.append((d, len(rows), len(members), prov)),
                                 store=store)
    assert errors == []
    assert seen == [(day, 3, 3, 'BaoStock')]


def test_closes_falls_back_to_sina_when_tencent_501_and_eastmoney_disconnect():
    """腾讯返回 501 且东财断连时，未复权收盘价自动回退新浪日线。"""
    def respond(request):
        url = str(request.url).split('?')[0]
        if url == common.TENCENT:
            return httpx.Response(501)
        if url == common.EASTMONEY_KLINE:
            raise httpx.RemoteProtocolError('Server disconnected without sending a response.', request=request)
        assert url == common.SINA_KLINE
        return httpx.Response(200, json=[
            {'day': '2026-12-02', 'open': '4.1', 'high': '4.2', 'low': '4.0', 'close': '4.151', 'volume': '100'},
            {'day': '2026-12-03', 'open': '4.1', 'high': '4.2', 'low': '4.0', 'close': '4.129', 'volume': '120'},
        ])

    with SimpleHttpClient(transport=httpx.MockTransport(respond)) as client:
        prices = common.closes(client, 'sh510300', '2026-12-02', '2026-12-03', adjusted=False)
    assert prices == {'2026-12-02': 4.151, '2026-12-03': 4.129}


def test_write_cached_day_normalizes_mixed_baostock_and_bse_types(tmp_path):
    """共享缓存写入同时包含 BaoStock 字符串与北交所浮点/整数/空值时统一落盘并可读。"""
    from guanheng_app.observation.tasks import ashare_daily

    store = SimpleStore(tmp_path)
    day = '2026-12-03'
    mixed = [
        dict(date=day, code='sh.600000', close='10.35', preclose='10.20', volume='532203', amount='5500000.0', turn='0.18', tradestatus='1'),
        dict(date=day, code='bj.920000', close=11.0, preclose=10.5, volume=100, amount=None, turn=None, tradestatus='1'),
    ]
    ashare_daily._write_cached_day(store, day, mixed)
    loaded = ashare_daily._read_cached_day(store, day)
    assert [row['code'] for row in loaded] == ['sh.600000', 'bj.920000']
    assert loaded[1]['close'] == '11.0' and loaded[1]['amount'] == ''
