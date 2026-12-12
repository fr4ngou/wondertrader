"""经过 SDK、mTLS 和 Agent 源回调验证全推隔离，回归正式文件发布边界。"""
from contextlib import ExitStack, closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import grpc
import pytest

from .test_contract import (ADAPTER, AgentChannel, Client, CODE, DEFAULTS, OPEN, accounts, common,
                            credentials, hist, market, ref, serve)
from history.bars import Bar as SourceBar, HistoryResult, SHANGHAI, expected_recent
from proxy.collection_archive import Bar, label, publish_day, take_day
from proxy.collection_profile import collection_profile, collection_symbols
from proxy.identity import activate, initialize, issue


def start(stack, root, profile, **overrides):
    root.mkdir()
    channel = AgentChannel(profile, ADAPTER)
    identity = str(uuid4())
    fingerprint = credentials(lambda name, data: (root/name).write_bytes(data), identity)
    config = dict(DEFAULTS, channel={'profile': profile}, clients={fingerprint: dict(client_id=identity,
                  bindings=[], writes_enabled=False, download=True)}, endpoint='127.0.0.1:0',
                  source_id=str(uuid4()), workers=5, page_size=8, max_page_tokens=10, page_ttl_seconds=10,
                  rpc_timeout_seconds=2, quote_poll_seconds=.01)
    config.update(overrides)
    port = stack.enter_context(serve(root, config, channel))
    (root/'client.id').write_text(identity)
    path = root/'client-active.json'
    path.write_text(json.dumps(dict(endpoint=f'127.0.0.1:{port}', timeout_ms=2000,
                    **{key: str(root/name) for key,name in (('ca_file', 'ca.pem'), ('cert_file', 'client.pem'),
                        ('key_file', 'client.key'), ('client_id_file', 'client.id'))})))
    return stack.enter_context(closing(Client(path))), channel


def request(sdk, *codes):
    return market.SetSubscriptionRequest(subscription=market.Subscription(subscription_id=str(uuid4()),
        revision=1, client_id=sdk.identity), instruments=[common.Instrument(stock_code=code) for code in codes])


def next_ticks(stream):
    return next(frame.batch for frame in stream if frame.HasField('batch') and frame.batch.ticks)


def test_dynamic_directory_frozen_pages_membership_and_source_identity(tmp_path):
    base = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
    profile = collection_profile(base)
    assert 'symbols' not in profile['collection'] and collection_symbols(profile) == frozenset()
    with pytest.raises(ValueError):
        collection_symbols(dict(profile, writes_enabled=True))
    with pytest.raises(ValueError):
        collection_symbols(dict(profile, collection={'markets': ['SH', 'SZ', 'BJ'], 'products': ['ETF']}))
    with ExitStack() as stack:
        sdk, source = start(stack, tmp_path/'capture', profile)
        runtime = sdk.reference.GetRuntimeInfo(ref.RuntimeInfoRequest(), timeout=2)
        assert runtime.role == 'collection' and not runtime.HasField('account')
        assert 'ListInstruments' in runtime.operations and not runtime.instrument_version
        with pytest.raises(grpc.RpcError) as denied:
            sdk.market.GetSnapshot(market.GetSnapshotRequest(instruments=[common.Instrument(stock_code=CODE)]),
                                   timeout=2)
        assert denied.value.code() == grpc.StatusCode.PERMISSION_DENIED
        terminal = source.terminal
        terminal.sectors['沪深A股'] += ['000001.SZ', '430001.BJ']
        terminal.instruments['000001.SZ'] = dict(InstrumentID='000001', ExchangeID='SZ',
            OpenDate=19910403, ExpireDate=99999999, ProductType=-1, IsTrading=False)
        terminal.instruments[CODE] = dict(InstrumentID='510300', ExchangeID='SH', OpenDate=20120528,
            ExpireDate=20270105)
        terminal.is_suspended_stock = Mock(side_effect=lambda code, mode: True if (code, mode) == (CODE, 1) else None)
        first = sdk.reference.ListInstruments(ref.ListInstrumentsRequest(page_size=1), timeout=2)
        stock, = first.instruments
        assert stock.product_type == 'STOCK' and stock.listing_day == 19910403
        assert not stock.is_trading and not stock.HasField('is_suspended') and not stock.HasField('delisting_day')
        assert first.next_page_token
        terminal.sectors['沪深ETF'].append('159915.SZ')
        updated = sdk.reference.ListInstruments(ref.ListInstrumentsRequest(), timeout=2)
        assert [i.instrument.stock_code for i in updated.instruments] == ['000001.SZ', '159915.SZ', CODE]
        assert updated.instrument_version != first.instrument_version
        req = ref.ListInstrumentsRequest(page_size=1, page_token=first.next_page_token)
        second = sdk.reference.ListInstruments(req, timeout=2)
        etf, = second.instruments
        assert etf.product_type == 'ETF' and etf.is_suspended and etf.delisting_day == 20270105
        assert second.instrument_version == first.instrument_version and not second.next_page_token
        assert sdk.reference.GetRuntimeInfo(ref.RuntimeInfoRequest(), timeout=2).instrument_version == updated.instrument_version
        req.page_size = 2
        with pytest.raises(grpc.RpcError) as denied:
            sdk.reference.ListInstruments(req, timeout=2)
        assert denied.value.code() == grpc.StatusCode.PERMISSION_DENIED
        terminal.instruments[CODE]['ExchangeID'] = 'SZ'
        with pytest.raises(grpc.RpcError) as malformed:
            sdk.reference.ListInstruments(ref.ListInstrumentsRequest(), timeout=2)
        assert malformed.value.code() == grpc.StatusCode.DATA_LOSS


