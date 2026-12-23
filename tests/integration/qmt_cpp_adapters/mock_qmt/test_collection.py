"""经过 SDK、mTLS 和 Agent 源回调验证全推隔离，回归正式文件发布边界。"""
from contextlib import ExitStack, closing
from datetime import date, datetime, time, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from itertools import count
import json
from pathlib import Path
import os
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import grpc
import pytest
from google.protobuf.json_format import ParseDict

from .test_contract import (ADAPTER, AgentChannel, Client, CODE, DAY, DEFAULTS, OPEN, accounts, common,
                            credentials, hist, market, ref, serve)
from .mock_terminal import Frame, MIDNIGHT
from history.bars import Bar as SourceBar, HistoryResult, HistorySource, SHANGHAI, expected_recent, milliseconds
from history.factors import FIRST_DAY, query_events, revisions, wt_document
from proxy.collection_archive import Bar, label, publish_day, take_day, verified_bars
from history.bars import BAR_METADATA
from proxy.collection_profile import HISTORY_BUSY, collection_profile, collection_symbols
from proxy.identity import activate, initialize, issue
from agent.market import _pb_TickBatch
from proxy.market import _validate_ticks
from shm.channel import SourceError, quote_rows


def test_capture_tick_batch_preserves_levels_presence_and_integer_precision():
    tick = dict(instrument={'stock_code': CODE}, time_ms=OPEN, trading_day=DAY,
                volume=2**54 + 1, amount=123.4, last=2.3, open=2.2, high=2.4, low=2.1,
                previous_close=2, source_stock_status=0,
                bids={'levels': [dict(price=2.3 - i/100, quantity=i+1) for i in range(5)]},
                asks={'levels': []})
    payload = dict(ticks=[tick, dict(instrument=tick['instrument'], time_ms=OPEN+1)])
    result = market.TickBatch.FromString(_pb_TickBatch(payload))
    assert result == ParseDict(payload, market.TickBatch())
    assert result.ticks[0].HasField('asks') and result.ticks[0].HasField('source_stock_status')
    assert not result.ticks[1].HasField('asks') and not result.ticks[1].HasField('source_stock_status')


@pytest.mark.parametrize('invalid', [
    dict(instrument={'stock_code': 'bad'}), dict(time_ms=0), dict(volume=-1), dict(volume=2**64),
    dict(time_ms=True), dict(volume=False), dict(source_stock_status=True), dict(trading_day=False),
    dict(bids={'levels': [{'quantity': True}]}), dict(asks={'levels': {}}), dict(asks={'levels': ''}),
    dict(bids={'levels': [None]}), dict(unknown=0),
])
def test_capture_invalid_tick_is_data_loss(invalid):
    row = dict(instrument={'stock_code': CODE}, time_ms=OPEN)
    import time as clock
    with closing(AgentChannel(dict(operations=['PollQuotes'], collection={'symbols': [CODE]}), ADAPTER)) as env:
        env.start()
        env.namespace['_native'].events.extend([row, {**row, **invalid}])
        with pytest.raises(SourceError) as error:
            result = env.call('PollQuotes', {'count': 2}, clock.monotonic()+2)
            _validate_ticks(quote_rows(result, True))
        assert error.value.code == 'DATA_LOSS'


def start(stack, root, profile, **overrides):
    root.mkdir()
    channel = AgentChannel(profile, ADAPTER)
    identity = str(uuid4())
    fingerprint = credentials(lambda name, data: (root/name).write_bytes(data), identity)
    config = dict(DEFAULTS, channel={'profile': profile}, clients={fingerprint: dict(client_id=identity,
                  bindings=[], writes_enabled=False)}, endpoint='127.0.0.1:0',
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


def test_collection_factor_events_and_incremental_wt_publication(tmp_path):
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()), [CODE])
    code = 'SSE.ETF.510300'
    first = datetime.fromtimestamp(OPEN / 1000, SHANGHAI).date()
    second = first + timedelta(days=1)
    with ExitStack() as stack, patch('proxy.services.datetime', wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 12, 14, 8, 30, tzinfo=SHANGHAI)
        sdk, agent = start(stack, tmp_path/'factors', profile, page_size=1)
        assert len(query_events(sdk, code, FIRST_DAY, second)[0]) == 2
        initial, errors = revisions(sdk, [code], {}, first)
        assert not errors
        assert wt_document(initial)['SSE']['ETF.510300'][0]['factor'] == 1.5
        updated, errors = revisions(sdk, [code], initial, second)
        assert not errors
        assert [row['factor'] for row in wt_document(updated)['SSE']['ETF.510300']] == [1.5, 3.]
        assert wt_document(updated, int(first.strftime('%Y%m%d'))) == wt_document(initial)
        with pytest.raises(grpc.RpcError) as denied:
            query_events(sdk, 'SZSE.STK.000001', FIRST_DAY, first)
        assert denied.value.code() == grpc.StatusCode.PERMISSION_DENIED
        clock.now.return_value = clock.now.return_value.replace(hour=10)
        old, errors = revisions(sdk, [code], updated, second + timedelta(days=1))
        assert not errors and old[code]['through'] > updated[code]['through']
        agent.terminal.get_divid_factors = Mock(side_effect=RuntimeError('source unavailable'))
        unchanged, errors = revisions(sdk, [code], old, second + timedelta(days=2))
        assert unchanged == old and errors
        agent.terminal.get_divid_factors.assert_called()


def test_dynamic_collection_factor_capability_matches_pair(tmp_path):
    base = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
    current = collection_profile(base)
    legacy = dict(current, operations=[op for op in current['operations'] if op != 'QueryAdjustmentFactors'])
    with ExitStack() as stack, patch('proxy.services.datetime', wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 12, 14, 16, tzinfo=SHANGHAI)
        old, _ = start(stack, tmp_path/'old', legacy)
        new, _ = start(stack, tmp_path/'new', current)
        day = datetime.fromtimestamp(OPEN / 1000, SHANGHAI).date()
        with pytest.raises(grpc.RpcError) as denied:
            query_events(old, 'SSE.ETF.510300', FIRST_DAY, day)
        assert denied.value.code() == grpc.StatusCode.PERMISSION_DENIED
        info = new.reference.GetRuntimeInfo(ref.RuntimeInfoRequest(), timeout=2)
        assert 'QueryAdjustmentFactors' in info.operations and 'GetTradingDays' in info.operations
        assert info.role == 'collection' and not info.HasField('account')
        clock.now.return_value = clock.now.return_value.replace(hour=11)
        assert query_events(new, 'SSE.ETF.510300', FIRST_DAY, day)[0]


def next_ticks(stream):
    return next(frame.batch for frame in stream if frame.HasField('batch') and frame.batch.ticks)


@pytest.mark.parametrize('unknown_expiry', [
    99999999, 10000991, '10011011', 10111111, 19700101, 20260230, 19901231, '未知',
])
def test_dynamic_directory_frozen_pages_membership_and_source_identity(tmp_path, unknown_expiry):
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
            OpenDate=19910403, ExpireDate=unknown_expiry, ProductType=-1, IsTrading=False)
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
        terminal.instruments[CODE]['ExpireDate'] = 20260230
        verified = sdk.reference.ListInstruments(ref.ListInstrumentsRequest(), timeout=2)
        etf = next(item for item in verified.instruments if item.instrument.stock_code == CODE)
        assert etf.listing_day == 20120528 and not etf.HasField('delisting_day')
        terminal.instruments[CODE]['ExpireDate'] = 20270105
        terminal.instruments[CODE]['ExchangeID'] = 'SZ'
        with pytest.raises(grpc.RpcError) as malformed:
            sdk.reference.ListInstruments(ref.ListInstrumentsRequest(), timeout=2)
        assert malformed.value.code() == grpc.StatusCode.DATA_LOSS


@pytest.mark.parametrize('new', ['159915.SZ', '550001.SH'])
def test_dynamic_capture_two_clients_live_addition_and_removal(tmp_path, new):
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


def test_bad_quote_isolated_within_batch_and_collection_records_gap(tmp_path):
    from agent.market import Source, SourceFault

    class StubTerminal:
        def __init__(self):
            self.callback = None
            self.sectors = {'沪深A股': ['000001.SZ'], '沪深ETF': [CODE]}
            self.instruments = {
                CODE: dict(InstrumentID='510300', ExchangeID='SH', InstrumentName='沪深300ETF'),
                '000001.SZ': dict(InstrumentID='000001', ExchangeID='SZ', InstrumentName='平安银行'),
            }

        def get_stock_list_in_sector(self, sector):
            return list(self.sectors[sector])

        def get_instrument_detail(self, code):
            return dict(self.instruments[code])

        def subscribe_whole_quote(self, markets, callback):
            self.callback = callback
            return 1

        def subscribe_quote(self, code, callback=None, **_kwargs):
            self.callback = callback
            return 1

        def unsubscribe_quote(self, _handle):
            return None

    valid_row = dict(time=OPEN, lastPrice=4.25, open=4.20, high=4.26, low=4.19, lastClose=4.20,
                     volume=200, amount=850.0,
                     bidPrice=[4.24, 0.0, 4.22], bidVol=[100, 50, 10],
                     askPrice=[4.26, 0.0, 4.28], askVol=[80, 20, 10])
    bad_row = dict(valid_row, lastPrice=-1)

    cfg = {'operations': ['SetSymbols', 'PollQuotes'], 'max_quote_events': 32, 'tick_volume_scale': 1}
    # 即使仍有正常报价，下一次轮询也要上报缺口。
    coll_term = StubTerminal()
    coll = Source(coll_term, dict(cfg, collection={'markets': ['SH', 'SZ']}), {})
    coll.call('SetSymbols', {'codes': [], 'markets': ['SH', 'SZ']})
    coll_term.callback({CODE: [bad_row, valid_row]})
    first = coll.call('PollQuotes', {'count': 8})
    assert len(first['ticks']) == 1
    assert first['ticks'][0]['bids']['levels'] == [{'price': 4.24, 'quantity': 100}]
    assert first['ticks'][0]['asks']['levels'] == [{'price': 4.26, 'quantity': 80}]
    next_valid = dict(valid_row, time=OPEN + 3000)
    coll_term.callback({CODE: [next_valid]})
    with pytest.raises(SourceFault) as gap:
        coll.call('PollQuotes', {'count': 8})
    assert gap.value.args == ('CAPTURE_ROW_GAP',)
    after_gap = coll.call('PollQuotes', {'count': 8})
    assert len(after_gap['ticks']) == 1 and after_gap['ticks'][0]['time_ms'] == OPEN + 3000

    # 非采集模式：单条坏行情同样不拖掉同批有效报价，且不触发整批清空/OUT_OF_RANGE。
    live_term = StubTerminal()
    live = Source(live_term, cfg, {})
    live.call('SetSymbols', {'codes': [CODE]})
    live_term.callback({CODE: [bad_row, valid_row]})
    second = live.call('PollQuotes', {'count': 8})
    assert len(second['ticks']) == 1
    assert live.call('PollQuotes', {'count': 8})['ticks'] == []


def test_capture_gap_preserves_buffered_quotes_and_cursor(tmp_path):
    base = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
    profile = collection_profile(base, [CODE])
    with ExitStack() as stack:
        sdk, source = start(stack, tmp_path/'capture', profile, quote_poll_count=1)
        source.terminal.subscribe_whole_quote = Mock(return_value=1)
        source.terminal.unsubscribe_quote = Mock()
        key = sdk.market.SetSubscription(request(sdk, CODE), timeout=2)
        stream = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=key, accept_capture_gaps=True), timeout=5)
        stack.callback(stream.cancel)
        before = next(stream).batch.cursor
        _, callback = source.terminal.subscribe_whole_quote.call_args.args
        row = source.terminal.tick
        callback({CODE: [row, dict(row, time=row['time'] + 1, lastPrice=-1), dict(row, time=row['time'] + 2)]})
        batches = (frame.batch for frame in stream if frame.HasField('batch'))
        first, gap, last = [next(batches) for _ in range(3)]
        assert [batch.cursor[:16] for batch in (first, gap, last)] == [before[:16]] * 3
        assert before < first.cursor < gap.cursor < last.cursor
        assert first.ticks[0].time_ms == row['time']
        assert gap.capture_gap and not gap.ticks
        assert last.ticks[0].time_ms == row['time'] + 2

        legacy = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=key, after_cursor=before), timeout=5)
        stack.callback(legacy.cancel)
        assert next_ticks(legacy).cursor == first.cursor
        with pytest.raises(grpc.RpcError) as error:
            next_ticks(legacy)
        assert error.value.code() == grpc.StatusCode.OUT_OF_RANGE


def test_dynamic_directory_spans_multiple_shm_reads_and_rejects_conflicts(tmp_path):
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()))
    with ExitStack() as stack:
        sdk, source = start(stack, tmp_path/'capture', profile, page_size=512, rpc_timeout_seconds=10)
        source.terminal.sectors['沪深A股'] = [f'{600000 + n}.SH' for n in range(7000)]
        source.terminal.sectors['沪深ETF'] += ['520550.SH', '530060.SH', '550001.SH']
        page = sdk.reference.ListInstruments(ref.ListInstrumentsRequest(), timeout=10)
        codes = [row.instrument.stock_code for row in page.instruments]
        version = page.instrument_version
        while page.next_page_token:
            page = sdk.reference.ListInstruments(ref.ListInstrumentsRequest(page_token=page.next_page_token), timeout=2)
            assert page.instrument_version == version
            codes.extend(row.instrument.stock_code for row in page.instruments)
        assert codes == sorted(source.terminal.sectors['沪深A股'] + source.terminal.sectors['沪深ETF'])
        # 同码同时出现在沪深A股与沪深ETF板块仍须触发 DATA_LOSS 冲突校验。
        source.terminal.sectors['沪深A股'].append(CODE)
        with pytest.raises(grpc.RpcError) as conflict:
            sdk.reference.ListInstruments(ref.ListInstrumentsRequest(), timeout=2)
        assert conflict.value.code() == grpc.StatusCode.DATA_LOSS
        # 明确的非目标代码（北交所/B 股/老封基）与带 ProductType 的合约按过滤跳过，允许过滤后空页继续翻页。
        skipped = [f'{n:06}.SZ' for n in range(2, 258)]
        for code in skipped:
            source.terminal.instruments[code] = dict(InstrumentID=code[:6], ExchangeID='SZ', ProductType=1)
        source.terminal.sectors['沪深A股'] = skipped + ['000301.SZ', '900001.SH', '430001.BJ']
        source.terminal.sectors['沪深ETF'] = [CODE, '159915.SZ', '500001.SH']
        source.terminal.instruments[CODE] = dict(InstrumentID='510300', ExchangeID='SH', ProductType=1)
        page = sdk.reference.ListInstruments(ref.ListInstrumentsRequest(), timeout=2)
        assert [row.instrument.stock_code for row in page.instruments] == ['000301.SZ', '159915.SZ']
        with pytest.raises(grpc.RpcError) as denied:
            sdk.market.SetSubscription(request(sdk, CODE), timeout=2)
        assert denied.value.code() == grpc.StatusCode.PERMISSION_DENIED
        assert not source.terminal.handles


