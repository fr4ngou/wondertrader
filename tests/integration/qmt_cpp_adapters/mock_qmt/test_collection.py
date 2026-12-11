"""经过 SDK、mTLS 和 Agent 源回调验证全推隔离，回归正式文件发布边界。"""
from contextlib import ExitStack, closing
from datetime import datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import grpc
import pytest

from .test_contract import ADAPTER, AgentChannel, Client, CODE, DEFAULTS, OPEN, accounts, common, credentials, hist, market, serve
from history.bars import Bar as SourceBar, HistoryResult, SHANGHAI, expected_recent
from proxy.collection_archive import Bar, label, publish_day, take_day
from proxy.collection_profile import collection_profile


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


def test_capture_history_uses_its_own_source_after_close(tmp_path):
    from proxy import services

    class ClosedMarket(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2024, 1, 4, 16, tzinfo=tz)

    base = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
    with ExitStack() as stack, patch.object(services, 'datetime', ClosedMarket):
        sdk, source = start(stack, tmp_path/'capture', collection_profile(base, [CODE]))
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
    from manager.collection import pending_days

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
    assert pending_days({'archive': final}, tmp_path, day) == [day]
    affected.clear()
    source.query.reset_mock()
    second = publish_day(Files(), source, stage, final, day, [CODE])
    assert second['state'] == 'published' and len(second['finished']) == 3
    assert second['source_versions'] == {f'{CODE}/{period}': 'v1' for period in ('m1', 'm5', 'd1')}
    assert [call.args[1] for call in source.query.call_args_list] == ['m5']
    assert pending_days({'archive': final}, tmp_path, day) == []
    source.query.reset_mock()
    publish_day(Files(), source, stage, final, day, [CODE], refresh=True)
    assert source.query.call_count == 3


def test_prepare_native_factory_uses_private_staging_and_capture_credentials(tmp_path):
    from manager import collection, network

    pair, plugins = tmp_path/'pair', tmp_path/'plugins'
    pair.mkdir()
    plugins.mkdir()
    paths = {key: key for key in ('cert_file', 'ca_file', 'key_file', 'client_id_file')}
    for name in paths.values():
        (pair/name).touch()
    (pair/'client.json').write_text(json.dumps(dict(paths, endpoint='localhost:1')))
    for filename in ('ParserQmtProxy.dll', 'QmtProxySdk.dll', 'TraderQmtProxy.dll', 'WtDtHelper.dll',
                     'QuoteFactory.exe', 'WtDataStorage.dll'):
        (plugins/filename).touch()
    (plugins/'QuoteFactory.exe').write_bytes(b'collector from the plugin runtime')
    contracts = tmp_path/'contracts.json'
    contracts.write_text(json.dumps({'SSE': {'510300': {'product': 'ETF'}}, 'SZSE': {}}))
    cfg = dict(pair=pair, work=tmp_path/'work', archive=tmp_path/'history', adapters=plugins,
               data_helper=plugins/'WtDtHelper.dll', contracts=contracts, symbols={CODE}, holidays=[20261209])
    with patch.object(network, 'settings', return_value={'server': 'localhost', 'port': 18444}):
        job = collection.prepare(cfg)
    native = json.loads((job/'dtcfg.json').read_bytes())
    parser, = native['parsers']
    assert parser['module'] == 'ParserQmtProxy' and parser['code'] == 'SSE.510300'
    assert parser['proxy']['endpoint'] == 'localhost:18444'
    assert parser['proxy']['cert_file'] == str(pair/'cert_file')
    assert native['writer']['path'] == str(cfg['work']/'market')
    assert '20261209' in json.loads((job/'holidays.json').read_bytes())['CHINA']
    assert (job/'parsers/ParserQmtProxy.dll').is_file() and not (job/'TraderQmtProxy.dll').exists()
    assert (job/'QuoteFactory.exe').read_bytes() == b'collector from the plugin runtime'