def test_dynamic_capture_two_clients_live_addition_and_removal(tmp_path):
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()))
    pair, remote = tmp_path/'capture', tmp_path/'other'
    with ExitStack() as stack:
        sdk, source = start(stack, pair, profile)
        issue(pair, initialize(remote), remote/'issued.pem')
        port = int(json.loads((pair/'client-active.json').read_bytes())['endpoint'].split(':')[-1])
        other = stack.enter_context(closing(Client(activate(remote, remote/'issued.pem', pair/'ca.pem',
                                                            '127.0.0.1', port))))
        terminal = source.terminal
        terminal.subscribe_whole_quote = Mock(return_value=1)
        terminal.unsubscribe_quote = Mock()
        page = sdk.reference.ListInstruments(ref.ListInstrumentsRequest(page_size=1), timeout=2)
        with pytest.raises(grpc.RpcError) as denied:
            other.reference.ListInstruments(ref.ListInstrumentsRequest(page_size=1,
                                            page_token=page.next_page_token), timeout=2)
        assert denied.value.code() == grpc.StatusCode.PERMISSION_DENIED
        first = sdk.market.SetSubscription(request(sdk, CODE), timeout=2)
        # 代码外观合法但未被终端列为 ETF，不能据此授权，也不能干扰现有订阅。
        new = '159915.SZ'
        with pytest.raises(grpc.RpcError) as denied:
            other.market.SetSubscription(request(other, new), timeout=2)
        assert denied.value.code() == grpc.StatusCode.PERMISSION_DENIED
        terminal.sectors['沪深ETF'].append(new)
        second = other.market.SetSubscription(request(other, new), timeout=2)
        streams = []
        for client, key in ((sdk, first), (other, second)):
            stream = client.market.WatchTicks(market.WatchTicksRequest(subscription=key), timeout=3)
            stack.callback(stream.cancel)
            streams.append(stream)
            baseline = next(stream).batch
            assert baseline.snapshot_complete and not baseline.ticks
        terminal.subscribe_whole_quote.assert_called_once()
        markets, callback = terminal.subscribe_whole_quote.call_args.args
        assert markets == ['SH', 'SZ']
        callback({CODE: terminal.tick, new: terminal.tick, '000001.SZ': {'malformed': True}})
        for stream, code in zip(streams, [CODE, new]):
            assert [t.instrument.stock_code for t in next_ticks(stream).ticks] == [code]
        sdk.market.CloseSubscription(first, timeout=2)
        terminal.unsubscribe_quote.assert_not_called()
        callback({CODE: {'malformed': True}, new: terminal.tick})
        assert next_ticks(streams[1]).ticks[0].instrument.stock_code == new
        other.market.CloseSubscription(second, timeout=2)
        terminal.unsubscribe_quote.assert_called_once_with(1)
        assert sdk.reference.GetRuntimeInfo(ref.RuntimeInfoRequest(), timeout=2).role == 'collection'