def test_dynamic_history_runs_during_session_and_full_feed_keeps_its_cursor(tmp_path):
    from proxy import services

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return cls(2024, 1, 4, 10, tzinfo=tz)

    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()))
    entered, resume = threading.Event(), threading.Event()
    with ExitStack() as stack, patch.object(services, 'datetime', Clock):
        stack.enter_context(patch('proxy.market.ParseDict', side_effect=AssertionError('全推应直接构造 TickBatch')))
        sdk, source = start(stack, tmp_path/'capture', profile, quote_poll_count=8)
        source.terminal.subscribe_whole_quote = Mock(return_value=1)
        source.terminal.unsubscribe_quote = Mock()
        key = sdk.subscribe(markets=['SH', 'SZ'])
        stream = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=sdk._handle(sdk._row(key))), timeout=5)
        stack.callback(stream.cancel)
        baseline = next(stream).batch
        assert baseline.snapshot_complete
        _, push = source.terminal.subscribe_whole_quote.call_args.args
        req = hist.QueryBarsRequest(period=hist.BAR_PERIOD_MINUTE, adjustment=hist.ADJUSTMENT_RAW,
                                    instrument=dict(stock_code=CODE), range=dict(start_ms=OPEN, end_ms=OPEN+120001))
        batch = hist.QueryBarsBatchRequest(instruments=[dict(stock_code=CODE)], range=req.range,
                                          period=req.period, adjustment=req.adjustment)
        normal = source.terminal.get_market_data_ex

        def slow_read(**kwargs):
            entered.set()
            assert resume.wait(2)
            return normal(**kwargs)

        source.terminal.get_market_data_ex = slow_read
        first = sdk.history.QueryBars.future(req, timeout=3, metadata=BAR_METADATA)
        try:
            assert entered.wait(1)
            ticks = [dict(source.terminal.tick, time=source.terminal.tick['time'] + offset) for offset in range(19)]
            push({CODE: ticks})
            second = sdk.history.QueryBarsBatch.future(batch, timeout=3, metadata=BAR_METADATA)
            with pytest.raises(grpc.FutureTimeoutError):
                second.result(timeout=.1)
        finally:
            resume.set()
        assert len(first.result().bars) == 2
        assert len(second.result().results[0].bars) == 2
        times, cursor = [], baseline.cursor
        while len(times) < len(ticks):
            live = next_ticks(stream)
            assert live.cursor[:16] == cursor[:16] and live.cursor > cursor
            times.extend(tick.time_ms for tick in live.ticks)
            cursor = live.cursor
        assert times == [row['time'] for row in ticks]
        assert len(sdk.history.QueryBarsBatch(batch, timeout=2, metadata=BAR_METADATA).results[0].bars) == 2
        source.terminal.subscribe_whole_quote.assert_called_once()
        source.terminal.unsubscribe_quote.assert_not_called()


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
                                    instrument=dict(stock_code=CODE), range=dict(start_ms=OPEN, end_ms=OPEN+120001))
        page = sdk.history.QueryBars(req, timeout=2, metadata=BAR_METADATA)
        assert len(page.bars) == 2
        assert len(source.terminal.downloads) == 1
        req.instrument.stock_code = '159915.SZ'
        with pytest.raises(grpc.RpcError) as exc:
            sdk.history.QueryBars(req, timeout=2, metadata=BAR_METADATA)
        assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED


class Files:
    def read(self, path):
        data = path.read_bytes() if path.exists() else b''
        return [Bar.from_buffer_copy(data[offset:offset+88]) for offset in range(0, len(data), 88)]

    def publish(self, path, rows, _period):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b''.join(map(bytes, rows)))


def test_batch_archive_uses_actual_rows_after_one_download_and_read(tmp_path):
    from proxy.collection_archive import bar_path

    codes = ['000001.SZ', CODE]
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()), codes)
    opening = datetime.fromtimestamp(OPEN / 1000, SHANGHAI).replace(hour=0, minute=0)
    end = opening + timedelta(days=1)
    cached = set()

    def quotes(**query):
        period = query['period']
        if 'suspendFlag' in query['fields']:
            synthetic = [dict(time=milliseconds(opening), suspendFlag=1, volume=0)]
            return {code: Frame(synthetic if code == codes[0] and query['fill_data'] else [])
                    for code in query['stock_code']}
        name, count = {'1m': ('m1', 240), '5m': ('m5', 48), '1d': ('d1', 1)}[period]
        stamps = expected_recent([DAY], name, opening, end, count)
        rows = [dict(time=milliseconds(t), open=2, high=3, low=1,
                     close=2.1, volume=2, amount=420) for t in stamps]
        result = {}
        for code in query['stock_code']:
            values = rows
            if code == codes[0] and (code, period) not in cached:
                values = {'1m': [], '5m': rows[:-1]}.get(period, rows)
            elif code == codes[0] and period == '1m':
                values = rows[1:]  # 下载成功后 QMT 仍只返回 239 根。
            result[code] = Frame(values)
        return result

    with ExitStack() as stack, patch('proxy.services.datetime', wraps=datetime) as clock:
        clock.now.return_value = opening.replace(hour=16)
        sdk, agent = start(stack, tmp_path/'proxy', profile)
        reads = agent.terminal.get_market_data_ex = Mock(side_effect=quotes)
        download = agent.namespace['_native'].api['download_history_data'] = Mock(
            side_effect=lambda code, period, *_: cached.add((code, period)))
        stage = tmp_path/'stage'
        stage.mkdir()
        (stage/'marker.ini').write_text(f'[markers]\nSD0930={DAY}\n')
        codec = Files()
        archive = tmp_path/'history'
        result = publish_day(codec, HistorySource(sdk), stage, archive, DAY, codes)
        assert result['state'] == 'published' and len(result['finished']) == 6 and not result['suspended']
        assert len(codec.read(archive/bar_path(codes[0], 'm1'))) == 239
        batches = [call.kwargs['period'] for call in reads.call_args_list if call.kwargs['stock_code'] == codes]
        singles = [(call.kwargs['stock_code'], call.kwargs['period']) for call in reads.call_args_list
                   if len(call.kwargs['stock_code']) == 1 and 'suspendFlag' not in call.kwargs['fields']]
        assert batches == ['1m', '5m', '1d']
        assert not singles
        assert all('suspendFlag' not in call.kwargs['fields'] for call in reads.call_args_list)
        assert [call.args[:2] for call in download.call_args_list] == [
            (code, period) for period in ('1m', '5m', '1d') for code in codes
        ]


def test_daily_archive_keeps_suspensions_out_of_retry_and_dsb(tmp_path):
    from proxy.collection_archive import _coverage, _evidence_path, bar_path, publish_window

    unknown = '000001.SZ'
    codes = [unknown, CODE]
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()), codes)
    opening = datetime.fromtimestamp(MIDNIGHT / 1000, SHANGHAI)
    with ExitStack() as stack, patch('proxy.services.datetime', wraps=datetime) as clock:
        clock.now.return_value = opening.replace(hour=16)
        sdk, agent = start(stack, tmp_path/'proxy', profile)

        def quotes(**query):
            codes = query['stock_code']
            if 'suspendFlag' in query['fields']:
                return {code: Frame([dict(time=MIDNIGHT, suspendFlag=1, volume=0)] if code == CODE else [])
                        for code in codes}
            return {code: Frame([]) for code in codes}

        def prepare(code, period, *_):
            if (code, period) == (unknown, '5m'):
                raise OSError('mock QMT download failure')

        reads = agent.terminal.get_market_data_ex = Mock(side_effect=quotes)
        download = agent.namespace['_native'].api['download_history_data'] = Mock(side_effect=prepare)
        stage, archive = tmp_path/'stage', tmp_path/'history'
        stage.mkdir()
        (stage/'marker.ini').write_text(f'[markers]\nSD0930={DAY}\n')
        old = archive/bar_path(CODE, 'd1')
        codec = Files()
        previous = int((opening - timedelta(days=1)).strftime('%Y%m%d'))
        by_day = {day: {(day, 0): Bar(date=day, open=2, high=3, low=1, close=2)} for day in (previous, DAY)}
        evidence = _evidence_path(old)
        publish_window(codec, old, 'd1', by_day.values(), set(by_day), evidence=evidence,
                       verified={day: (rows, True) for day, rows in by_day.items()})
        assert _coverage(old, evidence) == {previous, DAY}
        before = old.read_bytes()

        def run():
            return publish_day(codec, HistorySource(sdk), stage, archive, DAY, codes, reconcile=True)

        receipt = run()
        assert receipt['suspended'] == [f'{CODE}/d1', f'{CODE}/m1']
        assert receipt['no_data'] == [f'{unknown}/d1', f'{unknown}/m1']
        assert receipt['retained_on_empty'] == [f'{CODE}/d1']
        assert receipt['failures'] == {f'{code}/m5': 'UNAVAILABLE' for code in codes}
        assert not receipt['finished']
        assert old.read_bytes() == before
        assert _coverage(old, evidence) == {previous}
        assert not (archive/bar_path(CODE, 'm1')).exists()
        assert not (archive/bar_path(CODE, 'm5')).exists()
        assert [call.kwargs['stock_code'] for call in reads.call_args_list
                if 'suspendFlag' in call.kwargs['fields']] == [[code] for code in codes]
        reads.reset_mock()
        download.reset_mock()
        download.side_effect = None
        recovered = run()
        assert recovered['state'] == 'published' and not recovered['failures']
        assert recovered['suspended'] == [f'{CODE}/d1', f'{CODE}/m1', f'{CODE}/m5']
        assert recovered['no_data'] == [f'{unknown}/d1', f'{unknown}/m1', f'{unknown}/m5']
        assert recovered['retained_on_empty'] == [f'{CODE}/d1']
        assert [call.args[:2] for call in download.call_args_list] == [(code, '5m') for code in codes]
        download.reset_mock()
        assert run()['state'] == 'published'
        download.assert_not_called()


def test_batch_respects_collection_limits_and_detects_old_agent(tmp_path):
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()), [CODE])
    first = datetime.fromtimestamp(OPEN / 1000, SHANGHAI).replace(hour=0, minute=0)
    codes = ['SSE.ETF.510300']
    with ExitStack() as stack, patch('proxy.services.datetime', wraps=datetime) as clock:
        clock.now.return_value = first.replace(hour=14)
        sdk, agent = start(stack, tmp_path/'proxy', profile)
        history = HistorySource(sdk)
        assert history.query_closed_batch(codes, 'm5', DAY)[codes[0]].complete
        with pytest.raises(grpc.RpcError) as denied:
            history.query_closed_batch(codes + ['SZSE.STK.000001'], 'm5', DAY)
        assert denied.value.code() == grpc.StatusCode.PERMISSION_DENIED
        with pytest.raises(grpc.RpcError) as denied:
            history.query_batch(codes, 'd1', first, first + timedelta(days=1),
                                adjustment='front_ratio')
        assert denied.value.code() == grpc.StatusCode.INVALID_ARGUMENT
        native = agent.namespace['_native']
        agent.history_wire = False
        native.bars = Mock()
        from history.bars import HistoryProtocolError
        with pytest.raises(HistoryProtocolError, match='协议不匹配'):
            history.query_closed_batch(codes, 'd1', DAY)
        native.bars.assert_not_called()


@pytest.mark.parametrize(('period', 'minute', 'second', 'accepted'), [
    ('m1', 31, 0, True), ('m1', 31, 30, False),
    ('m5', 35, 0, True), ('m5', 35, 30, False), ('m5', 34, 0, False),
])
def test_archive_requires_lossless_minute_labels(period, minute, second, accepted):
    stamp = datetime(2026, 12, 14, 9, minute, second, tzinfo=SHANGHAI)
    bars = HistoryResult((SourceBar(stamp, 2, 3, 1, 2, 100, 200),), 'mock', True)
    assert (verified_bars(bars, period, 20261214) is not None) is accepted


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
    times = expected_recent([day], 'm1', start, start.replace(hour=11, minute=30))
    assert len(times) == 120
    source.query.return_value = HistoryResult(tuple(SourceBar(stamp, 2, 2, 2, 2, 100, 200)
                                                     for stamp in times), 'qmt', True)
    assert take_day(codec, source, workspace, final, day, CODE, 'm1') == (True, None)
    assert [row.time for row in codec.read(final/relative)] == [old.time, *(label(t, 'm1')[1] for t in times)]
    before = (final/relative).read_bytes()

    gap = milliseconds(times[1]), milliseconds(times[1]+timedelta(minutes=1))
    source.query.return_value = HistoryResult((SourceBar(times[0], 3, 3, 3, 3, 100, 300),),
                                              'qmt', False, (gap,))
    assert take_day(codec, source, workspace, final, day, CODE, 'm1') == (False, None)
    assert (final/relative).read_bytes() == before


def test_archive_retry_completes_only_pending_periods(tmp_path):
    stage, final = tmp_path/'stage', tmp_path/'final'
    stage.mkdir()
    day = 20261209
    (stage/'marker.ini').write_text(f'[markers]\nSD0930={day}\n')
    affected = {'m5'}

    def history(_code, period, start, end, *, as_of, adjustment):
        assert adjustment == 'none'
        if period in affected:
            return HistoryResult((), 'qmt', False)
        stamps = expected_recent([day], period, start, as_of, {'m1': 240, 'm5': 48, 'd1': 1}[period])
        return HistoryResult(tuple(SourceBar(t, 2, 2, 2, 2, 12, 24) for t in stamps), 'qmt', True)

    source = SimpleNamespace(query=Mock(side_effect=history))
    first = publish_day(Files(), source, stage, final, day, [CODE])
    assert first['state'] == 'pending' and first['failures'] == {f'{CODE}/m5': 'source_incomplete'}
    receipt = final / f'qmt-archive-{day}.json'
    assert json.loads(receipt.read_bytes())['state'] == 'pending'
    affected.clear()
    source.query.reset_mock()
    second = publish_day(Files(), source, stage, final, day, [CODE])
    assert second['state'] == 'published' and len(second['finished']) == 3
    assert not second.get('source_versions')
    assert [call.args[1] for call in source.query.call_args_list] == ['m5']
    assert json.loads(receipt.read_bytes())['state'] == 'published'
    source.query.reset_mock()
    publish_day(Files(), source, stage, final, day, [CODE], refresh=True)
    assert source.query.call_count == 3


def test_prepare_native_factory_keeps_program_separate_from_market_data(tmp_path, monkeypatch):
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
    cfg = dict(storage_root=str(tmp_path/'market-data'), runtime_dir=str(tmp_path/'build/quote-factory'),
               receipts_dir='', client_config=str(client / 'client.json'))
    work, job, _ = collection.locations(cfg)
    work.mkdir(parents=True)
    job.mkdir(parents=True)
    calendar = {'version': 'v1', 'calendar_weekday_closures': {'SH': [20261209], 'SZ': [20261209]}}
    private_config = tmp_path / 'writer.json'
    private_config.write_text(json.dumps(dict(binaries=str(plugins), data_helper=str(plugins / helper),
                                             contracts=str(contracts), archive_time='22:00', writer_close_time='16:45')))
    cfg['quote_factory_config'] = str(private_config)
    spec = collection._native(cfg, writer=True)
    assert spec['writer_close_after'] == time(16) and spec['archive_after'] == time(22)
    with patch('guanheng_manager.instrument_scope.verified_scope', return_value=(json.loads(contracts.read_bytes()), 'v1', {})):
        manifest = collection._manifest(cfg, spec, 20261210, calendar)
    collection._prepare(cfg, spec, manifest, calendar)
    template = (collection.ROOT / 'dist/QuoteFactory/statemonitor.yaml').read_bytes()
    assert (job / 'statemonitor.yaml').read_bytes() == template
    before, section = template.split(b'SD0930:', 1)
    changed = before + b'SD0930:' + section.replace(b'proctime: 1600', b'proctime: 1640', 1)
    deployed_monitor = tmp_path/'statemonitor.yaml'
    deployed_monitor.write_bytes(changed)
    with patch.object(collection, 'STATE_MONITOR_TEMPLATE', deployed_monitor):
        changed_spec = collection._native(cfg, writer=True)
        assert changed_spec['writer_close_after'] == time(16, 40)
        assert changed_spec['archive_after'] == time(22)
        collection._prepare(cfg, changed_spec, manifest, calendar)
        assert (job / 'statemonitor.yaml').read_bytes() == changed
    native = json.loads((job/'dtcfg.json').read_bytes())
    assert native['basefiles']['session'] == str(collection.WT_SESSIONS)
    parser, = native['parsers']
    assert parser['module'] == 'ParserQmtProxy' and parser['code'] == 'SSE.510300'
    assert not parser.get('full_market')
    collection._prepare(cfg, dict(spec, contracts=None), manifest, calendar)
    full, = json.loads((job/'dtcfg.json').read_bytes())['parsers']
    assert full['full_market'] and 'code' not in full
    assert parser['proxy']['endpoint'] == 'localhost:18444'
    assert parser['proxy']['cert_file'] == str(client/'cert_file')
    assert parser['capture_status_dir'] == str(work/'capture-status')
    writer = native['writer']
    assert writer['path'] == str(work.parent/'history') and writer['module'] == 'WtDataStorage'
    assert not {'clearafter', 'tickstaging'}.intersection(writer)
    assert writer['disablehis'] and writer['disabletick']
    assert not writer['disablemin1'] and not writer['disablemin5']
    collection._prepare(cfg, dict(spec, archive_tick=True), manifest, calendar)
    writer = json.loads((job/'dtcfg.json').read_bytes())['writer']
    assert writer['module'] == 'WtDataStorage'
    assert writer['disablehis'] and writer['disabletick']
    assert not (work/'market').exists()
    assert writer['path'] == str(work.parent/'history')
    assert not {'clearafter', 'tickstaging'}.intersection(writer)
    assert not (work/'quote-factory').exists()
    assert '20261209' in json.loads((job/'holidays.json').read_bytes())['CHINA']
    assert (job/'parsers'/parser_name).is_file() and not (job/trader).exists()
    assert (job/binary).read_bytes() == b'collector from the plugin runtime'
    (work/'capture-status/20261210.log').write_text('data 1796903143000 17\n', encoding='ascii')
    legacy_log = work/'quote-factory/capture-status/20261210.log'
    legacy_log.parent.mkdir(parents=True)
    legacy_log.write_text('gap\n', encoding='ascii')

    # The manager must retry pending days and skip already published matching manifests.
    with patch.object(collection, '_clock', return_value=datetime(2026, 12, 10, 22, tzinfo=SHANGHAI)), \
            patch('proxy.collection_archive.archived_through', return_value=manifest['day']), \
            patch('sdk.python_client.Client'), patch('proxy.collection_archive.Dsb'), \
            patch('proxy.collection_archive.publish_day', return_value={'state': 'published', 'failures': {}}) as publish:
        receipt = work.parent / 'history' / 'qmt-archive-20261210.json'
        receipt.write_text(json.dumps({'state': 'pending', 'manifest_version': manifest['version']}))
        assert collection.archived(cfg, spec)
        assert publish.call_args.kwargs['manifest_version'] == manifest['version']
        assert publish.call_args.kwargs['reconcile'] is True
        assert publish.call_args.kwargs['marker_root'] == work.parent / 'history'
        receipt.write_text(json.dumps({'state': 'published', 'manifest_version': manifest['version']}))
        assert not collection.archived(cfg, spec)
        publish.assert_called_once()