def test_dynamic_directory_spans_multiple_shm_reads_and_rejects_conflicts(tmp_path):
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()))
    with ExitStack() as stack:
        sdk, source = start(stack, tmp_path/'capture', profile, page_size=512, rpc_timeout_seconds=10)
        source.terminal.sectors['沪深A股'] = [f'{600000 + n}.SH' for n in range(7000)]
        source.terminal.sectors['沪深ETF'] += ['520550.SH', '530060.SH']
        page = sdk.reference.ListInstruments(ref.ListInstrumentsRequest(), timeout=10)
        codes = [row.instrument.stock_code for row in page.instruments]
        version = page.instrument_version
        while page.next_page_token:
            page = sdk.reference.ListInstruments(ref.ListInstrumentsRequest(page_token=page.next_page_token), timeout=2)
            assert page.instrument_version == version
            codes.extend(row.instrument.stock_code for row in page.instruments)
        assert codes == sorted(source.terminal.sectors['沪深A股'] + source.terminal.sectors['沪深ETF'])
        source.terminal.sectors['沪深A股'].append(CODE)
        with pytest.raises(grpc.RpcError) as conflict:
            sdk.reference.ListInstruments(ref.ListInstrumentsRequest(), timeout=2)
        assert conflict.value.code() == grpc.StatusCode.DATA_LOSS
        source.terminal.sectors['沪深A股'] = ['000001.SZ']
        source.terminal.instruments[CODE] = dict(InstrumentID='510300', ExchangeID='SH', ProductType=1)
        with pytest.raises(grpc.RpcError) as conflict:
            sdk.market.SetSubscription(request(sdk, CODE), timeout=2)
        assert conflict.value.code() == grpc.StatusCode.DATA_LOSS
        assert not source.terminal.handles


def test_dynamic_history_rejects_during_session_and_serializes_after_close(tmp_path):
    from proxy import services

    class Clock(datetime):
        hour_now = 10

        @classmethod
        def now(cls, tz):
            return cls(2024, 1, 4, cls.hour_now, tzinfo=tz)

    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()))
    entered, resume = threading.Event(), threading.Event()
    with ExitStack() as stack, patch.object(services, 'datetime', Clock):
        sdk, source = start(stack, tmp_path/'capture', profile)
        req = hist.QueryBarsRequest(period=hist.BAR_PERIOD_MINUTE, adjustment=hist.ADJUSTMENT_RAW,
                                    query=dict(instrument=dict(stock_code=CODE),
                                               range=dict(start_ms=OPEN, end_ms=OPEN+120000)))
        with pytest.raises(grpc.RpcError) as closed:
            sdk.history.QueryBars(req, timeout=2)
        assert closed.value.code() == grpc.StatusCode.FAILED_PRECONDITION
        assert not source.terminal.reads
        Clock.hour_now = 16
        normal = source.terminal.get_market_data_ex

        def slow_read(**kwargs):
            entered.set()
            assert resume.wait(2)
            return normal(**kwargs)

        source.terminal.get_market_data_ex = slow_read
        first = sdk.history.QueryBars.future(req, timeout=3)
        try:
            assert entered.wait(1)
            with pytest.raises(grpc.RpcError) as busy:
                sdk.history.QueryBars(req, timeout=1)
            assert busy.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
        finally:
            resume.set()
        assert len(first.result().bars) == 2