@pytest.fixture
def collector(tmp_path, monkeypatch):
    from datetime import time

    monkeypatch.syspath_prepend(str(ADAPTER.parents[1] / 'apps/guanheng_manager'))
    from guanheng_manager import collection

    cfg = dict(storage_root=str(tmp_path/'market-data'), runtime_dir=str(tmp_path/'build/quote-factory'),
               receipts_dir='', client_config='mock', client_stubs=None)
    native = dict(data_helper='mock', writer_close_after=time(16), archive_after=time(16))
    work, job, archive = collection.locations(cfg)
    work.mkdir(parents=True)
    job.mkdir(parents=True)
    calendar = dict(version='v1', calendar_weekday_closures={'SH': [], 'SZ': []},
                    calendar_coverage={'SH': [20260101, 20271231], 'SZ': [20260101, 20271231]})
    scope = ({'SSE': {'510300': {'product': 'ETF'}}, 'SZSE': {}}, 'a' * 64, {})

    def history(_code, period, start, end, *, as_of, adjustment):
        assert adjustment == 'none'
        day = int(start.strftime('%Y%m%d'))
        stamps = expected_recent([day], period, start, as_of, {'m1': 240, 'm5': 48, 'd1': 1}[period])
        return HistoryResult(tuple(SourceBar(t, 2, 2, 2, 2, 12, 24) for t in stamps), 'qmt', True)

    query = Mock(side_effect=history)
    with ExitStack() as stack:
        def mock(key, **kwargs):
            return stack.enter_context(patch(key, **kwargs))

        clock = mock('guanheng_manager.collection._clock', return_value=datetime(2026, 12, 9, 16, tzinfo=SHANGHAI))
        mock('guanheng_manager.collection._native', return_value=native)
        mock('native_runtime.check_collection')
        local_calendar = mock('guanheng_manager.collection._calendar', return_value=calendar)
        upstream = mock('guanheng_manager.collection.runtime', return_value=dict(
            role='fullpush', agent_ready=True, calendar_version='v1', source_id='capture', operations=[]))
        mock('guanheng_manager.collection.signal.signal')
        verified = mock('guanheng_manager.instrument_scope.verified_scope', return_value=scope)
        mock('sdk.python_client.Client')
        mock('history.bars.HistorySource', return_value=SimpleNamespace(query=query))
        mock('proxy.collection_archive.Dsb', return_value=Files())
        writer = mock('guanheng_manager.collection.Writer')
        event = mock('guanheng_manager.collection.Event').return_value
        event.is_set.return_value = False
        event.wait.side_effect = lambda _: setattr(event.is_set, 'return_value', True)
        yield SimpleNamespace(api=collection, cfg=cfg, native=native, calendar=calendar, work=work, job=job,
                              archive=archive, clock=clock, verified=verified, writer=writer, event=event,
                              scope=scope, query=query, upstream=upstream, local_calendar=local_calendar)


@pytest.mark.parametrize('status', [{}, []])
def test_incomplete_writer_status_is_unknown(collector, status):
    c = collector
    c.api.write(c.job / 'quotefactory.status.json', status)
    assert c.api.collection_status(c.cfg)[0] == 'unknown'


@pytest.mark.parametrize('state_text', ['[]', '{'])
def test_archive_range_cancel_tolerates_corrupted_status(collector, state_text):
    from guanheng_manager import archive_range

    c = collector
    (c.work / 'archive-range.json').write_text(state_text)
    (c.work / 'archive-range-stop.json').write_text(state_text)
    assert archive_range.status(c.cfg) == {}
    assert archive_range.check_cancel(c.work) is False
    with pytest.raises(ValueError, match='任务已结束'):
        archive_range.cancel(c.cfg, 'job-1')


def test_archive_range_uses_committed_stop_request_with_broken_marker(collector):
    from guanheng_manager import archive_range

    c = collector
    c.api.write(c.work / 'archive-range.json', dict(id='job-1', state='running', stop_requested=True))
    marker = c.work / 'archive-range-stop.json'
    marker.write_text('{')
    assert archive_range.check_cancel(c.work)
    assert archive_range.status(c.cfg) == {'id': 'job-1', 'state': 'cancelled'}
    assert not marker.exists()


def test_writer_survives_status_read_failure(collector):
    c = collector
    c.clock.return_value = c.clock.return_value.replace(hour=10)
    status = c.job / 'quotefactory.status.json'
    def start_writer(*_):
        status.touch()
        return c.writer.return_value
    c.writer.side_effect = start_writer
    read = c.api.read
    def blocked(path):
        if path == status:
            raise PermissionError
        return read(path)
    def poll(_):
        c.writer.return_value.stop.assert_not_called()
        if c.event.wait.call_count == 2:
            c.event.is_set.return_value = True
    c.event.wait.side_effect = poll
    with patch.object(c.api, '_prepare'), patch.object(c.api, 'read', side_effect=blocked) as reader:
        c.api.run(c.cfg)
    reader.assert_any_call(status)
    c.writer.assert_called_once()
    c.writer.return_value.stop.assert_called_once()


def test_catalog_rpc_failure_includes_status_but_not_server_details(collector, capsys):
    c = collector
    c.clock.return_value = c.clock.return_value.replace(hour=10)
    error = grpc.RpcError('private detail')
    error.code = lambda: grpc.StatusCode.FAILED_PRECONDITION
    c.verified.side_effect = error
    c.api.run(c.cfg)
    message = capsys.readouterr().out
    assert 'ListInstruments FAILED_PRECONDITION' in message and 'private detail' not in message
    c.api.write(c.job / 'quotefactory.status.json', dict(state='retrying', catalog_rpc='FAILED_PRECONDITION'))
    assert 'FAILED_PRECONDITION' in c.api.collection_status(c.cfg)[1]


def test_midnight_no_freeze_and_preopen_gateway_errors_are_retried(collector):
    c = collector
    now = c.clock.return_value.replace(hour=0)
    c.clock.return_value = now
    c.verified.side_effect = [grpc.RpcError(), c.scope]
    attempts = []

    def advance(_):
        attempts.append(c.verified.call_count)
        if len(attempts) == 3:
            c.event.is_set.return_value = True
        c.clock.return_value = now.replace(hour=9, minute=len(attempts))

    c.event.wait.side_effect = advance
    with patch.object(c.api, 'monotonic', side_effect=count(0, 31)), patch.object(c.api, '_prepare'):
        c.api.run(c.cfg)
    assert attempts == [0, 1, 2]
    c.writer.assert_called_once()
    c.query.assert_not_called()


def test_intraday_start_resumes_previous_trading_day_after_starting_writer(collector):
    c = collector
    c.native['archive_after'] = c.clock.return_value.replace(hour=22).time()
    c.clock.return_value = datetime(2026, 12, 14, 10, 30, tzinfo=SHANGHAI)
    # Friday is the last market day. An older frozen manifest must not replace it.
    c.api._manifest(c.cfg, c.native, 20261210, c.calendar)
    friday = c.api._manifest(c.cfg, c.native, 20261211, c.calendar)
    c.verified.return_value = (
        {'SSE': {'600000': {'product': 'STK'}}, 'SZSE': {}}, 'b' * 64, {})
    c.upstream.return_value['operations'] = ['QueryAdjustmentFactors']
    c.archive.mkdir()
    receipt = c.archive / 'qmt-archive-20261211.json'
    c.api.write(receipt, dict(state='pending', reconcile=True, history_only=True, symbols=[CODE],
                             staging=str(c.work / 'market'), manifest_version=friday['version'],
                             finished=[f'{CODE}/m1'], failures={}, in_progress=True))
    bar_time = datetime(2026, 12, 11, 9, 31, tzinfo=SHANGHAI)
    bar_day, bar_label = label(bar_time, 'm1')
    Files().publish(c.archive / 'his/min1/SSE/510300.dsb',
                    [Bar(date=bar_day, time=bar_label, open=2, high=2, low=2, close=2)], 'm1')
    order = []
    original = c.query.side_effect

    def history(*args, **kwargs):
        order.append(args[1])
        assert args[2].date() == bar_time.date()
        return original(*args, **kwargs)

    def factors(_sdk, code, _first, through):
        order.append((code, through.day))
        return [], 'factor-v1'

    def writer(*_):
        order.append('writer')
        return Mock()

    c.writer.side_effect = writer
    c.query.side_effect = history
    with (patch.object(c.api, '_prepare', return_value='QuoteFactory'),
          patch('history.factors.query_events', side_effect=factors)):
        c.api.run(c.cfg)

    assert order == ['writer', 'm5', 'd1', ('SSE.ETF.510300', 11), ('SSE.STK.600000', 14)]
    assert c.api.read(receipt)['state'] == 'published'


def test_startup_waits_for_matching_calendar_and_recovers_factors_without_today_catalog(collector):
    c = collector
    c.clock.return_value = datetime(2026, 12, 14, 10, 30, tzinfo=SHANGHAI)
    c.api._manifest(c.cfg, c.native, 20261211, c.calendar)
    c.upstream.return_value.update(calendar_version='old', operations=['QueryAdjustmentFactors'])
    c.verified.side_effect = ValueError('今日清单暂不可用')
    c.api.run(c.cfg)
    c.writer.assert_not_called()
    c.query.assert_not_called()

    c.event.is_set.return_value = False
    c.upstream.return_value['calendar_version'] = c.calendar['version']
    with patch('history.factors.query_events', return_value=([], 'factor-v1')) as factors:
        c.api.run(c.cfg)
    c.writer.assert_not_called()
    c.query.assert_called()
    assert [call.args[3].day for call in factors.call_args_list] == [11]


def test_expired_calendar_still_runs_manual_requests_for_its_covered_dates(collector):
    c = collector
    c.clock.return_value = c.clock.return_value.replace(day=10, hour=10)
    c.calendar['calendar_coverage'] = {'SH': [20260101, 20261209], 'SZ': [20260101, 20261209]}
    c.api._manifest(c.cfg, c.native, 20261209, c.calendar)
    request = c.api.archive_request_path(c.cfg)
    c.api.write(request, {'day': 20261209})
    c.api.run(c.cfg)
    c.writer.assert_not_called()
    assert c.query.call_count == 3
    assert not request.exists()


def test_stale_dmb_cleanup_requires_stopped_strategies_and_keeps_current_bars(collector):
    c = collector
    market = c.archive
    old = market / 'rt/min1/SSE/510300.dmb'
    broken = old.with_name('600000.dmb')
    truncated = old.with_name('600001.dmb')
    fresh = market / 'rt/min5/SZSE/159919.dmb'
    tick = market / 'rt/ticks/SSE/510300.dmb'
    truncated_tick = tick.with_name('600002.dmb')
    fresh_tick = tick.with_name('600003.dmb')
    marker = market / 'marker.ini'
    for path, kind, day in ((old, 1, 20261211), (fresh, 2, 20261214), (tick, 3, 20261211),
                            (truncated, 1, 20261214), (truncated_tick, 3, 20261214), (fresh_tick, 3, 20261214)):
        path.parent.mkdir(parents=True, exist_ok=True)
        header = c.api.MINUTE_BLOCK_HEADER.pack(b'&^%$#@!\0', kind, 3, 1, 242, day)
        payload = bytes(242 * {fresh: 88, fresh_tick: 512}.get(path, 0))
        path.write_bytes(header + payload)
    marker.write_text('[markers]\n')
    broken.write_bytes(b'\0' * 12)
    original = old.read_bytes()
    required, recovered = (c.work / f'strategy-{step}-20261214' for step in ('recovery-required', 'recovered'))
    (c.work / 'strategy-drained-20261211').touch()
    reader = c.work / 'strategy-readers/unknown.json'
    reader.parent.mkdir()
    c.api.write(reader, {})
    recovered.touch()  # No current request, so this acknowledgement must not authorize cleanup.
    with pytest.raises(RuntimeError, match='等待策略停止确认'):
        c.api._isolate_stale_minutes(c.work, c.archive, 20261214)
    assert required.exists() and not recovered.exists()
    assert old.exists() and broken.exists() and tick.exists()
    recovered.touch()
    with pytest.raises(RuntimeError):
        c.api._isolate_stale_minutes(c.work, c.archive, 20261214)
    reader.unlink()
    assert c.api._isolate_stale_minutes(c.work, c.archive, 20261214)
    assert not required.exists() and not recovered.exists()
    assert not c.api._isolate_stale_minutes(c.work, c.archive, 20261214)
    assert not old.exists() and not broken.exists() and not truncated.exists()
    [isolated] = list((c.work / 'stale-minute-cache').glob('*/20261211/min1/SSE/510300.dmb'))
    assert isolated.read_bytes() == original
    [invalid] = list((c.work / 'stale-minute-cache').glob('*/invalid/min1/SSE/600000.dmb'))
    assert invalid.read_bytes() == b'\0' * 12
    assert list((c.work / 'stale-minute-cache').glob('*/invalid/min1/SSE/600001.dmb'))
    assert list((c.work / 'stale-minute-cache').glob('*/invalid/ticks/SSE/600002.dmb'))
    assert fresh_tick.is_file() and not truncated_tick.exists()
    assert fresh.is_file() and not tick.exists() and marker.read_text() == '[markers]\n'


def test_startup_rechecks_capture_time_after_preparing_writer(collector):
    c = collector
    c.clock.return_value = c.clock.return_value.replace(hour=14, minute=59)

    def prepare(*_):
        c.clock.return_value += timedelta(minutes=1)
        return 'QuoteFactory'

    with patch.object(c.api, '_prepare', side_effect=prepare) as preparing:
        c.api.run(c.cfg)
    preparing.assert_called_once()
    c.writer.assert_not_called()


@pytest.mark.parametrize('cleanup_delayed', [False, True])
def test_writer_closes_after_cleanup_and_qmt_archives_at_its_own_time(collector, cleanup_delayed):
    c = collector
    c.native['archive_after'] = time(22)
    day = c.clock.return_value
    market = c.archive
    marker = market / 'marker.ini'
    snapshot = market / 'his/snapshot/20261209.csv'
    snapshot.parent.mkdir(parents=True)
    min1, min5, ticks = (market / 'rt' / period for period in ('min1', 'min5', 'ticks'))
    first, second = Mock(), Mock()
    c.writer.side_effect = [first, second]

    def timeline():
        yield day.replace(hour=9)
        c.writer.assert_called_once()
        for path in (min1, min5, ticks):
            path.mkdir(parents=True)
            (path / '510300.dmb').touch()
        (c.work / 'strategy-drained-20261209').touch()
        marker.write_text('[markers]\nSD0930=20261208\n', encoding='ascii')
        yield day.replace(hour=16)
        first.stop.assert_not_called()
        marker.write_text('[markers]\nSD0930=20261209\n', encoding='ascii')
        yield day.replace(hour=16, minute=1)
        first.stop.assert_not_called()
        snapshot.write_text('date,exchg,code\n', encoding='ascii')
        for path in (min1, min5):
            (path / '510300.dmb').unlink()
            path.rmdir()
        yield day.replace(hour=16, minute=2)
        first.stop.assert_not_called()
        if not cleanup_delayed:
            (ticks / '510300.dmb').unlink()
            ticks.rmdir()
            yield day.replace(hour=16, minute=3)
            first.stop.assert_called_once()
            assert c.api.read(c.job / 'quotefactory.status.json')['state'] == 'closed'
        yield day.replace(hour=21, minute=59)
        c.query.assert_not_called()
        c.writer.assert_called_once()
        yield day.replace(hour=22)
        receipt = c.api.read(c.archive / 'qmt-archive-20261209.json')
        assert receipt['state'] == 'published' and not receipt['history_only']
        assert c.query.call_count == 3
        if cleanup_delayed:
            first.stop.assert_not_called()
            (ticks / '510300.dmb').unlink()
            ticks.rmdir()
            yield day.replace(hour=22, minute=1)
        first.stop.assert_called_once()
        tomorrow = day + timedelta(days=1)
        yield tomorrow.replace(hour=0)
        c.writer.assert_called_once()
        yield tomorrow.replace(hour=9)
        assert c.writer.call_count == 2
        second.stop.assert_not_called()

    times = timeline()
    c.clock.return_value = next(times)

    def advance(_):
        if (now := next(times, None)) is None:
            c.event.is_set.return_value = True
        else:
            c.clock.return_value = now

    c.event.wait.side_effect = advance
    now = Mock(return_value=0)

    def advance_time(seconds):
        advance(seconds)
        now.return_value += 60

    c.event.wait.side_effect = advance_time
    with patch.object(c.api, 'monotonic', now), patch.object(c.api, '_prepare'):
        c.api.run(c.cfg)
    first.stop.assert_called_once()
    second.stop.assert_called_once()
    assert not (c.work / 'capture-status/20261209.log').exists()


@pytest.mark.parametrize('drained, marker_bytes', [
    (False, None), (True, None), (True, b'[markers'), (True, b'[markers]\nSD0930='),
])
def test_waiting_for_writer_does_not_block_22h_archive(collector, drained, marker_bytes):
    c = collector
    c.native.update(archive_after=time(22), archive_tick=True)
    c.clock.return_value = c.clock.return_value.replace(hour=9)
    (c.work / 'market').mkdir()
    # 旧目录的收盘标记不参与新目录的收盘判定。
    c.archive.mkdir()
    (c.work / 'market/marker.ini').write_text('[markers]\nSD0930=20261209\n')
    dmb = c.archive / 'rt/min1/SSE/510300.dmb'
    marker = c.archive / 'marker.ini'
    times = iter([(15, 55), (21, 59), (22, 0)])
    clock = Mock(return_value=0)

    def advance(_):
        if (now := next(times, None)) is None:
            c.event.is_set.return_value = True
            return
        c.query.assert_not_called()
        if now[0] == 15:
            c.writer.assert_called_once()
            dmb.parent.mkdir(parents=True)
            dmb.write_bytes(b'still mapped')
            if drained:
                (c.work / 'strategy-drained-20261209').touch()
            else:
                (c.work / 'strategy-readers').mkdir()
                c.api.write(c.work / 'strategy-readers/unknown.json', {})
            if marker_bytes is not None:
                marker.write_bytes(marker_bytes)
        elif now[0] == 21:
            assert c.writer.return_value.stop.called == (not drained)
        clock.return_value += 60
        c.clock.return_value = c.clock.return_value.replace(hour=now[0], minute=now[1])

    c.event.wait.side_effect = advance
    with patch.object(c.api, 'monotonic', clock), patch.object(c.api, '_prepare'):
        c.api.run(c.cfg)
    assert c.query.call_count == 3 and dmb.read_bytes() == b'still mapped'
    receipt = c.api.read(c.archive/'qmt-archive-20261209.json')
    assert receipt['history_only'] and receipt['state'] == 'published'
    assert not receipt['failures'] and not receipt.get('archive_tick')
    assert (marker.read_bytes() if marker.exists() else None) == marker_bytes


def test_preopen_stale_recovery_precedes_strategy_start_even_offline(collector):
    c = collector
    c.clock.return_value = c.clock.return_value.replace(hour=7)
    c.local_calendar.side_effect = RuntimeError('offline')
    old = c.archive / 'rt/min1/SSE/510300.dmb'
    old.parent.mkdir(parents=True)
    old.write_bytes(c.api.MINUTE_BLOCK_HEADER.pack(b'&^%$#@!\0', 1, 3, 1, 1, 20261208))
    ready = c.work / 'strategy-data-ready-20261209'
    previous = c.work / 'strategy-drained-20261208'
    previous.touch()
    ready.touch()
    c.api.run(c.cfg)
    assert not (c.work / 'strategy-recovered-20261209').exists()
    assert ready.is_file() and not old.exists() and not previous.exists()
    assert not (c.work / 'strategy-recovery-required-20261209').exists()
    c.writer.assert_not_called()


@pytest.mark.parametrize('hour, minute', [(9, 30), (13, 0)])
def test_no_false_gap_on_session_open(collector, hour, minute):
    c = collector
    now = c.clock.return_value.replace(hour=hour, minute=minute)
    c.api.write(c.job / 'quotefactory.status.json', dict(state='running', day=20261209, pid=12, created_at='id',
                                                         started_at=now.replace(hour=9, minute=0).timestamp()))
    with patch.object(c.api, 'process_identity', return_value='id'):
        c.clock.return_value = now
        assert c.api.collection_status(c.cfg)[0] == 'ready'
        c.clock.return_value = now + timedelta(seconds=180)
        assert c.api.collection_status(c.cfg)[0] == 'ready'
        c.clock.return_value = now + timedelta(seconds=181)
        assert c.api.collection_status(c.cfg)[0] == 'degraded'


def test_collection_recovery_checks_saved_creation_time_before_wait_access(collector):
    c = collector
    c.api.write(c.job / 'quotefactory.status.json', dict(state='running', day=20261209, pid=12, created_at='old'))
    c.event.is_set.return_value = True

    def identity(pid, *, expected_created=None):
        if pid != 12:
            return None
        if expected_created == 'old':
            return None  # Query access can exclude the reused PID without waiting on it.
        raise PermissionError('等待权限不足')

    with patch.object(c.api, 'process_identity', side_effect=identity) as probe:
        c.api.run(c.cfg)
    assert probe.call_args_list[0].args == (12,)
    assert probe.call_args_list[0].kwargs == {'expected_created': 'old'}


@pytest.mark.parametrize('archive_tick', [False, True])
def test_first_start_after_close_queries_history_without_fabricating_marker_or_ticks(collector, archive_tick):
    c = collector
    c.native['archive_tick'] = archive_tick
    marker = c.archive / 'marker.ini'
    marker.parent.mkdir()
    marker.write_text('[markers]\nSD0930=20261208\n')
    before = marker.read_bytes()
    c.api.run(c.cfg)
    c.writer.assert_not_called()
    assert marker.read_bytes() == before
    manifest = c.api.read(c.work / 'manifests/20261209.json')
    receipt = c.api.read(c.archive / 'qmt-archive-20261209.json')
    assert receipt['manifest_version'] == manifest['version']
    assert receipt['history_only'] and receipt['reconcile'] and not receipt['in_progress']
    assert set(receipt['finished']) == {f'{CODE}/{p}' for p in ('m1', 'm5', 'd1')}
    assert receipt['state'] == 'published' and not receipt['failures']
    assert not receipt.get('archive_tick') and not (c.work / 'market').exists()
    assert c.query.call_count == 3


@pytest.mark.parametrize('legacy_pending, query_fails', [(False, False), (False, True), (True, False)])
def test_daily_archive_uses_qmt_even_with_complete_writer_bars(collector, legacy_pending, query_fails):
    from proxy.collection_archive import PERIODS, bar_path, day_window

    c = collector
    day = 20261209
    manifest = c.api._manifest(c.cfg, c.native, day, c.calendar)
    staging = c.work / 'market'
    staging.mkdir()
    c.archive.mkdir()
    (c.archive / 'marker.ini').write_text(f'[markers]\nSD0930={day}\n', encoding='ascii')
    status_dir = c.work / 'capture-status'
    status_dir.mkdir()
    (status_dir / f'{day}.log').write_text('data 1796903143000 17\n', encoding='ascii')

    codec = Files()
    for period, (_, wt_period) in PERIODS.items():
        _, _, labels = day_window(day, period)
        rows = [Bar(date=date_code, time=stamp, open=3, high=3, low=3, close=3, vol=8, money=16)
                for date_code, stamp in labels]
        codec.publish(staging / bar_path(CODE, period), rows, wt_period)

    receipt_path = c.archive / f'qmt-archive-{day}.json'
    minute_path = c.archive / bar_path(CODE, 'm1')
    if legacy_pending:
        codec.publish(minute_path, codec.read(staging / bar_path(CODE, 'm1')), 'm1')
        c.api.write(receipt_path, dict(state='pending', reconcile=False, symbols=[CODE], staging=str(staging),
                                       manifest_version=manifest['version'], finished=[f'{CODE}/m1'],
                                       failures={f'{CODE}/m5': 'UNAVAILABLE'}, auto_retry_count=3))
    if query_fails:
        history = c.query.side_effect
        c.query.side_effect = lambda *args, **kwargs: (HistoryResult((), 'qmt', False)
                                                       if args[1] == 'm1' else history(*args, **kwargs))

    assert c.api.archived(c.cfg, c.native, writer_idle=True)
    assert [call.args[1] for call in c.query.call_args_list] == list(PERIODS)
    receipt = c.api.read(receipt_path)
    assert receipt['reconcile'] and not receipt['history_only'] and receipt['auto_retry_count'] == 0
    if query_fails:
        assert not minute_path.exists()
        assert receipt['failures'] == {f'{CODE}/m1': 'source_incomplete'}
    else:
        assert receipt['state'] == 'published'
        for period in PERIODS:
            rows = codec.read(c.archive / bar_path(CODE, period))
            assert rows and {(row.close, row.vol, row.money) for row in rows} == {(2, 12, 24)}


def test_daily_archive_uses_marker_without_native_dsb(collector):
    from proxy.collection_archive import PERIODS, bar_path

    c = collector
    day = 20261209
    c.api._manifest(c.cfg, c.native, day, c.calendar)
    c.archive.mkdir()
    marker = c.archive / 'marker.ini'
    marker.write_text('[markers]\nSD0930=20261208\n', encoding='ascii')
    assert not c.api.archived(c.cfg, c.native, writer_idle=False)
    c.query.assert_not_called()

    marker.write_text(f'[markers]\nSD0930={day}\n', encoding='ascii')
    assert c.api.archived(c.cfg, c.native, writer_idle=False)
    receipt = c.api.read(c.archive / f'qmt-archive-{day}.json')
    assert receipt['state'] == 'published' and not receipt['history_only']
    assert [call.args[1] for call in c.query.call_args_list] == list(PERIODS)
    for period in PERIODS:
        assert (c.archive / bar_path(CODE, period)).is_file()
    assert not (c.work / 'market').exists()


@pytest.mark.parametrize('legacy', [False, True])
def test_manual_request_waits_for_window_and_does_not_block_prior_day(collector, legacy):
    c = collector
    c.native['archive_after'] = time(22)
    for day in (20261208, 20261209):
        c.api._manifest(c.cfg, c.native, day, c.calendar)
    marker = c.archive / 'marker.ini'
    marker.parent.mkdir()
    marker.write_text('[markers]\nSD0930=20261208\n')
    request = c.work / ('quote-factory/archive-retry.json' if legacy else 'archive-retry.json')
    request.parent.mkdir(exist_ok=True)
    c.api.write(request, {'day': 20261209})
    assert c.api.archive_request_path(c.cfg) == request
    c.clock.return_value = c.clock.return_value.replace(hour=10)
    c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=False)
    assert request.is_file() and not c.query.called
    c.clock.return_value = c.clock.return_value.replace(hour=22)
    c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=False)
    assert request.is_file() and c.query.call_count == 3
    assert (c.archive / 'qmt-archive-20261208.json').is_file()
    assert not (c.archive / 'qmt-archive-20261209.json').exists()
    c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=True)
    assert not request.exists() and c.query.call_count == 6
    assert c.verified.call_count == 2


@pytest.mark.parametrize('holiday, covered', [(True, True), (False, True), (True, False)])
def test_archive_cycle_runs_prior_day_manual_jobs_with_or_without_holiday(collector, holiday, covered):
    from guanheng_manager import archive_range as ar

    c = collector
    target_day, today = 20261209, 20261210
    end = today if covered else target_day
    c.calendar['calendar_coverage'] = {'SH': [target_day, end], 'SZ': [target_day, end]}
    if holiday:
        c.calendar['calendar_weekday_closures'] = {'SH': [today], 'SZ': [today]}
    c.api._manifest(c.cfg, c.native, target_day, c.calendar)
    c.native['archive_after'] = time(22)
    c.clock.return_value = datetime(2026, 12, 10, 10, tzinfo=SHANGHAI)
    request = c.api.archive_request_path(c.cfg)
    c.api.write(request, {'day': target_day})
    payload = dict(start=target_day, end=target_day, symbols=[CODE], periods=['d1'], overwrite=True)
    with patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock), \
            patch.object(ar, 'runtime', return_value=dict(source_id='mock', role='fullpush', agent_ready=True,
                                                          calendar_version='v1')):
        ar.submit(c.cfg, payload)
        c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=False)
    assert ar.status(c.cfg)['state'] == 'completed'
    assert (c.archive / f'qmt-archive-{target_day}.json').is_file() and not request.is_file()
    assert c.query.call_count == 4
    assert not (c.archive / f'qmt-archive-{today}.json').exists()


def test_prior_day_manual_retry_yields_to_todays_archive_at_22(collector):
    from guanheng_manager import archive_range as ar

    c = collector
    c.native['archive_after'] = time(22)
    for day in (20261208, 20261209):
        c.api._manifest(c.cfg, c.native, day, c.calendar)
    marker = c.archive / 'marker.ini'
    marker.parent.mkdir(parents=True)
    marker.write_text('[markers]\nSD0930=20261209\n', encoding='ascii')
    c.clock.return_value = c.clock.return_value.replace(hour=21, minute=59, second=59)
    request = c.api.archive_request_path(c.cfg)
    c.api.write(request, {'day': 20261208})
    history = c.query.side_effect

    def advance(*args, **kwargs):
        c.clock.return_value += timedelta(seconds=1)
        return history(*args, **kwargs)

    c.query.side_effect = advance
    with patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock), \
            patch.object(ar, 'runtime', return_value=dict(source_id='mock', role='fullpush', agent_ready=True,
                                                          calendar_version='v1')):
        ar.submit(c.cfg, dict(start=20261207, end=20261207, symbols=[CODE], periods=['d1']))
        c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=False)
        assert request.is_file() and c.query.call_count == 1
        assert ar.status(c.cfg)['state'] == 'queued'
        assert not (c.archive / 'qmt-archive-20261209.json').exists()
        c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=False)
        assert ar.status(c.cfg)['state'] == 'completed'
    assert not request.exists()
    assert [(call.args[2].day, call.args[1]) for call in c.query.call_args_list] == [
        (8, 'm1'), (9, 'm1'), (9, 'm5'), (9, 'd1'), (8, 'm5'), (8, 'd1'), (7, 'd1')]