def test_full_feed_and_business_subscriptions_are_independent(tmp_path):
    base = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
    other = '159915.SZ'
    with ExitStack() as stack:
        business, bsource = start(stack, tmp_path/'business', base)
        capture, csource = start(stack, tmp_path/'capture', collection_profile(base, [CODE, other]))
        csource.terminal.subscribe_whole_quote = Mock(return_value=1)
        csource.terminal.unsubscribe_quote = Mock()
        with pytest.raises(grpc.RpcError) as denied:
            capture.market.SetSubscription(request(capture, CODE), timeout=2)
        assert denied.value.code() == grpc.StatusCode.PERMISSION_DENIED
        with pytest.raises(grpc.RpcError) as trade:
            capture.accounts.GetAccount(accounts.AccountRequest(binding_id='b'), timeout=2)
        assert trade.value.code() == grpc.StatusCode.UNIMPLEMENTED
        bkey = business.market.SetSubscription(request(business, CODE), timeout=2)
        ckey = capture.market.SetSubscription(request(capture, CODE, other), timeout=2)
        markets, callback = csource.terminal.subscribe_whole_quote.call_args.args
        assert markets == ['SH', 'SZ']
        bstream = business.market.WatchTicks(market.WatchTicksRequest(subscription=bkey), timeout=3)
        cstream = capture.market.WatchTicks(market.WatchTicksRequest(subscription=ckey), timeout=3)
        stack.callback(bstream.cancel)
        stack.callback(cstream.cancel)
        assert next(bstream).batch.snapshot_complete
        baseline = next(cstream).batch
        assert baseline.snapshot_complete and not baseline.ticks
        callback({CODE: [dict(csource.terminal.tick, lastPrice=3.5)], other: csource.terminal.tick})
        bsource.terminal.push_tick()
        published = next_ticks(cstream)
        assert [(tick.instrument.stock_code, tick.last) for tick in published.ticks] == [(CODE, 3.5), (other, 2.1)]
        assert [(tick.instrument.stock_code, tick.last) for tick in next_ticks(bstream).ticks] == [(CODE, 2.1)]
        capture.market.CloseSubscription(ckey, timeout=2)
        csource.terminal.unsubscribe_quote.assert_called_once_with(1)
        bsource.terminal.push_tick()
        assert next_ticks(bstream).ticks[0].instrument.stock_code == CODE


def test_overflow_invalidates_only_capture_cursor(tmp_path):
    base = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
    profile = dict(collection_profile(base, [CODE]), max_quote_events=1)
    with ExitStack() as stack:
        sdk, source = start(stack, tmp_path/'capture', profile)
        source.terminal.subscribe_whole_quote = Mock(return_value=1)
        source.terminal.unsubscribe_quote = Mock()
        key = sdk.market.SetSubscription(request(sdk, CODE), timeout=2)
        stream = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=key), timeout=3)
        stack.callback(stream.cancel)
        before = next(stream).batch.cursor
        _, callback = source.terminal.subscribe_whole_quote.call_args.args
        callback({CODE: [source.terminal.tick, source.terminal.tick]})
        with pytest.raises(grpc.RpcError) as exc:
            for _ in stream:
                pass
        assert exc.value.code() == grpc.StatusCode.OUT_OF_RANGE
        stale = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=key, after_cursor=before), timeout=2)
        with pytest.raises(grpc.RpcError) as exc:
            next(stale)
        assert exc.value.code() == grpc.StatusCode.OUT_OF_RANGE


def test_capture_burst_preserves_order_and_business_query(tmp_path):
    base = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
    total = 1536
    with ExitStack() as stack:
        sdk, source = start(stack, tmp_path/'capture', collection_profile(base, [CODE]), quote_poll_count=512)
        business, _ = start(stack, tmp_path/'business', base)
        source.terminal.subscribe_whole_quote = Mock(return_value=1)
        source.terminal.unsubscribe_quote = Mock()
        key = sdk.market.SetSubscription(request(sdk, CODE), timeout=2)
        stream = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=key), timeout=5)
        stack.callback(stream.cancel)
        assert next(stream).batch.snapshot_complete
        _, callback = source.terminal.subscribe_whole_quote.call_args.args
        raw = [dict(source.terminal.tick, time=source.terminal.tick['time'] + i) for i in range(total)]
        callback({CODE: raw})
        snapshot = business.market.GetSnapshot(market.GetSnapshotRequest(
            instruments=[common.Instrument(stock_code=CODE)]), timeout=2)
        assert snapshot.ticks[0].instrument.stock_code == CODE
        actual = []
        while len(actual) < total:
            actual.extend(tick.time_ms for tick in next_ticks(stream).ticks)
        assert actual == [row['time'] for row in raw]