def test_slow_manual_batch_keeps_completed_empty_periods_between_slices(collector):
    c = collector
    c.clock.return_value = c.clock.return_value.replace(day=10, hour=10)
    c.api._manifest(c.cfg, c.native, 20261209, c.calendar)
    request = c.api.archive_request_path(c.cfg)
    c.api.write(request, {'day': 20261209})
    elapsed = Mock(return_value=100)

    class SlowBatch:
        def query_batch(self, codes, period, *_args, **_kwargs):
            elapsed.return_value += 26
            return {code: c.query(period) for code in codes}

    c.query.side_effect = lambda _: HistoryResult((), 'qmt', True)
    with (patch.object(c.api, 'monotonic', elapsed),
          patch('history.bars.HistorySource', return_value=SlowBatch())):
        for period in ('m1', 'm5', 'd1'):
            c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=False)
            assert c.query.call_args.args == (period,)
    assert not request.exists()
    assert [call.args[0] for call in c.query.call_args_list] == ['m1', 'm5', 'd1']
    result = c.api.read(c.archive / 'qmt-archive-20261209.json')
    assert result['state'] == 'published' and len(result['no_data']) == 3


def test_slow_daily_failure_does_not_block_remaining_periods(collector):
    c = collector
    c.clock.return_value = c.clock.return_value.replace(day=10, hour=10)
    day = 20261209
    c.api._manifest(c.cfg, c.native, day, c.calendar)
    elapsed = Mock(return_value=100)
    history = c.query.side_effect

    def slow_incomplete(code, period, start, end, **kwargs):
        if period == 'm1':
            elapsed.return_value += 26
            return HistoryResult((), 'qmt', False)
        return history(code, period, start, end, **kwargs)

    c.query.side_effect = slow_incomplete
    with patch.object(c.api, 'monotonic', elapsed):
        assert not c.api.archived(c.cfg, c.native, recovery_day=day)
        path = c.archive / f'qmt-archive-{day}.json'
        receipt = c.api.read(path)
        assert 'pending_attempt' in receipt and receipt['last_attempt_at_ms'] is None
        assert receipt['failures'] == {f'{CODE}/m1': 'source_incomplete'}
        assert c.api.archived(c.cfg, c.native, recovery_day=day)
        receipt = c.api.read(path)
        assert 'pending_attempt' not in receipt
        assert receipt['failures'] == {f'{CODE}/m1': 'source_incomplete'}
        assert [call.args[1] for call in c.query.call_args_list] == ['m1', 'm5', 'd1']
        assert not c.api.archived(c.cfg, c.native, recovery_day=day)
        c.clock.return_value += timedelta(hours=1)
        assert c.api.archived(c.cfg, c.native, recovery_day=day)
        assert c.query.call_args.args[1] == 'm1'
        assert c.api.read(path)['auto_retry_count'] == 1


def test_slow_range_batch_saves_progress_before_yielding_to_factors(collector):
    from guanheng_manager import archive_range as ar

    c = collector
    elapsed = Mock(return_value=100)
    c.clock.return_value = c.clock.return_value.replace(day=10, hour=10)

    class SlowBatch:
        def query_batch(self, codes, period, start, end, *, as_of):
            elapsed.return_value += 26
            return {code: c.query(code, period, start, end, as_of=as_of, adjustment='none') for code in codes}

    with (patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock),
          patch.object(ar, 'runtime', return_value=c.upstream.return_value),
          patch.object(ar, 'monotonic', elapsed), patch('history.bars.HistorySource', return_value=SlowBatch())):
        ar.submit(c.cfg, dict(start=20261209, end=20261209, symbols=[CODE], periods=['m1', 'd1'], overwrite=True))
        ar.process(c.cfg, c.native, lambda: False, should_yield=lambda: elapsed.return_value >= 125)
    assert ar.status(c.cfg)['state'] == 'queued'
    assert ar.status(c.cfg)['checked'] == 1 and c.query.call_count == 1


@pytest.mark.parametrize('range_job', [False, True])
def test_slow_batch_defers_suspension_and_single_query_to_later_slices(collector, range_job):
    from guanheng_manager import archive_range as ar

    c = collector
    day = 20261209
    c.clock.return_value = c.clock.return_value.replace(day=10, hour=10)
    elapsed = Mock(return_value=100)
    c.verified.return_value = (
        {'SSE': {'510300': {'product': 'ETF'}, '600000': {'product': 'STK'}},
         'SZSE': {'000001': {'product': 'STK'}}}, 'a' * 64, {})
    c.api._manifest(c.cfg, c.native, day, c.calendar)
    calls = []

    class SlowBatch:
        def query_batch(self, codes, period, start, end, *, as_of):
            calls.append(('batch', period))
            if period != 'm1':
                return {code: c.query(code, period, start, end, as_of=as_of, adjustment='none') for code in codes}
            elapsed.return_value += 26
            return {'SSE.510300': HistoryResult((), 'qmt', True),
                    'SZSE.000001': c.query('SZSE.000001', period, start, end, as_of=as_of, adjustment='none')}

        def query_daily_suspensions(self, code, first, last):
            calls.append(('suspension', code))
            elapsed.return_value += 26
            return {day: True}

        def query(self, code, period, start, end, **kwargs):
            calls.append(('single', code))
            return c.query(code, period, start, end, **kwargs)

    with (patch.object(c.api, 'monotonic', elapsed), patch.object(ar, 'monotonic', elapsed),
          patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock),
          patch.object(ar, 'runtime', return_value=c.upstream.return_value),
          patch('history.bars.HistorySource', return_value=SlowBatch())):
        path = c.archive / f'qmt-archive-{day}.json'
        if range_job:
            ar.submit(c.cfg, dict(start=day, end=day, symbols=['000001.SZ', CODE, '600000.SH'],
                                  periods=['m1'], overwrite=True))

        for expected in ([('batch', 'm1')],
                         [('batch', 'm1'), ('suspension', 'SSE.510300')],
                         [('batch', 'm1'), ('suspension', 'SSE.510300'), ('single', 'SSE.600000')]):
            if range_job:
                ar.process(c.cfg, c.native, lambda: False)
            else:
                c.api.archived(c.cfg, c.native, recovery_day=day)
            if len(expected) == 3 and not range_job:
                assert calls[:3] == expected and calls[3:] == [('batch', 'm5'), ('batch', 'd1')]
            else:
                assert calls == expected
            assert (c.archive / 'his/min1/SZSE/000001.dsb').is_file()

        if range_job:
            result = ar.status(c.cfg)
            assert result['state'] == 'completed' and result['checked'] == 3 and result['suspended_count'] == 1
            assert 'batch_results' not in result
        else:
            result = c.api.read(path)
            assert result['state'] == 'published' and f'{CODE}/m1' in result['suspended']
            assert 'pending_attempt' not in result


def test_failed_refresh_preserves_published_receipt_and_resumes_separately(collector):
    c = collector
    c.api.run(c.cfg)
    published = c.archive / 'qmt-archive-20261209.json'
    retry = c.archive / 'qmt-retry-20261209.json'
    before = published.read_bytes()
    request = c.work / 'archive-retry.json'
    c.api.write(request, {'day': 20261209})
    history = c.query.side_effect
    c.query.side_effect = lambda *args, **kwargs: (HistoryResult((), 'qmt', False)
                                                   if args[1] == 'm5' else history(*args, **kwargs))
    c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=True)
    assert published.read_bytes() == before and not request.exists()
    assert c.api.read(retry)['failures'] == {f'{CODE}/m5': 'source_incomplete'}
    c.query.reset_mock()
    c.query.side_effect = history
    c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=True)
    c.query.assert_not_called()
    c.clock.return_value += timedelta(hours=1)
    c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=True)
    assert [call.args[1] for call in c.query.call_args_list] == ['m5']
    assert not retry.exists() and c.api.read(published)['state'] == 'published'
    assert c.api.read(published)['auto_retry_count'] == 1


@pytest.mark.parametrize('state', ['pending', 'published'])
def test_daily_archive_rechecks_legacy_suspensions_preserving_completed_items(collector, state):
    c = collector
    c.api.run(c.cfg)
    path = c.archive / 'qmt-archive-20261209.json'
    record = c.api.read(path)
    record.pop('suspension_evidence_version', None)
    record.update(state=state, finished=[f'{CODE}/m1'], suspended=[f'{CODE}/d1', f'{CODE}/m5'],
                  auto_retry_count=3, next_auto_retry_at_ms=None)
    c.api.write(path, record)
    c.query.reset_mock()

    assert c.api.archived(c.cfg, c.native, writer_idle=True)
    assert [call.args[1] for call in c.query.call_args_list] == ['m5', 'd1']
    result = c.api.read(path)
    assert result['state'] == 'published'
    assert not result['suspended'] and len(result['finished']) == 3


def test_daily_archive_stops_after_three_hourly_retries_and_allows_manual_request(collector):
    c = collector
    history = c.query.side_effect

    def missing_minute(*args, **kwargs):
        if args[1] != 'm1':
            return history(*args, **kwargs)
        c.clock.return_value += timedelta(minutes=2)
        return HistoryResult((), 'qmt', False)

    c.query.side_effect = missing_minute
    c.api.run(c.cfg)
    original = c.archive / 'qmt-archive-20261209.json'
    first = c.api.read(original)
    assert first['auto_retry_count'] == 0
    assert first['last_attempt_at_ms'] == milliseconds(c.clock.return_value)
    assert first['next_auto_retry_at_ms'] - first['last_attempt_at_ms'] == 3_600_000

    for attempt in range(1, 4):
        c.query.reset_mock()
        c.clock.return_value += timedelta(minutes=59, seconds=59)
        assert not c.api.archived(c.cfg, c.native, writer_idle=True)
        c.query.assert_not_called()
        c.clock.return_value += timedelta(seconds=1)
        assert c.api.archived(c.cfg, c.native, writer_idle=True)
        assert [call.args[1] for call in c.query.call_args_list] == ['m1']
        assert c.api.read(original)['auto_retry_count'] == attempt

    record = c.api.read(original)
    assert record['next_auto_retry_at_ms'] is None
    assert record['failures'] == {f'{CODE}/m1': 'source_incomplete'}
    c.clock.return_value += timedelta(hours=2)
    c.query.reset_mock()
    assert not c.api.archived(c.cfg, c.native, writer_idle=True)
    c.query.assert_not_called()
    c.clock.return_value = c.clock.return_value.replace(day=10, hour=10)
    disconnected = grpc.RpcError()
    disconnected.code = lambda: grpc.StatusCode.UNAVAILABLE
    c.query.side_effect = disconnected
    assert not c.api.archived(c.cfg, c.native, recovery_day=20261209)
    assert not c.api.read(original)['final_recovery_done']
    assert c.api.read(original)['final_recovery_started']
    c.query.side_effect = missing_minute
    c.query.reset_mock()
    c.clock.return_value = c.clock.return_value.replace(day=11, hour=8)
    assert c.api.archived(c.cfg, c.native, writer_idle=True, recovery_day=20261210)
    assert [call.args[1] for call in c.query.call_args_list] == ['m1']
    assert c.api.read(original)['final_recovery_done'] is True
    c.query.reset_mock()
    assert not c.api.archived(c.cfg, c.native, writer_idle=True, recovery_day=20261210)
    c.query.assert_not_called()
    request = c.api.archive_request_path(c.cfg)
    c.api.write(request, {'day': 20261209})
    c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=True)
    assert not request.exists() and c.query.call_count == 1
    assert c.api.read(original)['auto_retry_count'] == 3
    assert c.api.read(original)['next_auto_retry_at_ms'] is None


def test_history_resume_stops_at_open_and_requires_original_manifest(collector):
    c = collector
    c.api._manifest(c.cfg, c.native, 20261209, c.calendar)
    c.clock.return_value = datetime(2026, 12, 10, 8, 59, 59, tzinfo=SHANGHAI)
    history = c.query.side_effect

    def cross_open(*args, **kwargs):
        c.clock.return_value += timedelta(seconds=1)
        return history(*args, **kwargs)

    c.query.side_effect = cross_open
    c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=True)
    receipt = c.api.read(c.archive / 'qmt-archive-20261209.json')
    assert receipt['finished'] == [f'{CODE}/m1'] and not receipt['in_progress']
    c.clock.return_value = c.clock.return_value.replace(hour=16)
    path = c.work / 'manifests/20261209.json'
    c.api.write(path, c.api.read(path) | {'symbols': ['159915.SZ']})
    c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=True)
    assert c.query.call_count == 1 and c.verified.call_count == 1


def test_market_scope_and_explicit_subscription_share_feed(tmp_path):
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()))
    with ExitStack() as stack:
        sdk, source = start(stack, tmp_path/'capture', profile)
        terminal = source.terminal
        terminal.subscribe_whole_quote = Mock(return_value=1)
        terminal.unsubscribe_quote = Mock()
        key = sdk.subscribe(markets=['SH', 'SZ'])
        sdk.replace(key, markets=['SH'])
        other = sdk.market.SetSubscription(request(sdk, '000001.SZ'), timeout=2)
        current = sdk._handle(sdk._row(key))
        streams = []
        for handle in (current, other):
            stream = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=handle), timeout=3)
            stack.callback(stream.cancel)
            assert next(stream).batch.snapshot_complete
            streams.append(stream)
        terminal.subscribe_whole_quote.assert_called_once()
        markets, callback = terminal.subscribe_whole_quote.call_args.args
        assert markets == ['SH', 'SZ']
        callback({CODE: terminal.tick, '000001.SZ': terminal.tick, '588493.SH': terminal.tick})
        for stream, code in zip(streams, (CODE, '000001.SZ')):
            assert [t.instrument.stock_code for t in next_ticks(stream).ticks] == [code]
        terminal.sectors['沪深ETF'] = ['510500.SH']
        sdk.reference.ListInstruments(ref.ListInstrumentsRequest(), timeout=2)
        callback({CODE: terminal.tick, '510500.SH': terminal.tick})
        assert [t.instrument.stock_code for t in next_ticks(streams[0]).ticks] == ['510500.SH']
        sdk.unsubscribe(key)
        terminal.unsubscribe_quote.assert_not_called()
        sdk.market.CloseSubscription(other, timeout=2)
        terminal.unsubscribe_quote.assert_called_once_with(1)


def test_market_scope_requires_dynamic_collection_and_exclusive_fields(tmp_path):
    base = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
    with ExitStack() as stack:
        for name, profile in [('business', base), ('fixed', collection_profile(base, [CODE])),
                              ('dynamic', collection_profile(base))]:
            sdk, _ = start(stack, tmp_path/name, profile)
            for markets, codes in [([], []), (['SH'], [CODE]), (['BJ'], []), (['SZ', 'SZ'], [])]:
                req = request(sdk, *codes)
                req.markets.extend(markets)
                with pytest.raises(grpc.RpcError) as invalid:
                    sdk.market.SetSubscription(req, timeout=2)
                assert invalid.value.code() == grpc.StatusCode.INVALID_ARGUMENT
            if name != 'dynamic':
                with pytest.raises(grpc.RpcError) as denied:
                    sdk.subscribe(markets=['SH'])
                assert denied.value.code() == grpc.StatusCode.PERMISSION_DENIED


def test_market_scope_requires_agent_ack_and_replays_after_reconnect(tmp_path):
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()))
    with ExitStack() as stack:
        sdk, source = start(stack, tmp_path/'capture', profile)
        req = request(sdk)
        req.markets.extend(['SH', 'SZ'])
        with patch.object(source, 'call', return_value={}):
            with pytest.raises(grpc.RpcError) as old:
                sdk.market.SetSubscription(req, timeout=2)
            assert old.value.code() == grpc.StatusCode.FAILED_PRECONDITION
        terminal = source.terminal
        terminal.subscribe_whole_quote = Mock(return_value=1)
        terminal.unsubscribe_quote = Mock()
        handle = sdk.market.SetSubscription(req, timeout=2)
        stream = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=handle), timeout=3)
        stack.callback(stream.cancel)
        assert next(stream).batch.snapshot_complete
        terminal.sectors['沪深ETF'] = ['510500.SH']
        source.generation += 1
        with pytest.raises(grpc.RpcError) as stale:
            next_ticks(stream)
        assert stale.value.code() == grpc.StatusCode.OUT_OF_RANGE
        resumed = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=handle), timeout=3)
        stack.callback(resumed.cancel)
        assert next(resumed).batch.snapshot_complete
        callback = terminal.subscribe_whole_quote.call_args.args[1]
        callback({CODE: terminal.tick, '510500.SH': terminal.tick, '000001.SZ': terminal.tick})
        assert {t.instrument.stock_code for t in next_ticks(resumed).ticks} == {'510500.SH', '000001.SZ'}


def test_range_budget_splits_time_then_symbols_without_dropping_tail():
    from history.bars import archive_batches, day_number
    start = date(2026, 1, 1)
    dates = [start + timedelta(days=i) for i in range(365)]
    days = [day_number(d) for d in dates if d.weekday() < 5][:240]
    for period, cost, count in [('m1', 240, 6), ('m5', 48, 2), ('d1', 1, 1)]:
        assert len(list(archive_batches([CODE], days, [period]))) == count
        symbols = list(range(33))
        for window in (days[:1], days[:20], days):
            batches = list(archive_batches(symbols, window, [period]))
            assert all(len(group) <= 16 and len(group)*len(chunk)*cost <= 10000
                       for _, chunk, group in batches)
            assert sorted((day, code) for _, chunk, group in batches for day in chunk for code in group) == [
                (day, code) for day in window for code in symbols]


def test_sdk_batch_overflow_bisects_symbols_then_midnight_without_retrying_queue():
    from history.bars import BAR_METADATA
    from qmt.proxy.v1 import history_pb2 as hist
    calls = []
    start = datetime(2024, 1, 4, tzinfo=SHANGHAI)
    end = start + timedelta(days=2)
    trailers = BAR_METADATA + (('x-qmt-as-of-ms', str(milliseconds(end))),)
    error = grpc.RpcError()
    error.code = lambda: grpc.StatusCode.RESOURCE_EXHAUSTED
    error.trailing_metadata = lambda: trailers + (('x-qmt-error-code', 'BAR_LIMIT'),)

    def reply(req, timeout, metadata):
        calls.append(req.as_of_ms)
        if len(req.instruments) > 1 or req.range.end_ms - req.range.start_ms > 86400000:
            raise error
        response = hist.QueryBarsBatchResponse(results=[
            dict(instrument=req.instruments[0], bars=[dict(time=req.range.start_ms//1000)])])
        return response, SimpleNamespace(trailing_metadata=lambda: trailers)

    rpc = SimpleNamespace(with_call=reply)
    source = HistorySource(SimpleNamespace(history=SimpleNamespace(QueryBarsBatch=rpc), timeout=2))
    codes = ['SSE.510300', 'SZSE.000001']
    result = source.query_batch(codes, 'd1', start, end)
    assert calls == [0] + [milliseconds(end)] * 6
    for series in result.values():
        assert [row.time for row in series.bars] == [start, start + timedelta(days=1)]
    error.trailing_metadata = lambda: (('x-qmt-error-code', 'QUEUE_FULL'),)
    with pytest.raises(grpc.RpcError):
        source.query_batch(codes, 'd1', start, end)
    assert len(calls) == 8


@pytest.mark.parametrize('period', ['m1', 'm5', 'd1'])
def test_range_sdk_proxy_agent_and_dsb(tmp_path, period):
    from proxy.collection_archive import bar_path, sync_batch
    codes = [CODE, '000001.SZ']
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()), codes)
    midnight = datetime(2024, 1, 4, tzinfo=SHANGHAI)
    days = [DAY, DAY+1]
    stamps = expected_recent(days, period, midnight, midnight + timedelta(days=2))

    def quotes(**query):
        assert query['dividend_type'] == 'none' and not query['subscribe']
        assert query['start_time'] == '20240104000000' and query['end_time'] == '20240106000000'
        rows = [dict(time=milliseconds(t), open=2, high=3, low=1, close=2.1, volume=2, amount=420) for t in stamps]
        return {code: Frame(rows) for code in query['stock_code']}

    with ExitStack() as stack, patch('proxy.services.datetime', wraps=datetime) as clock:
        clock.now.return_value = midnight.replace(day=5, hour=16)
        sdk, agent = start(stack, tmp_path/'proxy', profile)
        reads = agent.terminal.get_market_data_ex = Mock(side_effect=quotes)
        from proxy.collection_archive import Dsb
        codec = Dsb(os.environ['WT_TEST_DSB']) if os.environ.get('WT_TEST_DSB') else Files()
        codec.publish = Mock(wraps=codec.publish)
        results = list(sync_batch(codec, HistorySource(sdk), tmp_path, codes, period, days, overwrite=False))
        assert len(results) == 4 and all(not error for _, _, error, _ in results)
        assert reads.call_count == 1 and codec.publish.call_count == 2
        assert all(version is None for _, _, _, version in results)
        for code in codes:
            current = codec.read(tmp_path/bar_path(code, period))
            assert len(current) == len(stamps)
            assert all((row.open, row.high, row.low, row.close, row.vol, row.money)
                       == (2, 3, 1, 2.1, 200, 420) for row in current)


@pytest.mark.parametrize('overwrite', [True, False])
def test_range_trusts_batch_and_preserves_existing_bars_on_empty_day(tmp_path, overwrite):
    from proxy.collection_archive import NO_DATA, bar_path, sync_batch
    codec = Files()
    path = tmp_path/bar_path(CODE, 'd1')
    days = [20261208, 20261209]
    codec.publish(path, [Bar(date=d, open=1, high=1, low=1, close=1) for d in [20261207, *days]], 'd')
    start = datetime(2026, 12, 8, tzinfo=SHANGHAI)
    day_bar = SourceBar(start, 2, 2, 2, 2, 10, 20)

    class Source:
        def query_batch(self, *args, **kwargs):
            return {'SSE.510300': HistoryResult((day_bar,), 'qmt', True)}

        query = Mock()
        query_daily_suspensions = Mock(return_value={days[1]: False})

    source = Source()
    result = list(sync_batch(codec, source, tmp_path, [CODE], 'd1', days, overwrite=overwrite))
    source.query.assert_not_called()
    source.query_daily_suspensions.assert_called_once_with('SSE.510300', days[1], days[1])
    assert [r[2] for r in result] == [None, NO_DATA]
    assert [row.close for row in codec.read(path)] == [1, 2 if overwrite else 1, 1]


@pytest.mark.parametrize('hour, pauses', [(8, False), (21, True)])
def test_prior_day_range_keeps_running_at_open_and_yields_to_automatic_archive(collector, hour, pauses):
    from guanheng_manager import archive_range as ar
    c = collector
    c.native['archive_after'] = time(22)
    c.api._manifest(c.cfg, c.native, 20261209, c.calendar)
    c.clock.return_value = datetime(2026, 12, 10, hour, 59, tzinfo=SHANGHAI)
    payload = dict(start=20261209, end=20261209, symbols=[], latest_manifest=True, periods=['m1', 'm5', 'd1'])
    with patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock), \
            patch.object(ar, '_native', return_value=c.native), patch.object(ar, 'runtime', return_value=dict(
                source_id='mock', role='fullpush', agent_ready=True, calendar_version='v1')):
        for invalid in [dict(end=20261210), dict(start=20261205, end=20261206), dict(periods=[]),
                        dict(symbols=['../510300.SH'], latest_manifest=False), dict(overwrite='true')]:
            with pytest.raises(ValueError):
                ar.submit(c.cfg, payload | invalid)
        job = ar.submit(c.cfg, payload)
        assert job['total'] == 3
        with pytest.raises(ValueError):
            ar.submit(c.cfg, payload)
        history = c.query.side_effect

        def cross_open(*args, **kwargs):
            c.clock.return_value += timedelta(minutes=1)
            return history(*args, **kwargs)

        c.query.side_effect = cross_open
        ar.process(c.cfg, c.native, lambda: False)
        if pauses:
            assert ar.status(c.cfg)['state'] == 'paused' and ar.status(c.cfg)['checked'] == 1
            ar.process(c.cfg, c.native, lambda: False)
        assert ar.status(c.cfg)['state'] == 'completed' and ar.status(c.cfg)['checked'] == 3
        assert [call.args[1] for call in c.query.call_args_list] == ['m1', 'm5', 'd1']
        assert not list(c.archive.glob('qmt-archive-*.json'))


def test_range_stop_is_bound_to_job_and_does_not_cancel_daily_archive(collector):
    from guanheng_manager import archive_range as ar
    c = collector
    with patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock):
        payload = dict(start=20261204, end=20261207, symbols=[CODE, CODE], periods=['d1'])
        job = ar.submit(c.cfg, payload)
        assert job['total'] == 2
        ar.cancel(c.cfg, job['id'])
        ar.check_cancel(c.work)
        assert ar.status(c.cfg)['state'] == 'cancelled'
        ar.submit(c.cfg, payload)
        with pytest.raises(ValueError):
            ar.cancel(c.cfg, job['id'])
        assert ar.status(c.cfg)['state'] == 'queued'
        assert not c.api.archive_request_path(c.cfg).exists()


def test_daily_retry_after_midnight_keeps_previous_trade_date(collector):
    c = collector
    c.clock.return_value = datetime(2026, 12, 9, 23, 35, tzinfo=SHANGHAI)
    history = c.query.side_effect
    c.query.side_effect = lambda *args, **kwargs: HistoryResult((), 'qmt', False)
    c.api.run(c.cfg)
    c.query.reset_mock()
    c.query.side_effect = history
    c.clock.return_value += timedelta(minutes=59)
    c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=True)
    c.query.assert_not_called()
    c.clock.return_value += timedelta(minutes=1)
    c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=True)
    assert [call.args[2].day for call in c.query.call_args_list] == [9, 9, 9]
    receipt = c.api.read(c.archive / 'qmt-archive-20261209.json')
    assert receipt['auto_retry_count'] == 1 and receipt['state'] == 'published'
    assert not (c.archive / 'qmt-archive-20261210.json').exists()


def test_range_listing_change_isolates_one_denied_symbol(tmp_path):
    from proxy.collection_archive import sync_batch

    class Denied(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.PERMISSION_DENIED

    class Source:
        def query_batch(self, *args, **kwargs):
            raise Denied()

        def query(self, code, period, start, end, **kwargs):
            if code != 'SSE.510300':
                raise Denied()
            return HistoryResult((SourceBar(start, 2, 2, 2, 2, 1, 2),), 'qmt', True)

    result = list(sync_batch(Files(), Source(), tmp_path, [CODE, '000001.SZ'], 'd1', [DAY], overwrite=False))
    assert [item[2] for item in result] == [None, 'PERMISSION_DENIED']


def test_batch_reuses_first_proxy_time_across_minute_boundary(tmp_path):
    codes = ['%06d.SH' % n for n in range(600000, 600017)]
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()), codes)
    first = datetime(2024, 1, 4, 10, tzinfo=SHANGHAI)
    next_minute = first + timedelta(minutes=1)
    client_time = next_minute + timedelta(milliseconds=50)
    observed = client_time - timedelta(milliseconds=150)
    rows = Frame([dict(time=milliseconds(t), open=2, high=3, low=1, close=2, volume=1, amount=2)
                  for t in (first, next_minute)])
    with ExitStack() as stack, patch('proxy.services.datetime', wraps=datetime) as clock:
        clock.now.return_value = observed
        sdk, agent = start(stack, tmp_path/'clock', profile)
        received = []

        def read(**kwargs):
            received.append(kwargs['stock_code'])
            clock.now.return_value = observed + timedelta(milliseconds=300)
            return {code: rows for code in kwargs['stock_code']}

        agent.terminal.get_market_data_ex = read
        result = HistorySource(sdk).query_batch(['SSE.' + s[:6] for s in codes], 'm1', first,
                                                next_minute + timedelta(seconds=1), as_of=client_time)
        assert received == [codes[:16], codes[16:]]
        assert all([bar.time for bar in r.bars] == [first] for r in result.values())


def test_one_minute_budget_real_grpc_boundary(tmp_path):
    from history.bars import day_number
    first = datetime(2024, 1, 4, tzinfo=SHANGHAI)
    dates = [first + timedelta(days=i) for i in range(70)]
    sessions = [stamp for stamp in dates if stamp.weekday() < 5][:42]
    days = [day_number(stamp) for stamp in sessions]
    end = sessions[40] + timedelta(days=1)
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()), [CODE])
    # The synthetic 41/42-session boundary counts every weekday, including Spring Festival.
    profile['calendar_weekday_closures'] = {'SH': [], 'SZ': []}
    with ExitStack() as stack, patch('proxy.services.datetime', wraps=datetime) as clock:
        clock.now.return_value = datetime(2024, 4, 1, 16, tzinfo=SHANGHAI)
        sdk, agent = start(stack, tmp_path/'proxy', profile, rpc_timeout_seconds=10)
        sdk.timeout = 10
        agent.terminal.get_trading_calendar = lambda exchange, lo, hi: [d for d in days if int(lo) <= d <= int(hi)]
        rows = [dict(time=milliseconds(stamp), open=2, high=3, low=1, close=2, volume=1, amount=2)
                for stamp in expected_recent(days[:41], 'm1', first, end)]
        reads = agent.terminal.get_market_data_ex = Mock(return_value={CODE: Frame(rows)})
        source = HistorySource(sdk)
        result = source.query_batch(['SSE.510300'], 'm1', first, end)
        assert len(result['SSE.510300'].bars) == 9840
        reads.assert_called_once()
        extended = source.query_batch(['SSE.510300'], 'm1', first, sessions[41] + timedelta(days=1))
        assert extended == result
        assert reads.call_count == 3


def test_management_range_endpoint_runs_on_collection_cycle(collector):
    from guanheng_manager import archive_range as ar
    from guanheng_manager.http import admin_action
    c = collector
    c.clock.return_value = c.clock.return_value.replace(hour=10)
    folder = c.job / '1'
    folder.mkdir()
    c.api.write(folder/'collection.json', c.cfg)
    active = {'collection': dict(config_version=1, pid=123)}
    app = SimpleNamespace(mutation=threading.Lock(), closing=threading.Event(), intent=lambda: {},
                          store=SimpleNamespace(config=c.job, current=lambda: (1, {})),
                          guardian=SimpleNamespace(snapshot=lambda: active))
    route = '/api/collection/range'
    payload = dict(start=20261208, end=20261208, periods=['d1'], symbols=[CODE])
    with patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock), \
            patch.object(ar, 'runtime', return_value=dict(source_id='mock', role='fullpush',
                                                         agent_ready=True, calendar_version='v1')):
        job = admin_action(app, 'POST', route, lambda: payload)
        assert job['state'] == 'queued'
        c.api._archive_cycle(c.cfg, c.native, lambda: False, writer_idle=False)
        result = admin_action(app, 'GET', route, None)
        assert result['state'] == 'completed' and result['checked'] == result['total'] == 1
        assert (c.archive / 'his/day/SSE/510300.dsb').is_file()
        assert not list(c.archive.glob('qmt-archive-*.json'))


@pytest.mark.parametrize('first', [date(2024, 1, 1), date(2025, 1, 1), date(2024, 2, 29)])
def test_daily_batch_fixed_731_days(first):
    from history.bars import archive_batches, day_number

    days = [day_number(first + timedelta(days=i)) for i in [0, 730, 731]]
    batches = list(archive_batches([CODE], days, ['d1']))
    assert [window for _, window, _ in batches] == [days[:2], days[2:]]


def test_resume_uses_frozen_batches_across_short_tail(monkeypatch):
    from history import bars

    days = [20240102, 20250102, 20260102]
    symbols = list(range(17))
    periods = ['d1', 'm1']
    windows = list(bars.archive_windows(days, periods))
    original = list(bars.archive_batches(symbols, days, periods))
    monkeypatch.setitem(bars.MAX_BATCH_DAYS, '1d', 366)
    checked = 0
    for i, (_, chunk, group) in enumerate(original):
        assert list(bars.archive_batches(symbols, days, periods, windows=windows, checked=checked)) == original[i:]
        checked += len(chunk) * len(group)
    for bad in (1, checked + 1):
        with pytest.raises(ValueError):
            list(bars.archive_batches(symbols, days, periods, windows=windows, checked=bad))