@pytest.mark.parametrize('symbols', [[CODE], None], ids=['legacy', 'dynamic'])
def test_capture_history_uses_its_own_source_after_close(tmp_path, symbols):
    from proxy import services

    class ClosedMarket(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2024, 1, 4, 16, tzinfo=tz)

    base = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
    with ExitStack() as stack, patch.object(services, 'datetime', ClosedMarket):
        sdk, source = start(stack, tmp_path/'capture', collection_profile(base, symbols))
        source.terminal.missing = True
        req = hist.QueryBarsRequest(period=hist.BAR_PERIOD_MINUTE, adjustment=hist.ADJUSTMENT_RAW,
                                    query=dict(instrument=dict(stock_code=CODE),
                                               range=dict(start_ms=OPEN, end_ms=OPEN+120000)))
        page = sdk.history.QueryBars(req, timeout=2)
        assert len(page.bars) == 2 and not page.info.gaps
        assert len(source.terminal.downloads) == 1
        req.query.instrument.stock_code = '159915.SZ'
        with pytest.raises(grpc.RpcError) as exc:
            sdk.history.QueryBars(req, timeout=2)
        assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED


class Files:
    def read(self, path):
        data = path.read_bytes() if path.exists() else b''
        return [Bar.from_buffer_copy(data[offset:offset+88]) for offset in range(0, len(data), 88)]

    def publish(self, path, rows, _period):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b''.join(map(bytes, rows)))


def test_archive_checks_marker_and_preserves_previous_file_on_missing_source(tmp_path):
    workspace, final = tmp_path/'stage', tmp_path/'published'
    workspace.mkdir()
    final.mkdir()
    source = SimpleNamespace(query=Mock())
    day = 20261209
    with pytest.raises(ValueError, match='归档完成标记'):
        publish_day(Files(), source, workspace, final, day, [CODE])
    (workspace/'marker.ini').write_text('[markers]\nSD0930=20261209\n')
    relative = Path('his/min1/SSE/510300.dsb')
    codec = Files()
    old = Bar(date=20261208, time=3712081500, open=1, high=1, low=1, close=1)
    codec.publish(final/relative, [old], 'm1')
    before = (final/relative).read_bytes()
    source.query.return_value = HistoryResult((), 'qmt', False)
    assert take_day(codec, source, workspace, final, day, CODE, 'm1') == (False, None)
    assert (final/relative).read_bytes() == before

    start = datetime(2026, 12, 9, tzinfo=SHANGHAI)
    times = expected_recent([day], 'm1', start, start + timedelta(days=1), 240)
    auction = times[0] - timedelta(minutes=1)
    source.query.return_value = HistoryResult(tuple(SourceBar(stamp, 2, 2, 2, 2, 100, 200)
                                                     for stamp in (auction, *times)), 'qmt', True, 'source-v1')
    assert take_day(codec, source, workspace, final, day, CODE, 'm1') == (True, 'source-v1')
    assert [row.time for row in codec.read(final/relative)] == [old.time, *(label(t, 'm1')[1] for t in times)]
    first = (final/relative).read_bytes()
    take_day(codec, source, workspace, final, day, CODE, 'm1')
    assert (final/relative).read_bytes() == first


def test_archive_retry_completes_only_pending_periods(tmp_path):
    stage, final = tmp_path/'stage', tmp_path/'final'
    stage.mkdir()
    day = 20261209
    (stage/'marker.ini').write_text(f'[markers]\nSD0930={day}\n')
    affected = {'m5'}

    def history(_code, period, start, end, *, as_of):
        if period in affected:
            return HistoryResult((), 'qmt', False)
        stamps = expected_recent([day], period, start, as_of, {'m1': 240, 'm5': 48, 'd1': 1}[period])
        return HistoryResult(tuple(SourceBar(t, 2, 2, 2, 2, 12, 24) for t in stamps), 'qmt', True, 'v1')

    source = SimpleNamespace(query=Mock(side_effect=history))
    first = publish_day(Files(), source, stage, final, day, [CODE])
    assert first['state'] == 'pending' and first['failures'] == {f'{CODE}/m5': 'source_incomplete'}
    receipt = final / f'qmt-archive-{day}.json'
    assert json.loads(receipt.read_bytes())['state'] == 'pending'
    affected.clear()
    source.query.reset_mock()
    second = publish_day(Files(), source, stage, final, day, [CODE])
    assert second['state'] == 'published' and len(second['finished']) == 3
    assert second['source_versions'] == {f'{CODE}/{period}': 'v1' for period in ('m1', 'm5', 'd1')}
    assert [call.args[1] for call in source.query.call_args_list] == ['m5']
    assert json.loads(receipt.read_bytes())['state'] == 'published'
    source.query.reset_mock()
    publish_day(Files(), source, stage, final, day, [CODE], refresh=True)
    assert source.query.call_count == 3