def test_daily_range_grpc_splits_after_731_days(tmp_path):
    from history.bars import archive_batches, day_number
    from proxy.collection_archive import bar_path, sync_batch

    first = datetime(2024, 1, 2, tzinfo=SHANGHAI)
    stamps = [first + timedelta(days=i) for i in range(733) if (first + timedelta(days=i)).weekday() < 5]
    days = [day_number(t) for t in stamps]
    codes = [CODE, '000001.SZ']
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()), codes)
    with ExitStack() as stack, patch('proxy.services.datetime', wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 1, 10, 16, tzinfo=SHANGHAI)
        sdk, agent = start(stack, tmp_path/'proxy', profile)
        agent.terminal.get_trading_calendar = lambda exchange, lo, hi: [d for d in days if int(lo) <= d <= int(hi)]
        rows = [dict(time=milliseconds(t), open=2, high=3, low=1, close=2, volume=1, amount=2) for t in stamps]
        reads = agent.terminal.get_market_data_ex = Mock(return_value={code: Frame(rows) for code in codes})
        source = HistorySource(sdk)
        extended = source.query_batch(['SSE.510300'], 'd1', first, first + timedelta(days=732))
        assert len(extended['SSE.510300'].bars) == sum(t < first + timedelta(days=732) for t in stamps)
        assert reads.call_count == 2
        reads.reset_mock()
        codec = Files()
        for period, window, group in archive_batches(codes, days, ['d1']):
            results = list(sync_batch(codec, source, tmp_path, group, period, window, overwrite=False))
            assert all(not error for _, _, error, _ in results)
        assert reads.call_count == 2
        assert reads.call_args_list[0].kwargs['end_time'] == '20260102000000'
        for code in codes:
            assert [bar.date for bar in codec.read(tmp_path/bar_path(code, 'd1'))] == days


def test_range_only_skips_verified_unchanged_history(tmp_path):
    from proxy.collection_archive import bar_path, sync_batch
    codec = Files()
    path = tmp_path/bar_path(CODE, 'd1')
    start = datetime(2026, 12, 8, tzinfo=SHANGHAI)
    def history(code, period, lower, upper, **kw):
        return HistoryResult((SourceBar(lower, 2, 2, 2, 2, 10, 20),), 'qmt', True)
    source = Mock()
    source.query.side_effect = history
    def run(days, overwrite=False):
        result = list(sync_batch(codec, source, tmp_path, [CODE], 'd1', days, overwrite=overwrite))
        assert len(result) == len(days) and not any(r[2] for r in result)
    run([20261208])
    run([20261208, 20261209])
    assert source.query.call_args.args[2] == start + timedelta(days=1)
    run([20261208, 20261209])
    assert source.query.call_count == 2
    run([20261208], True)
    assert source.query.call_count == 3
    path.unlink()
    run([20261208])
    assert source.query.call_count == 4


def test_range_stop_during_final_query(collector):
    from guanheng_manager import archive_range as ar
    from proxy.collection_archive import bar_path
    c = collector
    c.clock.return_value = datetime(2026, 12, 10, 8, 30, tzinfo=SHANGHAI)
    payload = dict(start=20261209, end=20261209, symbols=[CODE], periods=['d1'])
    with patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock), \
            patch.object(ar, 'runtime', return_value=dict(source_id='mock', role='fullpush',
                                                           agent_ready=True, calendar_version='v1')):
        job = ar.submit(c.cfg, payload)
        history = c.query.side_effect
        def cancel(*args, **kwargs):
            ar.cancel(c.cfg, job['id'])
            return history(*args, **kwargs)
        c.query.side_effect = cancel
        ar.process(c.cfg, c.native, lambda: False)
        assert ar.status(c.cfg)['state'] == 'cancelled'
        assert not (c.archive/bar_path(CODE, 'd1')).exists()
        assert not (c.work/'archive-range-stop.json').exists()
        new = ar.submit(c.cfg, payload)
        assert not ar._checkpoint(c.work, dict(job, state='completed'))
        assert ar.status(c.cfg)['id'] == new['id']
        c.query.side_effect = OSError
        ar.process(c.cfg, c.native, lambda: False)
        assert ar.status(c.cfg)['error_counts'] == {'OSError': 1}


def test_range_counts_suspensions_and_successful_empty_results(collector):
    from guanheng_manager import archive_range as ar
    from proxy.collection_archive import bar_path

    c = collector
    c.clock.return_value = datetime(2026, 12, 11, 8, 30, tzinfo=SHANGHAI)
    days = [20261208, 20261209, 20261210]
    old = c.archive / bar_path(CODE, 'd1')
    Files().publish(old, [Bar(date=days[0], open=2, high=2, low=2, close=2)], 'd')
    before = old.read_bytes()
    pause_next = False

    class Source:
        def query_batch(self, codes, period, *args, **kwargs):
            return {code: HistoryResult((), 'qmt', True) for code in codes}

        query_daily_suspensions = Mock(return_value={days[1]: True})
        query = c.query

    payload = dict(start=days[0], end=days[-1], symbols=[CODE], periods=['d1', 'm1'], overwrite=True)
    ready = dict(source_id='mock', role='fullpush', agent_ready=True, calendar_version='v1')
    with patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock), \
            patch.object(ar, 'runtime', return_value=ready), \
            patch('history.bars.HistorySource', return_value=Source()):
        ar.submit(c.cfg, payload)

        def pause_between_batches(_work, job=None):
            nonlocal pause_next
            if job and job['checked'] == 3:
                pause_next = True
            return checkpoint(_work, job)

        checkpoint = ar._checkpoint
        with patch.object(ar, '_checkpoint', side_effect=pause_between_batches):
            ar.process(c.cfg, c.native, lambda: pause_next)
        assert ar.status(c.cfg)['checked'] == 3
        assert ar.status(c.cfg)['suspended_count'] == 1
        assert ar.status(c.cfg)['retained_on_empty_count'] == 1
        ar.process(c.cfg, c.native, lambda: False)

    job = ar.status(c.cfg)
    assert job['state'] == 'completed' and job['checked'] == 6 and not job['failed']
    assert job['suspended_count'] == 2
    assert job['suspended'] == {str(days[1]): [f'{CODE}/d1', f'{CODE}/m1']}
    assert job['no_data_count'] == 4
    assert job['retained_on_empty_count'] == 1
    assert job['retained_on_empty'] == [f'{days[0]} {CODE}/d1']
    assert [call.args for call in Source.query_daily_suspensions.call_args_list] == [
        ('SSE.510300', days[0], days[-1]),
        ('SSE.510300', days[0], days[-1]),
    ]
    c.query.assert_not_called()
    assert old.read_bytes() == before
    assert not (c.archive/bar_path(CODE, 'm1')).exists()


def test_range_distinguishes_transient_recovery_from_permanent_failures(collector):
    from guanheng_manager import archive_range as ar
    from guanheng_manager.connections import RuntimeUnavailable
    from proxy.collection_archive import ArchiveLockBusy

    c = collector
    c.clock.return_value = datetime(2026, 12, 10, 8, 30, tzinfo=SHANGHAI)
    payload = dict(start=20261209, end=20261209, symbols=[CODE], periods=['d1'])
    ready = dict(source_id='mock', role='fullpush', agent_ready=True, calendar_version='v1')
    with patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock):
        # 1) 瞬时网络超时、Agent 未就绪、归档锁占用：保留进度并继续排队，恢复后自动完成。
        job = ar.submit(c.cfg, payload)
        with patch.object(ar, 'runtime', side_effect=RuntimeUnavailable('timeout', retryable=True)):
            ar.process(c.cfg, c.native, lambda: False)
            assert ar.status(c.cfg)['state'] == 'queued' and ar.status(c.cfg)['checked'] == 0
        with patch.object(ar, 'runtime', return_value=dict(ready, agent_ready=False)):
            ar.process(c.cfg, c.native, lambda: False)
            assert ar.status(c.cfg)['state'] == 'queued' and '未就绪' in ar.status(c.cfg)['reason']
        with patch.object(ar, 'runtime', return_value=ready), \
                patch('proxy.collection_archive.publication_lease', side_effect=ArchiveLockBusy('busy')):
            ar.process(c.cfg, c.native, lambda: False)
            assert ar.status(c.cfg)['state'] == 'queued' and '下一轮调度' in ar.status(c.cfg)['reason']
        with patch.object(ar, 'runtime', return_value=ready):
            ar.process(c.cfg, c.native, lambda: False)
            final = ar.status(c.cfg)
            assert final['state'] == 'completed' and final['checked'] == 1 and 'reason' not in final
            assert final['id'] == job['id']

        # 2) 协议版本不兼容、日历版本变化、配对来源变化、计划损坏：进入 failed 并提示。
        for fault, match in (
            (RuntimeUnavailable('上游运行协议版本过低，请升级 Proxy', retryable=False), '升级 Proxy'),
            (dict(ready, calendar_version='v2'), '日历版本已变化'),
        ):
            ar.submit(c.cfg, payload)
            effect = dict(side_effect=fault) if isinstance(fault, Exception) else dict(return_value=fault)
            with patch.object(ar, 'runtime', **effect):
                ar.process(c.cfg, c.native, lambda: False)
            assert ar.status(c.cfg)['state'] == 'failed' and match in ar.status(c.cfg)['reason']

        sourced = ar.submit(c.cfg, payload)
        ar.write(c.work / 'archive-range.json', dict(sourced, source='old-source'))
        with patch.object(ar, 'runtime', return_value=ready):
            ar.process(c.cfg, c.native, lambda: False)
        assert ar.status(c.cfg)['state'] == 'failed' and '来源已变化' in ar.status(c.cfg)['reason']

        ar.submit(c.cfg, payload)
        ar.write(c.work / 'archive-range-plan.json', {'corrupt': True})
        with patch.object(ar, 'runtime', return_value=ready):
            ar.process(c.cfg, c.native, lambda: False)
        assert ar.status(c.cfg)['state'] == 'failed' and '损坏' in ar.status(c.cfg)['reason']


@pytest.mark.parametrize("rpc_status, batch", [
    (grpc.StatusCode.UNAVAILABLE, False),
    (grpc.StatusCode.DEADLINE_EXCEEDED, True),
    (grpc.StatusCode.RESOURCE_EXHAUSTED, True),
    (grpc.StatusCode.RESOURCE_EXHAUSTED, False),
])
def test_range_resumes_from_last_committed_batch(collector, rpc_status, batch):
    from guanheng_manager import archive_range as ar

    c = collector
    symbols = [CODE, '000001.SZ'] if batch else [CODE]
    payload = dict(start=20261208, end=20261208, symbols=symbols,
                   periods=['m1', 'd1'], overwrite=True)
    ready = dict(source_id='mock', role='fullpush', agent_ready=True, calendar_version='v1')
    error = grpc.RpcError()
    error.code = lambda: rpc_status
    if rpc_status == grpc.StatusCode.RESOURCE_EXHAUSTED:
        error.details = lambda: HISTORY_BUSY
    history = c.query.side_effect
    observed = []

    class Source:
        def query_batch(self, codes, period, start, end, **kw):
            observed.append(period)
            if period == 'd1' and observed.count('d1') == 1:
                raise error
            return {code: history(code, period, start, end, adjustment='none', **kw) for code in codes}

        def query(self, code, period, start, end, **kw):
            observed.append(period)
            if period == 'd1' and observed.count('d1') == 1:
                raise error
            return history(code, period, start, end, **kw)

    with patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock), \
            patch.object(ar, 'runtime', return_value=ready), patch('history.bars.HistorySource', return_value=Source()):
        job = ar.submit(c.cfg, payload)
        ar.process(c.cfg, c.native, lambda: False)
        retry = ar.status(c.cfg)
        assert retry['state'] == 'queued' and retry['id'] == job['id']
        assert retry['checked'] == len(symbols) and retry['failed'] == 0
        reason = '通道繁忙' if rpc_status == grpc.StatusCode.RESOURCE_EXHAUSTED else rpc_status.name
        assert reason in retry['reason']
        ar.process(c.cfg, c.native, lambda: False)
        finished = ar.status(c.cfg)
        assert finished['state'] == 'completed' and finished['id'] == job['id']
        assert finished['checked'] == 2 * len(symbols) and finished['failed'] == 0
        assert observed == ['m1', 'd1', 'd1']


def test_invalid_archive_request_is_released(collector):
    request = collector.api.archive_request_path(collector.cfg)
    request.write_text('{"day": 20261232}')
    collector.api._archive_cycle(collector.cfg, collector.native, lambda: False, writer_idle=True)
    assert not request.exists()
    quarantined, = request.parent.glob('archive-retry-invalid-*.json')
    assert quarantined.read_text() == '{"day": 20261232}'


def test_dsb_replace_waits_for_windows_reader(tmp_path):
    from proxy.collection_archive import _replace_dsb

    stage, target = tmp_path/'stage.dsb', tmp_path/'history.dsb'
    stage.write_bytes(b'new')
    target.write_bytes(b'previous')
    replace = os.replace
    busy = PermissionError()
    busy.winerror = 32

    errors = iter([busy, busy, None])
    def publish(source, destination):
        assert target.read_bytes() == b'previous'
        error = next(errors)
        if error:
            raise error
        replace(source, destination)

    with patch('proxy.collection_archive.os.replace', side_effect=publish) as move, \
            patch('proxy.collection_archive.sleep') as delay:
        _replace_dsb(stage, target)
        assert move.call_count == 3 and delay.call_count == 2
    assert target.read_bytes() == b'new'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX Writer')
def test_quote_factory_prefers_its_own_sdk_without_empty_search_paths(collector):
    from guanheng_manager.writer import _library_path

    cwd = str(collector.work)
    assert _library_path(cwd, '') == cwd
    assert _library_path(cwd, f'/old/sdk::{cwd}:/vendor:') == f'{cwd}:/old/sdk:/vendor'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX Writer')
def test_posix_writer_exec_keeps_registered_pid_and_workspace_lock(collector):
    from guanheng_manager.writer import PosixWriter

    work = collector.work
    with (work/'child-lock').open('wb') as lock:
        registered = []
        command = [sys.executable, '-B', '-c',
                   'import os, sys; os.fstat(int(sys.argv[1])); print(os.getpid(), file=open("pid", "w"))',
                   str(lock.fileno())]
        writer = PosixWriter(command, work, lock, registered.append)
        try:
            assert writer.child.wait(timeout=3) == 0
        finally:
            writer.stop()
        assert int((work/'pid').read_text()) == registered[0]


def test_staged_daily_publish_preserves_prior_verified_coverage(tmp_path):
    from proxy.collection_archive import bar_path, publish_period, sync_batch

    codec = Files()
    staging = tmp_path / 'staging'
    published = tmp_path / 'history'
    relative = bar_path(CODE, 'd1')

    def history(code, period, lower, upper, **kw):
        stamps = [lower + timedelta(days=i) for i in range((upper - lower).days)]
        return HistoryResult(tuple(SourceBar(t, 2, 2, 2, 2, 10, 20) for t in stamps), 'qmt', True)

    source = Mock()
    source.query.side_effect = history
    # 先通过 QMT 核验发布 20261208 和 20261209
    assert not any(r[2] for r in sync_batch(codec, source, published, [CODE], 'd1', [20261208, 20261209], overwrite=False))
    assert source.query.call_count == 1

    # 20261210 由 WT 工作区直接发布完整日线（未经 QMT 查询核验）
    codec.publish(staging / relative, [Bar(date=20261210, open=3, high=3, low=3, close=3, vol=10, money=30)], 'd')
    state = ({}, set(), {}, set(), set())
    assert publish_period(codec, source, staging, published, 20261210, [CODE], 'd1', reconcile=False,
                          state=state, should_stop=None, suspension_cache={}, retained_on_empty=set())
    assert source.query.call_count == 1

    # 再次对 20261208..20261210 区间补数：前两日核验缓存仍有效（直接跳过），仅查询未经 QMT 核验的 20261210
    result = list(sync_batch(codec, source, published, [CODE], 'd1', [20261208, 20261209, 20261210], overwrite=False))
    assert not any(r[2] for r in result)
    assert source.query.call_count == 2
    assert source.query.call_args.args[2] == datetime(2026, 12, 10, tzinfo=SHANGHAI)


def test_prefetch_skips_covered_days_and_overlaps_suspension_check(tmp_path):
    from guanheng_manager.archive_range import _RangeReader
    from proxy.collection_archive import batch_bounds, sync_batch
    started, checked = threading.Event(), threading.Event()
    symbols, codes = [CODE, '000001.SZ'], ['SSE.510300', 'SZSE.000001']
    days = [20261208, 20261209]
    codec = Files()
    requests = []

    class Source:
        def query_batch(self, items, period, start, end, **kw):
            requests.append((items, period, start, end))
            if period == 'm1':
                return {items[0]: HistoryResult((), 'qmt', True)}
            if self is worker and start.day == 8:
                started.set()
                assert checked.wait(2)
            return {code: HistoryResult((SourceBar(start, 2, 2, 2, 2, 10, 20),), 'qmt', True) for code in items}

        def query_daily_suspensions(self, *args):
            assert self is main and started.wait(2)
            checked.set()
            return {days[0]: True}

    main, worker = Source(), Source()
    # 首只证券已覆盖首日，次日两只都缺。预取和消费都应切成两个窗口。
    list(sync_batch(codec, main, tmp_path, symbols[:1], 'd1', days[:1], overwrite=False))
    requests.clear()
    with patch('history.bars.HistorySource', return_value=worker), closing(
            _RangeReader(main, Mock, tmp_path, False, lambda: False)) as reader:
        for period, window, group in reader.batches([('m1', days[:1], symbols[:1]), ('d1', days, symbols)]):
            outcomes = list(sync_batch(codec, reader, tmp_path, group, period, window, overwrite=False,
                                       on_window_read=reader.window_read))
            assert len(outcomes) == len(window) * len(group)
            if period == 'd1':
                assert all(error is None for _, _, error, _ in outcomes)
    assert checked.is_set()
    assert requests == [(codes[:1], 'm1', *batch_bounds(days[:1])),
                        (codes[1:], 'd1', *batch_bounds(days[:1])),
                        (codes, 'd1', *batch_bounds(days[1:]))]


def test_range_prefetch_overlaps_publication_and_never_commits_the_next_batch(collector):
    from guanheng_manager import archive_range as ar
    from proxy.collection_archive import bar_path

    c = collector
    started, published = threading.Event(), threading.Event()
    calls = []
    codec = Files()
    write = codec.publish

    def publish(path, rows, period):
        if period == 'm1':
            assert started.wait(2)
            assert ar.status(c.cfg)['checked'] == 0
            write(path, rows, period)
            published.set()
        else:
            write(path, rows, period)

    class Source:
        def query_batch(self, codes, period, start, end, **kw):
            calls.append(period)
            if period == 'd1':
                started.set()
                assert published.wait(2)
            return {code: c.query.side_effect(code, period, start, end, adjustment='none', **kw) for code in codes}

    codec.publish = publish
    payload = dict(start=20261208, end=20261208, symbols=[CODE], periods=['m1', 'd1'], overwrite=True)
    ready = dict(source_id='mock', role='fullpush', agent_ready=True, calendar_version='v1')
    with patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock), \
            patch.object(ar, 'runtime', return_value=ready), patch('proxy.collection_archive.Dsb', return_value=codec), \
            patch('history.bars.HistorySource', side_effect=lambda _: Source()):
        ar.submit(c.cfg, payload)
        ar.process(c.cfg, c.native, lambda: False)
        assert ar.status(c.cfg)['state'] == 'completed'
        assert ar.status(c.cfg)['checked'] == 2
        assert calls == ['m1', 'd1']
        assert len(codec.read(c.archive/bar_path(CODE, 'm1'))) == 240
        assert len(codec.read(c.archive/bar_path(CODE, 'd1'))) == 1


@pytest.mark.parametrize('reason', [HISTORY_BUSY, 'QMT channel queue full', 'QMT workers in use', 'BAR_LIMIT'])
def test_busy_transport_is_distinct_from_oversized_bar_reply(reason):
    from proxy.collection_archive import history_query_busy
    error = grpc.RpcError()
    error.code = lambda: grpc.StatusCode.RESOURCE_EXHAUSTED
    error.details = lambda: reason
    assert history_query_busy(error) == (reason != 'BAR_LIMIT')


@pytest.mark.parametrize('failure', ['init', 'sqlite', 'busy', 'cancel'])
def test_range_prefetch_failure_does_not_invalidate_published_batch(collector, failure):
    from guanheng_manager import archive_range as ar
    from proxy.collection_archive import bar_path

    c = collector
    ready = dict(source_id='mock', role='fullpush', agent_ready=True, calendar_version='v1')
    payload = dict(start=20261208, end=20261208, symbols=[CODE], periods=['m1', 'd1'], overwrite=True)
    calls = []
    waiting = threading.Event()
    release = threading.Event()

    class Source:
        def query_batch(self, codes, period, start, end, **kw):
            calls.append(period)
            if period == 'd1' and calls.count('d1') == 1:
                if failure == 'busy':
                    error = grpc.RpcError()
                    error.code = lambda: grpc.StatusCode.RESOURCE_EXHAUSTED
                    error.details = lambda: 'QMT channel queue full'
                    raise error
                if failure == 'cancel':
                    waiting.set()
                    assert release.wait(2)
            return {code: c.query.side_effect(code, period, start, end, adjustment='none', **kw) for code in codes}

    def client(_):
        if failure == 'sqlite' and calls:
            import sqlite3
            raise sqlite3.OperationalError('subscription database locked')
        if failure == 'init' and calls:
            raise OSError('cannot open another connection')
        return SimpleNamespace(close=release.set)

    with patch.object(ar, '_calendar', return_value=c.calendar), patch.object(ar, '_clock', c.clock), \
            patch.object(ar, 'runtime', return_value=ready), patch('sdk.python_client.Client', client), \
            patch('history.bars.HistorySource', side_effect=lambda _: Source()):
        ar.submit(c.cfg, payload)
        ar.process(c.cfg, c.native, waiting.is_set)
        job = ar.status(c.cfg)
        assert job['failed'] == 0
        assert (c.archive/bar_path(CODE, 'm1')).exists()
        if failure in ('init', 'sqlite'):
            assert job['state'] == 'completed' and calls == ['m1', 'd1']
        else:
            assert job['state'] in ('paused', 'queued') and job['checked'] == 1
            assert not (c.archive/bar_path(CODE, 'd1')).exists()
            ar.process(c.cfg, c.native, lambda: False)
            assert ar.status(c.cfg)['state'] == 'completed' and calls == ['m1', 'd1', 'd1']


@pytest.mark.parametrize('body', [
    {'ticks': []}, {'shape': 'single', 'protobuf': b''}, {'shape': 'ticks', 'protobuf': b'\x12\x04'},
    {'shape': 'ticks', 'protobuf': market.TickBatch(cursor=b'foreign').SerializeToString()},
    {'shape': 'ticks', 'protobuf': market.TickBatch(capture_gap=True).SerializeToString()},
])
def test_capture_rejects_wrong_body_or_proxy_metadata(body):
    with pytest.raises(SourceError, match='DATA_LOSS'):
        quote_rows(body, True)


def test_agent_codec_follows_descriptor_numbers_and_added_fields():
    import ast
    from google.protobuf.descriptor_pb2 import FieldDescriptorProto as Field
    from google.protobuf.descriptor_pool import DescriptorPool
    from google.protobuf.message_factory import GetMessageClass
    from proxy.agent_codegen import descriptors, encoder_source, inline_market_codec

    schema = descriptors(ADAPTER.parents[1]/'proto')
    messages = {msg.name: msg for file in schema.file for msg in file.message_type}
    for name in ('TickBatch', 'Tick', 'Bar', 'InstrumentBars', 'QueryBarsResponse'):
        messages[name].field[-1 if name != 'TickBatch' else 1].number = 500
    messages['Tick'].field.add(name='future_volume', type=Field.TYPE_UINT64, number=501)
    pool = DescriptorPool()
    for file in schema.file:
        pool.Add(file)
    ns = {}
    exec(encoder_source(schema), ns)
    for name, payload in [
            ('TickBatch', dict(ticks=[dict(source_stock_status=-1, future_volume=2**64-1)])),
            ('QueryBarsResponse', dict(bars=[dict(amount=4.1, volume=2**64-1)])),
            ('QueryBarsBatchResponse', dict(results=[dict(bars=[dict(amount=8.2)])]))]:
        cls = GetMessageClass(pool.FindMessageTypeByName('qmt.proxy.v1.' + name))
        assert cls.FromString(ns['_pb_' + name](payload)) == cls(**payload)
    source = inline_market_codec((ADAPTER/'agent/market.py').read_text(encoding='utf-8'))
    ast.parse(source, feature_version=(3, 6))
    assert 'proxy.agent_codegen' not in source and 'google.protobuf' not in source
    assert source == inline_market_codec((ADAPTER/'agent/market.py').read_text(encoding='utf-8'))


@pytest.mark.parametrize('occupied', [True, False])
def test_writer_guard_bounds_inflight_prior_day_rpc_without_web(collector, occupied):
    from history.bars import HistoryDeadline

    c = collector
    c.clock.return_value = c.clock.return_value.replace(hour=9)
    elapsed = Mock(return_value=0)
    req = c.api.archive_request_path(c.cfg)
    calls = []

    def advance(_):
        if c.clock.return_value.hour == 9:
            c.api._manifest(c.cfg, c.native, 20261208, c.calendar)
            c.api.write(req, {'day': 20261208})
            c.clock.return_value = c.clock.return_value.replace(hour=15, minute=54, second=58)
            elapsed.return_value += 60
        elif (c.work / 'strategy-drain-request-20261209').exists():
            assert c.writer.return_value.stop.called == occupied
            c.event.is_set.return_value = True
        else:
            assert calls == [pytest.approx(2, abs=.01)]
            assert req.exists()
            assert not c.writer.return_value.stop.called
            assert c.clock.return_value.minute == 55

    def query(request, timeout, metadata):
        calls.append(timeout)
        assert timeout == pytest.approx(2, abs=.01)
        c.clock.return_value += timedelta(seconds=2)
        raise HistoryDeadline('Writer guard')

    if occupied:
        from guanheng_app.process_evidence import identity
        (c.work / 'strategy-readers').mkdir()
        c.api.write(c.work / 'strategy-readers/cli.json', dict(
            run_id='cli', pid=os.getpid(), process_created=identity(os.getpid())['created']))
    c.event.wait.side_effect = advance
    with patch.object(c.api, 'monotonic', elapsed), patch('history.bars.monotonic', elapsed), \
            patch.object(c.api, '_prepare'), patch('history.bars.HistorySource', HistorySource), \
            patch('sdk.python_client.Client') as client:
        client.return_value.timeout = 60
        client.return_value.history.QueryBarsBatch.with_call.side_effect = query
        c.api.run(c.cfg)
    receipt = c.api.read(c.archive / 'qmt-archive-20261208.json')
    assert not receipt['in_progress'] and not receipt['failures'] and receipt['pending_attempt']
    assert not (c.work / 'strategy-drained-20261209').exists()


def test_calendar_and_clock_failures_have_distinct_rpc_metadata(tmp_path):
    profile = collection_profile(json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes()), [CODE])
    with ExitStack() as stack, patch('proxy.services.datetime', wraps=datetime) as clock:
        sdk, agent = start(stack, tmp_path/'errors', profile)
        first = datetime(2024, 1, 4, 10, tzinfo=SHANGHAI)
        clock.now.return_value = first + timedelta(seconds=1)
        from time import monotonic
        agent.namespace['time'] = SimpleNamespace(time=lambda: first.timestamp(), monotonic=monotonic)

        def query(start):
            return HistorySource(sdk).query_batch(['SSE.510300'], 'm1', start, start + timedelta(hours=1))

        query(first)
        clock.now.return_value += timedelta(seconds=3)
        with pytest.raises(grpc.RpcError) as error:
            query(first)
        assert dict(error.value.trailing_metadata())['x-qmt-error-code'] == 'BAR_CLOCK_SKEW'
        clock.now.return_value = first
        with pytest.raises(grpc.RpcError) as error:
            query(first.replace(year=2027))
        assert dict(error.value.trailing_metadata())['x-qmt-error-code'] == 'CALENDAR_RANGE'


def test_generated_sdk_serves_standalone_web_without_repo_imports(tmp_path):
    import shutil
    import subprocess
    from proxy.generate import generate

    assert generate(tmp_path / 'sdk') == 0
    shutil.copytree(ADAPTER.parents[1] / 'apps/guanheng/guanheng_app', tmp_path / 'guanheng_app',
                    ignore=shutil.ignore_patterns('__pycache__', 'static'))
    subprocess.run([sys.executable, '-I', '-B', '-c', """
import sys
sys.path[:0] = ['.', 'sdk']
from guanheng_app.qmt_market import QmtMarket, _bars_client
assert _bars_client().__name__ == 'qmt.proxy.v1.bars_client'
assert QmtMarket.daily_closes_batch(None, (), None, 0) == {}
assert 'src' not in sys.modules
"""], cwd=tmp_path, check=True)


def test_split_range_prefetch_advances_once_after_both_halves(tmp_path):
    from guanheng_manager.archive_range import _RangeReader
    from proxy.collection_archive import sync_batch

    calls = []

    class Source:
        def query_batch(self, codes, period, start, end, **kw):
            calls.append((period, tuple(codes)))
            if len(codes) > 1:
                denied = grpc.RpcError()
                denied.code = lambda: grpc.StatusCode.PERMISSION_DENIED
                raise denied
            return {code: HistoryResult((SourceBar(start, 2, 2, 2, 2, 1, 2),), 'qmt', True) for code in codes}

    plan = [('m1', [DAY], [CODE, '000001.SZ']), ('d1', [DAY], [CODE])]
    with patch('history.bars.HistorySource', return_value=Source()), closing(
            _RangeReader(Source(), Mock, tmp_path, True, lambda: False)) as reader:
        for period, days, symbols in reader.batches(plan):
            results = list(sync_batch(Files(), reader, tmp_path, symbols, period, days, overwrite=True,
                                      on_window_read=reader.window_read))
            assert len(results) == len(symbols)
    assert calls == [('m1', ('SSE.510300', 'SZSE.000001')), ('m1', ('SSE.510300',)),
                     ('m1', ('SZSE.000001',)), ('d1', ('SSE.510300',))]


@pytest.mark.parametrize('failure', ['HistoryDeadline', 'HistoryProtocolError'])
def test_final_recovery_checkpoints_interrupted_batch(tmp_path, failure):
    from history import bars
    from proxy.collection_archive import AUTO_RETRY_LIMIT

    periods = []

    class Source:
        def query_batch(self, codes, period, start, end, **kw):
            periods.append(period)
            if len(periods) == 2:
                raise getattr(bars, failure)('interrupted')
            return {c: HistoryResult((SourceBar(start, 2, 2, 2, 2, 1, 2),), 'qmt', True) for c in codes}

    def run():
        return publish_day(Files(), Source(), tmp_path/'work', tmp_path/'history', DAY, [CODE],
                           reconcile=True, history_only=True, manifest_version='v1',
                           retry_plan=dict(auto_retry_count=AUTO_RETRY_LIMIT, last_attempt_at_ms=1))

    with pytest.raises(getattr(bars, failure)):
        run()
    saved = json.loads((tmp_path/f'history/qmt-archive-{DAY}.json').read_bytes())
    assert not saved['in_progress'] and saved['pending_attempt'] and not saved.get('final_recovery_done')
    assert saved['finished'] == [CODE + '/m1']
    assert run()['final_recovery_done']
    assert periods == ['m1', 'm5', 'm5', 'd1']


def test_writer_guard_recomputes_remaining_for_factors_and_suspensions(collector):
    from history.bars import HistoryDeadline
    c = collector
    guard = c.clock.return_value + timedelta(seconds=3)
    sdk = Mock(timeout=60)
    client = c.api._GuardedHistory(sdk, guard)
    sdk.history.QueryDailySuspensions.return_value.days = []
    HistorySource(client).query_daily_suspensions('SSE.510300', DAY, DAY)
    assert sdk.history.QueryDailySuspensions.call_args.kwargs['timeout'] == 3
    c.clock.return_value += timedelta(seconds=2)
    sdk.history.QueryAdjustmentFactors.side_effect = HistoryDeadline('end')
    with pytest.raises(HistoryDeadline):
        query_events(client, 'SSE.510300', date(2024, 1, 2), date(2024, 1, 3))
    assert sdk.history.QueryAdjustmentFactors.call_args.kwargs['timeout'] == 1
    c.clock.return_value = guard
    with pytest.raises(HistoryDeadline):
        HistorySource(client).query_daily_suspensions('SSE.510300', DAY, DAY)
    sdk.history.QueryDailySuspensions.assert_called_once()


def test_factor_sync_keeps_completed_symbols_at_writer_deadline():
    from history.bars import HistoryDeadline

    done, pending = 'SSE.510300', 'SZSE.159915'
    with patch('history.factors.query_events', side_effect=[([], 'v1'), HistoryDeadline()]):
        records, errors = revisions(Mock(), [done, pending], {}, date(2026, 12, 21))
    assert records == {done: dict(through=20261221, source_version='v1', events=[])}
    assert errors == {pending: 'DEADLINE_EXCEEDED'}