def test_prepare_native_factory_uses_private_staging_and_capture_credentials(tmp_path, monkeypatch):
    import os
    from datetime import time

    monkeypatch.syspath_prepend(str(ADAPTER.parents[1] / 'apps/guanheng_manager'))
    from guanheng_manager import collection

    client, plugins = tmp_path/'fullpush', tmp_path/'plugins'
    client.mkdir()
    plugins.mkdir()
    paths = {key: str(client/key) for key in ('cert_file', 'ca_file', 'key_file', 'client_id_file')}
    for name in paths.values():
        Path(name).touch()
    (client/'client.json').write_text(json.dumps(dict(paths, endpoint='localhost:18444')))
    windows = os.name == 'nt'
    parser_name = 'ParserQmtProxy.dll' if windows else 'libParserQmtProxy.so'
    trader = 'TraderQmtProxy.dll' if windows else 'libTraderQmtProxy.so'
    binary = 'QuoteFactory.exe' if windows else 'QuoteFactory'
    helper = 'WtDtHelper.dll' if windows else 'libWtDtHelper.so'
    for filename in (parser_name, trader, helper, 'WtDataStorage.dll' if windows else 'libWtDataStorage.so'):
        (plugins/filename).touch()
    (plugins/binary).write_bytes(b'collector from the plugin runtime')
    contracts = tmp_path/'contracts.json'
    contracts.write_text(json.dumps({'SSE': {'510300': {'product': 'ETF'}}, 'SZSE': {}}))
    cfg = dict(storage_root=str(tmp_path), receipts_dir='', client_config=str(client / 'client.json'))
    work, job, _ = collection.locations(cfg)
    job.mkdir(parents=True)
    calendar = {'version': 'v1', 'calendar_weekday_closures': {'SH': [20261209], 'SZ': [20261209]}}
    spec = dict(binaries=plugins, data_helper=plugins/helper, contracts=contracts, archive_after=time(16, 45))
    with patch('guanheng_manager.instrument_scope.verified_scope', return_value=(json.loads(contracts.read_bytes()), 'v1', {})):
        manifest = collection._manifest(cfg, spec, 20261210, calendar)
    collection._prepare(cfg, spec, manifest, calendar)
    template = (collection.ROOT / 'dist/QuoteFactory/statemonitor.yaml').read_bytes()
    before, section = template.split(b'SD0930:', 1)
    expected = before + b'SD0930:' + section.replace(b'proctime: 1600', b'proctime: 1645', 1)
    assert (job / 'statemonitor.yaml').read_bytes() == expected
    native = json.loads((job/'dtcfg.json').read_bytes())
    parser, = native['parsers']
    assert parser['module'] == 'ParserQmtProxy' and parser['code'] == 'SSE.510300'
    assert parser['proxy']['endpoint'] == 'localhost:18444'
    assert parser['proxy']['cert_file'] == str(client/'cert_file')
    assert native['writer']['path'] == str(work/'market')
    assert '20261209' in json.loads((job/'holidays.json').read_bytes())['CHINA']
    assert (job/'parsers'/parser_name).is_file() and not (job/trader).exists()
    assert (job/binary).read_bytes() == b'collector from the plugin runtime'

    # The manager must retry pending days and skip already published matching manifests.
    with patch('proxy.collection_archive.archived_through', return_value=manifest['day']), \
            patch('sdk.python_client.Client'), patch('proxy.collection_archive.Dsb'), \
            patch('proxy.collection_archive.publish_day', return_value={'state': 'published', 'failures': {}}) as publish:
        receipt = tmp_path / 'history' / 'qmt-archive-20261210.json'
        receipt.write_text(json.dumps({'state': 'pending', 'manifest_version': manifest['version']}))
        assert collection.archived(cfg, spec)
        assert publish.call_args.kwargs['manifest_version'] == manifest['version']
        receipt.write_text(json.dumps({'state': 'published', 'manifest_version': manifest['version']}))
        assert not collection.archived(cfg, spec)
        publish.assert_called_once()
