"""在原生 CTA 和 HFT 进程中推进两个交易日，验证收盘解映射、订阅和历史缓存。"""
from argparse import ArgumentParser, SUPPRESS
from ctypes import byref, c_double, c_uint32
from datetime import date, datetime, timedelta, timezone
import faulthandler
import json
import os
from pathlib import Path
import shutil
import subprocess
from struct import pack
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Thread
from time import monotonic, sleep
from traceback import print_exc

ROOT = Path(__file__).resolve().parents[3]
CODE = 'SSE.ETF.510300'
OTHER = 'SZSE.ETF.159780'
START, END = 930, 1305
LABELS = {'m1': (931, END), 'm5': (935, END)}
DMB_CAPACITY = 8


def trading_days():
    # 以未来的周五、周二驱动真实引擎，覆盖周末和人工休市日，无需改变系统时钟。
    today = date.today()
    old = today - timedelta(days=1)
    while old.weekday() >= 5:
        old -= timedelta(days=1)
    friday = today + timedelta(days=(4 - today.weekday()) % 7 or 7)
    return tuple(int(value.strftime('%Y%m%d')) for value in
                 (old, friday, friday + timedelta(days=1), friday + timedelta(days=3), friday + timedelta(days=4)))


def worker(runtime, missing_close, holiday_start=False, range_gap=False, hft=False,
           hft_no_rollover=False, hft_slow_loader=False):
    sys.path.insert(0, str(ROOT/'src/QmtAdapters'))
    from native_runtime import check_wheel

    check_wheel('WtPorter', 'WtDataStorage', 'WtDtHelper', runtime=runtime)
    from wtpy import BaseCtaStrategy, BaseHftStrategy, EngineType, WTSBarStruct, WtEngine
    from wtpy.ExtModuleDefs import BaseExtDataLoader, BaseExtParser
    from wtpy.WtCoreDefs import WTSOrdDtlStruct, WTSOrdQueStruct, WTSTickStruct, WTSTransStruct
    from wtpy.wrapper import WtDataHelper

    prior, first, weekend, holiday, second = trading_days()
    work = Path.cwd()
    base = ROOT/'tests/integration/qmt_cpp_adapters/fixtures/native_history'
    shutil.copyfile(ROOT/'dist/WtRunnerCta/logcfg.yaml', 'logcfg.yaml')
    sessions = {'SD0930': dict(name='short synthetic A-share day', offset=0,
                              sections=[{'from': START, 'to': 935}, {'from': 1300, 'to': END}])}
    (work/'sessions.json').write_text(json.dumps(sessions), encoding='utf-8')
    holidays = [str(holiday)]
    if holiday_start:
        assert datetime.now().hour < 13, 'test needs to start before the configured close'
        holidays.append(date.today().strftime('%Y%m%d'))
    (work/'holidays.json').write_text(json.dumps({'CHINA': holidays}), encoding='utf-8')
    is_hft = hft or hft_no_rollover or hft_slow_loader
    config = dict(
        basefiles=dict(session=str(work/'sessions.json'), commodity=str(base/'commodities.json'),
                       contract=str(base/'contracts.json'), holiday=str(work/'holidays.json')),
        data=dict(store=dict(path=str(work/'market'), his_path=str(work/'archive'))),
        env=dict(name='hft' if is_hft else 'cta', mode='product',
                 product=dict(session='SD0930', rollover=not hft_no_rollover)),
        parsers=[], traders=[], executers=[],
    )
    (work/'wt.json').write_text(json.dumps(config), encoding='utf-8')
    dmb = {period: work/'market'/'rt'/f'min{period[-1]}'/'SSE'/'510300.dmb' for period in LABELS}
    extra_dmb = set()
    helper = WtDataHelper()
    engine = WtEngine(EngineType.ET_HFT if is_hft else EngineType.ET_CTA,
                      logCfg='logcfg.yaml', genDir=str(work/'generated'))

    def bar(value, day, hhmm, price):
        value.date = day
        if hhmm:
            value.time = (day - 19900000) * 10000 + hhmm
        value.open = value.high = value.low = value.close = price
        value.vol = 100
        value.money = price * 100

    def write_history(*values):
        for period, directory in (('m1', 'min1'), ('m5', 'min5'), ('d1', 'day')):
            path = work/'archive'/directory/'SSE'/'510300.dsb'
            path.parent.mkdir(parents=True, exist_ok=True)
            values_ = (WTSBarStruct * len(values))()
            for row, (day, price) in zip(values_, values):
                bar(row, day, 0 if period == 'd1' else END, price)
            # Simulate the collection process publishing a replacement archive.
            update = path.with_suffix('.new.dsb')
            assert helper.store_bars(str(update), values_, len(values_), 'd' if period == 'd1' else period), period
            update.replace(path)

    def write_realtime(day, price):
        for period, path in dmb.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            rows = (WTSBarStruct * DMB_CAPACITY)()
            hhmm = LABELS[period][0]
            bar(rows[0], day, hhmm, price + hhmm)
            # Keep both the path and the file size identical across trading days.
            header = pack('<8sHHIII', b'&^%$#@!', int(period[-1] == '5') + 1, 3,
                          1, DMB_CAPACITY, day)
            path.write_bytes(header + bytes(rows))

    def publish_realtime(period, day, hhmm, price):
        row = WTSBarStruct()
        bar(row, day, hhmm, price + hhmm)
        with dmb[period].open('r+b', buffering=0) as handle:
            handle.seek(12)
            count = int.from_bytes(handle.read(4), 'little')
            assert count < DMB_CAPACITY
            # The row must become visible before the mapped header publishes its count.
            handle.seek(24 + count * len(bytes(row)))
            handle.write(bytes(row))
            handle.seek(12)
            handle.write(pack('<I', count + 1))

    def publish_last_realtime(day, price):
        for period in LABELS:
            publish_realtime(period, day, END, price)

    def write_dmb(subpath, block_type, day, struct_type, populate):
        path = work/'market'/'rt'/subpath/'SSE'/'510300.dmb'
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = (struct_type * DMB_CAPACITY)()
        populate(rows[0])
        header = pack('<8sHHIII', b'&^%$#@!', block_type, 3, 1, DMB_CAPACITY, day)
        path.write_bytes(header + bytes(rows))
        extra_dmb.add(path)
        return path

    def append_dmb(path, struct_type, populate):
        row = struct_type()
        populate(row)
        raw = bytes(row)
        with path.open('r+b', buffering=0) as handle:
            handle.seek(12)
            count = int.from_bytes(handle.read(4), 'little')
            assert count < DMB_CAPACITY
            handle.seek(24 + count * len(raw))
            handle.write(raw)
            handle.seek(12)
            handle.write(pack('<I', count + 1))

    def mapped():
        maps = Path('/proc/self/maps')
        if not maps.is_file():
            return None  # Windows exercises unlink/recreate below.
        text = maps.read_text(encoding='utf-8')
        return any(path.as_posix() in text for path in (*dmb.values(), *extra_dmb))

    init_calls = []
    began = []
    ended = []
    ticks = []
    bars = []
    derived_bars = []
    schedules = []
    histories = {}
    open_positions = {}
    retained = []
    factor_loads = []
    adjusted_bars = []
    other_ticks = []
    manual_factor = None
    factor_source_ready = True
    reload_requested = False
    loader_available = True
    context = None
    callback_errors = []

    class Factors(BaseExtDataLoader):
        def load_adj_factors(self, stdCode='', feeder=None):
            factor_loads.append(stdCode)
            if not factor_source_ready:
                return False
            factor = manual_factor or (3 if first in began else 2)
            feeder(CODE, (c_uint32 * 1)(prior), (c_double * 1)(factor))
            return True

    class RangeFactors(Factors):
        def load_bars_by_range(self, code, period, start, end, feeder):
            if not loader_available:
                return False
            slots = {'m1': (931, 932, 933, 934, 935, 1301, 1302, 1303, 1304, END),
                     'm5': (935, END), 'd1': (0,)}[period]
            selected = []
            for offset in range((end.date() - start.date()).days + 1):
                day = start.date() + timedelta(days=offset)
                for label in slots:
                    stamp = datetime(day.year, day.month, day.day, label // 100, label % 100, tzinfo=start.tzinfo)
                    if start <= stamp < end:
                        selected.append((int(day.strftime('%Y%m%d')), label))
            values = (WTSBarStruct * len(selected))()
            for value, (day, label) in zip(values, selected):
                bar(value, day, label, 1.0)
            if not selected:
                return False
            feeder(values, len(values))
            return True

    class Probe(BaseCtaStrategy):
        def on_init(self, ctx):
            try:
                nonlocal context
                context = ctx
                init_calls.append(ctx.stra_get_tdate())
                adjusted = ctx.stra_get_bars(CODE + '+', 'm1', 1)
                assert list(adjusted.closes) == [2.0]
                ctx.stra_sub_bar_events(CODE + '+', 'm1')
                for period in (*LABELS, 'd1'):
                    result = ctx.stra_get_bars(CODE, period, 1, isMain=period == 'm1')
                    assert list(result.closes) == [1.0], period
                    retained.append((result, result.ndarray.copy()))
                    if period in LABELS:
                        ctx.stra_sub_bar_events(CODE, period)
                # The engine tracks a virtual position with no trader or executer configured.
                ctx.stra_set_position(CODE, 100, 'overnight')
                ctx.stra_sub_ticks(CODE)
                ctx.stra_sub_ticks(OTHER)
            except Exception as exc:
                callback_errors.append(exc)

        def on_session_begin(self, ctx, day):
            try:
                began.append(day)
                if day in (first, second) and not range_gap:
                    # Minute subscriptions must resume without a request in the session callback.
                    histories[day] = float(ctx.stra_get_bars(CODE, 'd1', 1).closes[-1])
                    open_positions[day] = ctx.stra_get_position(CODE)
            except Exception as exc:
                callback_errors.append(exc)

        def on_session_end(self, ctx, day):
            try:
                ended.append(day)
            except Exception as exc:
                callback_errors.append(exc)

        def on_tick(self, ctx, code, tick):
            try:
                nonlocal reload_requested
                if code == OTHER:
                    other_ticks.append((ctx.stra_get_time(), tick['action_time']))
                    return
                if reload_requested:
                    reload_requested = not ctx.stra_reload_adjustment_factors()
                ticks.append((ctx.stra_get_tdate(), tick['trading_date'], tick['action_time']))
            except Exception as exc:
                callback_errors.append(exc)

        def on_bar(self, ctx, code, period, row):
            try:
                hhmm = row['time'] % 10000
                if code.endswith('+'):
                    adjusted_bars.append((row['date'], hhmm, row['close']))
                elif period == 'm3':
                    derived_bars.append((row['date'], hhmm, row['vol']))
                else:
                    bars.append((row['date'], period, hhmm, row['close']))
            except Exception as exc:
                callback_errors.append(exc)

        def on_calculate(self, ctx):
            try:
                schedules.append((ctx.stra_get_date(), ctx.stra_get_time()))
            except Exception as exc:
                callback_errors.append(exc)

    def tick(day, hhmm, millisecond=0, code=CODE, price=3.0):
        value = WTSTickStruct()
        exchange, _, symbol = code.split('.')
        value.exchg, value.code = exchange.encode(), symbol.encode()
        value.price = value.open = value.high = value.low = price
        value.pre_close = 3.0
        value.volume = 1
        value.action_date = value.trading_date = day
        value.action_time = hhmm * 100000 + millisecond
        engine.push_quote_from_extended_parser('rollover_test', byref(value), 0)

    def wait_for(predicate, message):
        limit = monotonic() + 20
        while monotonic() < limit:
            if predicate():
                return
            sleep(.025)
        raise AssertionError((message, began, ended, ticks, bars, histories))

    if hft_no_rollover:
        today = int(date.today().strftime('%Y%m%d'))
        day_a = int((date.today() - timedelta(days=3)).strftime('%Y%m%d'))
        day_b = int((date.today() - timedelta(days=2)).strftime('%Y%m%d'))
        write_history((day_a, 1.0), (day_b, 2.0))

        def _base_l2(item, price_val, tm=0):
            item.exchg, item.code = b'SSE', b'510300'
            item.action_date = item.trading_date = today
            item.action_time = tm
            item.price = price_val

        def _fill_que(item):
            _base_l2(item, 101.5)
            item.side = 1
            item.order_items = 7
            item.qsize = 3
            item.volumes[0] = 11
            item.volumes[1] = 22

        def _fill_dtl(item):
            _base_l2(item, 101.6)
            item.index = 9001
            item.volume = 500
            item.side = 2
            item.otype = 1

        def _fill_trans(item):
            _base_l2(item, 101.7)
            item.index = 8002
            item.ttype = 67
            item.side = 1
            item.volume = 300
            item.askorder = 123456789
            item.bidorder = 987654321

        write_dmb('ticks', 3, today, WTSTickStruct, lambda item: _base_l2(item, 101.4))
        write_dmb('queue', 7, today, WTSOrdQueStruct, _fill_que)
        write_dmb('orders', 6, today, WTSOrdDtlStruct, _fill_dtl)
        write_dmb('trans', 5, today, WTSTransStruct, _fill_trans)

        class NoRolloverHft(BaseHftStrategy):
            def on_init(self, ctx):
                try:
                    nonlocal context
                    context = ctx
                except Exception as exc:
                    callback_errors.append(exc)

        engine.init(str(base), str(work/'wt.json'))
        engine.commitConfig()
        engine.add_hft_strategy(NoRolloverHft('hft_no_rollover_probe'), trader='')
        engine.run(True)
        assert context is not None
        bars_ret = context.stra_get_bars(CODE, 'd1', 2)
        ticks_ret = context.stra_get_ticks(CODE, 1)
        ordque_ret = context.stra_get_order_queue(CODE, 1)
        orddtl_ret = context.stra_get_order_detail(CODE, 1)
        trans_ret = context.stra_get_transaction(CODE, 1)
        assert bars_ret is not None and list(bars_ret.closes) == [1.0, 2.0]
        assert ticks_ret is not None and list(ticks_ret.ndarray['price']) == [101.4]
        assert ordque_ret is not None and int(ordque_ret.ndarray['qsize'][0]) == 3
        assert int(ordque_ret.ndarray['order_items'][0]) == 7 and int(ordque_ret.ndarray['volumes'][0][0]) == 11
        assert orddtl_ret is not None and int(orddtl_ret.ndarray['index'][0]) == 9001
        assert int(orddtl_ret.ndarray['volume'][0]) == 500 and int(orddtl_ret.ndarray['otype'][0]) == 1
        assert trans_ret is not None and int(trans_ret.ndarray['index'][0]) == 8002
        assert int(trans_ret.ndarray['askorder'][0]) == 123456789 and int(trans_ret.ndarray['bidorder'][0]) == 987654321
        snapshots = [arr.ndarray.copy() for arr in (bars_ret, ticks_ret, ordque_ret, orddtl_ret, trans_ret)]
        # Churn Python/native buffers via repeated queries and allocations after Porter vectors are freed.
        garbage = [bytearray(64 * 1024) for _ in range(16)]
        for _ in range(5):
            context.stra_get_bars(CODE, 'd1', 1)
            context.stra_get_ticks(CODE, 1)
            context.stra_get_order_queue(CODE, 1)
            context.stra_get_order_detail(CODE, 1)
            context.stra_get_transaction(CODE, 1)
        assert len(garbage) == 16
        for obj, expected in zip((bars_ret, ticks_ret, ordque_ret, orddtl_ret, trans_ret), snapshots):
            assert (obj.ndarray == expected).all(), 'rollover=false HFT array corrupted after return'
        assert not callback_errors, callback_errors
        print('PASS: rollover=false HFT queries force-copy all 5 slices and L2 layouts match', flush=True)
        return

    if hft_slow_loader:
        loader_calls = []
        loader_entered = Event()
        tick_errors = []
        tick_elapsed = [0.0]

        class SlowLoader(BaseExtDataLoader):
            def load_raw_his_bars(self, stdCode, period, feeder):
                started = monotonic()
                loader_entered.set()
                sleep(0.15)
                elapsed = monotonic() - started
                loader_calls.append((stdCode, period, elapsed))
                return False

            def load_final_his_bars(self, stdCode, period, feeder):
                return False

        class SlowHft(BaseHftStrategy):
            def on_init(self, ctx):
                try:
                    nonlocal context
                    context = ctx
                except Exception as exc:
                    callback_errors.append(exc)

            def on_session_begin(self, ctx, day):
                try:
                    began.append(day)
                except Exception as exc:
                    callback_errors.append(exc)

            def on_tick(self, ctx, code, row):
                try:
                    ticks.append((ctx.stra_get_date(), row['action_time']))
                except Exception as exc:
                    callback_errors.append(exc)

        write_history((prior, 1.0))
        (work/'archive/min1/SSE/510300.dsb').unlink()
        engine.init(str(base), str(work/'wt.json'))
        engine.set_extended_data_loader(SlowLoader())
        engine.commitConfig()
        engine.add_exetended_parser(BaseExtParser('rollover_test'))
        engine.add_hft_strategy(SlowHft('hft_slow_loader_probe'), trader='')
        engine.run(True)
        context.stra_sub_ticks(CODE)
        tick(first, START)
        assert first in began

        def _push_during_load():
            try:
                assert loader_entered.wait(timeout=5), 'slow loader did not enter'
                t0 = monotonic()
                tick(first, 931)
                tick_elapsed[0] = monotonic() - t0
            except Exception as exc:
                tick_errors.append(exc)

        pusher = Thread(target=_push_during_load, daemon=True)
        pusher.start()
        started = monotonic()
        result = context.stra_get_bars(CODE, 'm1', 1)
        block_elapsed = monotonic() - started
        pusher.join(timeout=5)
        assert not pusher.is_alive() and not tick_errors, tick_errors
        assert result is None
        assert len(loader_calls) >= 1, 'slow loader was never invoked'
        assert tick_elapsed[0] >= 0.05, f'tick did not block on slow loader: {tick_elapsed[0]:.3f}s'
        assert (first, 93100000) in ticks
        assert not callback_errors, callback_errors
        print(f'PASS: slow/failing loader released data lock and engine advanced '
              f'(loader_calls={len(loader_calls)}, block_elapsed={block_elapsed:.3f}s, '
              f'tick_elapsed={tick_elapsed[0]:.3f}s)', flush=True)
        return

    if hft:
        refresh_results = []
        retained_l2 = []

        class HftProbe(BaseHftStrategy):
            def on_init(self, ctx):
                try:
                    nonlocal context
                    context = ctx
                    init_calls.append(ctx.stra_get_date())
                    ctx.stra_sub_ticks(CODE)
                except Exception as exc:
                    callback_errors.append(exc)

            def on_session_begin(self, ctx, day):
                try:
                    began.append(day)
                except Exception as exc:
                    callback_errors.append(exc)

            def on_session_end(self, ctx, day):
                try:
                    ended.append(day)
                except Exception as exc:
                    callback_errors.append(exc)

            def on_tick(self, ctx, code, row):
                try:
                    nonlocal reload_requested
                    if reload_requested:
                        reload_requested = False
                        refresh_results.append(ctx.stra_reload_adjustment_factors())
                    ticks.append((ctx.stra_get_date(), row['action_time']))
                except Exception as exc:
                    callback_errors.append(exc)

            def on_bar(self, ctx, code, period, row):
                try:
                    reentered = ctx.stra_get_bars(code, period, 4)
                    assert reentered is not None and len(reentered), (code, period, row['date'], row['time'])
                    arr = reentered.ndarray
                    matches = arr[(arr['date'] == row['date']) & (arr['time'] == row['time'])]
                    assert len(matches) == 1, (code, period, row['date'], row['time'], arr['date'], arr['time'])
                    assert float(matches['close'][0]) == row['close'], (
                        code, period, row['date'], row['time'], row['close'], float(matches['close'][0]))
                    bars.append((row['date'], period, row['time'] % 10000, row['close']))
                except Exception as exc:
                    callback_errors.append(exc)

        write_history((prior, 1.0))
        engine.init(str(base), str(work/'wt.json'))
        engine.set_extended_data_loader(Factors())
        engine.commitConfig()
        engine.add_exetended_parser(BaseExtParser('rollover_test'))
        engine.add_hft_strategy(HftProbe('hft_rollover_probe'), trader='')
        engine.run(True)
        assert len(init_calls) == 1
        assert context.stra_reload_adjustment_factors() is False
        stop_reader = Event()
        day1_ended = Event()
        reader_errors = []
        reader_samples = [0]

        def concurrent_reader():
            while not stop_reader.is_set():
                try:
                    d_before = context.stra_get_date()
                    d1_slice = context.stra_get_bars(CODE, 'd1', 1)
                    d_after = context.stra_get_date()
                    if d1_slice is not None and len(d1_slice) and d_before == d_after:
                        if d_before == first and not day1_ended.is_set():
                            assert list(d1_slice.closes) == [1.0], (d_before, list(d1_slice.closes))
                        elif d_before == second:
                            assert list(d1_slice.closes) == [7.0], (d_before, list(d1_slice.closes))
                        reader_samples[0] += 1
                    bar_slice = context.stra_get_bars(CODE, 'm1', 1)
                    if bar_slice is not None and len(bar_slice):
                        assert bar_slice.closes[-1] > 0
                        reader_samples[0] += 1
                    tick_slice = context.stra_get_ticks(CODE, 1)
                    if tick_slice is not None and len(tick_slice):
                        assert tick_slice.ndarray['price'][-1] > 0
                        reader_samples[0] += 1
                except Exception as exc:
                    reader_errors.append(exc)
                    return
                sleep(0.001)

        reader_thread = Thread(target=concurrent_reader, daemon=True)
        reader_thread.start()
        try:
            for day, history_price, live_price in ((first, 1.0, 100), (second, 7.0, 200)):
                tick(day, START)
                assert day in began and (day, START * 100000) in ticks
                assert list(context.stra_get_bars(CODE, 'd1', 1).closes) == [history_price]
                write_realtime(day, live_price)
                publish_realtime('m1', day, 932, live_price)
                for period in LABELS:
                    context.stra_prepare_bars(CODE, period, 1)
                tick(day, 931)
                tick(day, 932)
                tick(day, 935)
                for period, (initial, _) in LABELS.items():
                    assert (day, period, initial, live_price + initial) in bars, bars
                    if period == 'm1':
                        assert (day, 'm1', 932, live_price + 932) in bars, bars
                    latest_hhmm = 932 if period == 'm1' else initial
                    assert list(context.stra_get_bars(CODE, period, 1).closes) == [live_price + latest_hhmm]
                l2_files = []
                if day == first:
                    # 同一 HFT 上下文并发请求不同根数 (1 vs 2)，确认返回结果与各自请求绑定。
                    barrier = Barrier(2)
                    pair_results = {}
                    pair_errors = []

                    def _fetch_count(cnt):
                        try:
                            for _ in range(10):
                                barrier.wait(timeout=5)
                                res = context.stra_get_bars(CODE, 'm1', cnt)
                                assert res is not None and len(res) == cnt, (cnt, None if res is None else len(res))
                                pair_results.setdefault(cnt, []).append(list(res.closes))
                        except Exception as exc:
                            pair_errors.append(exc)

                    t1 = Thread(target=_fetch_count, args=(1,))
                    t2 = Thread(target=_fetch_count, args=(2,))
                    t1.start(); t2.start()
                    t1.join(timeout=10); t2.join(timeout=10)
                    assert not pair_errors, pair_errors
                    assert all(len(v) == 1 and v == [live_price + 932] for v in pair_results[1]), pair_results[1]
                    assert all(len(v) == 2 and v == [live_price + 931, live_price + 932] for v in pair_results[2]), pair_results[2]

                    def fill_l2(price_val, tm=93400000):
                        def _populate(item):
                            item.exchg, item.code = b'SSE', b'510300'
                            item.action_date = item.trading_date = day
                            item.action_time = tm
                            item.price = price_val
                        return _populate

                    def fill_que(item):
                        fill_l2(101.5)(item)
                        item.side, item.order_items, item.qsize = 1, 7, 3
                        item.volumes[0], item.volumes[1] = 11, 22

                    def fill_dtl(price_val, idx, vol, otype, tm=93400000):
                        def _populate(item):
                            fill_l2(price_val, tm)(item)
                            item.index, item.volume, item.side, item.otype = idx, vol, 2, otype
                        return _populate

                    def fill_trans(item):
                        fill_l2(101.7)(item)
                        item.index, item.ttype, item.side, item.volume = 8002, 67, 1, 300
                        item.askorder, item.bidorder = 123456789, 987654321

                    orders_path = write_dmb('orders', 6, day, WTSOrdDtlStruct, fill_dtl(101.6, 9001, 500, 1))
                    l2_files.extend((
                        write_dmb('ticks', 3, day, WTSTickStruct, fill_l2(101.4)),
                        orders_path,
                        write_dmb('queue', 7, day, WTSOrdQueStruct, fill_que),
                        write_dmb('trans', 5, day, WTSTransStruct, fill_trans),
                    ))
                    wait_for(lambda: reader_samples[0] > 0, 'concurrent HFT reader produced no samples')
                    ordque = context.stra_get_order_queue(CODE, 1)
                    orddtl = context.stra_get_order_detail(CODE, 1)
                    trans = context.stra_get_transaction(CODE, 1)
                    assert ordque is not None and list(ordque.ndarray['price']) == [101.5]
                    assert int(ordque.ndarray['side'][0]) == 1 and int(ordque.ndarray['order_items'][0]) == 7
                    assert int(ordque.ndarray['qsize'][0]) == 3 and int(ordque.ndarray['volumes'][0][0]) == 11
                    assert int(ordque.ndarray['volumes'][0][1]) == 22
                    assert orddtl is not None and list(orddtl.ndarray['price']) == [101.6]
                    assert int(orddtl.ndarray['index'][0]) == 9001 and int(orddtl.ndarray['volume'][0]) == 500
                    assert int(orddtl.ndarray['side'][0]) == 2 and int(orddtl.ndarray['otype'][0]) == 1
                    assert trans is not None and list(trans.ndarray['price']) == [101.7]
                    assert int(trans.ndarray['index'][0]) == 8002 and int(trans.ndarray['ttype'][0]) == 67
                    assert int(trans.ndarray['side'][0]) == 1 and int(trans.ndarray['volume'][0]) == 300
                    assert int(trans.ndarray['askorder'][0]) == 123456789
                    assert int(trans.ndarray['bidorder'][0]) == 987654321
                    # 第二次读取逐笔委托必须看到新写入记录，不能命中旧缓存。
                    append_dmb(orders_path, WTSOrdDtlStruct, fill_dtl(101.8, 9002, 600, 2, 93401000))
                    orddtl_updated = context.stra_get_order_detail(CODE, 1)
                    assert orddtl_updated is not None and int(orddtl_updated.ndarray['index'][0]) == 9002
                    assert list(orddtl_updated.ndarray['price']) == [101.8]
                    retained_l2.extend((
                        (ordque, ordque.ndarray.copy()),
                        (orddtl, orddtl.ndarray.copy()),
                        (orddtl_updated, orddtl_updated.ndarray.copy()),
                        (trans, trans.ndarray.copy()),
                    ))
                    context.stra_sub_ticks(CODE)
                if day == second:
                    price = live_price + 932
                    before = context.stra_get_bars(CODE + '+', 'm1', 1)
                    assert list(before.closes) == [price * 3]
                    context.stra_sub_ticks(CODE)
                    manual_factor, reload_requested = 4, True
                    tick(day, 935, 1000)
                    assert refresh_results == [True]
                    assert list(context.stra_get_bars(CODE + '+', 'm1', 1).closes) == [price * 4]
                    assert list(context.stra_get_bars(CODE, 'm1', 1).closes) == [price]
                    assert list(before.closes) == [price * 3]
                    context.stra_sub_ticks(CODE)
                    factor_source_ready, reload_requested = False, True
                    tick(day, 1300)
                    assert refresh_results == [True, False]
                    assert list(context.stra_get_bars(CODE + '+', 'm1', 1).closes) == [price * 4]
                    context.stra_sub_ticks(CODE)
                assert mapped() is not False, 'HFT never mapped the live bars'
                tick(day, END, 1000)
                assert day not in ended, 'HFT ended before the Writer published the closing bar'
                publish_last_realtime(day, live_price)
                tick(day, END, 1250)
                assert day in ended
                for period, path in dmb.items():
                    assert (day, period, END, live_price + END) in bars, bars
                    assert mapped() is not True, 'HFT retained a DMB mapping after session end'
                    path.unlink()
                for path in l2_files:
                    path.unlink()
                    extra_dmb.discard(path)
                if day == first:
                    day1_ended.set()
                    write_history((prior, 1.0), (first, 7.0))
        finally:
            stop_reader.set()
            reader_thread.join(timeout=5)
        assert not reader_errors, reader_errors
        assert not callback_errors, callback_errors
        assert not reader_thread.is_alive() and reader_samples[0] > 0
        assert all((obj.ndarray == original).all() for obj, original in retained_l2), 'stale L2 array after unmap'
        assert [day for day in ended if day in (first, second)] == [first, second]
        print('PASS: native HFT ticks, m1/m5, L2 copy, concurrent reads, intraday factors, DMB release and next-day archive', flush=True)
        return

    write_history((prior, 1.0))

    def fill_cta_tick(item):
        item.exchg, item.code = b'SSE', b'510300'
        item.action_date = item.trading_date = first
        item.action_time = 93400000
        item.price = 3.0

    tick_dmb = write_dmb('ticks', 3, first, WTSTickStruct, fill_cta_tick)
    engine.init(str(base), str(work/'wt.json'))
    engine.set_extended_data_loader(RangeFactors() if range_gap else Factors())
    engine.commitConfig()
    engine.add_exetended_parser(BaseExtParser('rollover_test'))
    engine.add_cta_strategy(Probe('rollover_probe'))
    engine.run(True)
    assert len(init_calls) == 1, init_calls
    assert context.stra_reload_adjustment_factors() is False
    if holiday_start:
        assert factor_loads == [''] and not began and not ended, (factor_loads, began, ended)

    if range_gap:
        loader_available = False
        (work/'archive/min1/SSE/510300.dsb').unlink()
        tick(first, START)
        assert context.stra_get_bars(CODE, 'm1', 2) is None
        write_realtime(first, 100)
        publish_realtime('m1', first, 933, 100)
        tick(first, 933)
        assert [row[2] for row in bars if row[1] == 'm1'] == [931, 933], bars
        assert context.stra_get_bars(CODE, 'm1', 2) is None
        loader_available = True
        assert list(context.stra_get_bars(CODE, 'm1', 2).closes) == [1.0, 1.0]
        assert not callback_errors, callback_errors
        print('PASS live notifications do not bypass range history validation after rollover', flush=True)
        return

    for day, prior_close, live_price in ((first, 1.0, 100), (second, 7.0, 200)):
        if day == second and missing_close:
            # The last row was archived while the strategy had no Tick to drive the closing
            # callback. A later day must release the old mapping without trading that bar.
            old_bars = list(bars)
            old_schedules = list(schedules)
            tk_open = START
            tick(day, tk_open)
            assert ended == [first] and bars == old_bars and schedules == old_schedules, (
                ended, bars, schedules)
            assert mapped() is not True, 'rollover retained the old DMB mapping'
            for path in dmb.values():
                path.unlink()
            tick_dmb.unlink(missing_ok=True)
            extra_dmb.discard(tick_dmb)
            write_realtime(day, live_price)
            tick(day, 931)
        elif day == first:
            tk_open = START
            tick(day, tk_open)
            write_realtime(day, live_price)
            tick(day, 931)
        else:
            opens_before = list(began)
            ticks_before = list(ticks)
            tick(weekend, START)
            tick(holiday, START)
            tick(day, 929)
            assert began == opens_before and ticks == ticks_before, (began, ticks)
            # The first new-day Tick arrives after the Writer has published the first m1.
            # It must still be dispatched once, and its history window must start on the new day.
            write_realtime(day, live_price)
            tk_open = 931
            tick(day, tk_open)
        wait_for(lambda: day in began, 'new trading day did not begin')
        if day == first:
            if holiday_start:
                assert factor_loads == ['', ''], factor_loads
            # The second symbol arrives late without rewinding the minute clock.
            tick(day, 931, 3000, price=12.0)
            tick(day, 930, 2000, code=OTHER)
            assert other_ticks == [(931, 93002000)], other_ticks
            saved_ticks = list(ticks)
            tick(day, 930, 2000, price=4.0)
            assert ticks == saved_ticks and context.stra_get_price(CODE) == 12.0
            assert context.stra_get_ticks(CODE + '+', 1) is None
            context.stra_sub_ticks(CODE)
        assert histories[day] == prior_close, histories
        assert (day, day, tk_open * 100000) in ticks, ticks
        if day == second:
            assert open_positions[day] == 100, open_positions
            saved_ticks = list(ticks)
            tick(first, 932)  # An old packet must not reopen yesterday.
            assert ticks == saved_ticks, ticks
        wait_for(lambda: (day, 'm1', 931, live_price + 931) in bars, 'first m1 bar did not close')
        assert mapped() is not False, 'the live bars were never mapped'
        result = context.stra_get_bars(CODE, 'm1', 2)
        missing_history = day == second and missing_close
        assert list(result.closes) == ([] if missing_history else [prior_close]) + [live_price + 931]
        retained.append((result, result.ndarray.copy()))
        factor = 3 if day == second else 2
        assert (day, 931, (live_price + 931) * factor) in adjusted_bars, adjusted_bars
        if day == second:
            adjusted = context.stra_get_bars(CODE + '+', 'm1', 1)
            assert list(adjusted.closes) == [(live_price + 931) * factor]
            context.stra_sub_ticks(CODE)
            manual_factor, reload_requested = 4, True
            tick(day, 931, 1000)
            assert not reload_requested
            adjusted = context.stra_get_bars(CODE + '+', 'm1', 1)
            assert list(adjusted.closes) == [(live_price + 931) * 4]
            context.stra_sub_ticks(CODE)
            assert list(context.stra_get_bars(CODE, 'm1', 1).closes) == [live_price + 931]
        extra_m1 = ()
        if day == second and not missing_close:
            context.stra_get_bars(CODE, 'm3', 1)
            context.stra_sub_bar_events(CODE, 'm3')
            tick(day, 932)
            assert (day, 'm1', 932, live_price + 932) not in bars
            publish_realtime('m1', day, 932, live_price)
            # Rebuild the m3 cache after the Writer published 09:32 but before the
            # Reader dispatched it. The following notification must not add it twice.
            context.stra_get_bars(CODE, 'm3', 20)
            publish_realtime('m1', day, 933, live_price)
            tick(day, 933)
            wait_for(lambda: derived_bars, 'the 09:33 m3 bar did not close')
            assert derived_bars == [(day, 933, 300.0)], derived_bars
            extra_m1 = (932, 933)
        tick(day, 934)
        tick(day, 935)
        if day == first:
            result = context.stra_get_ticks(CODE + '+', 1)
            assert result is not None and list(result.ndarray['price']) == [6.0]
            context.stra_sub_ticks(CODE)
        wait_for(lambda: (day, 'm5', 935, live_price + 935) in bars, 'first m5 bar did not close')
        assert list(context.stra_get_bars(CODE, 'm5', 2).closes) == [prior_close, live_price + 935]
        assert (day, day, 935 * 100000) in ticks, ticks  # Preserve price updates at the section boundary.
        tick(day, 1200)
        tick(day, 1300)
        assert day not in ended and began.count(day) == 1, (began, ended)
        if day == first and missing_close:
            publish_last_realtime(day, live_price)
            write_history((prior, 1.0), (first, 7.0))
            (work/'archive/min1/SSE/510300.dsb').unlink()
            continue
        tick(day, END)
        assert (day, day, END * 100000) in ticks, ticks  # Last available closing quote.
        tick(day, END, 1000)
        assert day not in ended, 'session closed before the Writer published the last bar'
        if missing_close:
            # A healthy main m1 series should schedule at the close while m5 is missing.
            publish_realtime('m1', day, END, live_price)
            tick(day, END, 5000)
        else:
            publish_last_realtime(day, live_price)
            tick(day, END, 1250)
        wait_for(lambda: day in ended, 'the last minute did not trigger session end')
        wait_for(lambda: mapped() is not True, 'the Reader retained a DMB mapping after session end')
        expected = {**LABELS, 'm1': LABELS['m1'] + extra_m1}
        if missing_close:
            expected['m5'] = (935,)
        assert schedules.count((day, END)) == 1, schedules
        assert all(bars.count((day, period, hhmm, live_price + hhmm)) == 1
                   for period, times in expected.items() for hhmm in times), bars
        assert [(period, hhmm) for bar_day, period, hhmm, _ in bars if bar_day == day
                and hhmm not in expected[period]] == [], bars
        assert context.stra_get_position(CODE) == 100
        for path in dmb.values():
            path.unlink()
        if day == first:
            tick_dmb.unlink(missing_ok=True)
            extra_dmb.discard(tick_dmb)
            write_history((prior, 1.0), (first, 7.0))

    assert [day for day in began if day in (first, second)] == [first, second], began
    assert [day for day in ended if day in (first, second)] == [first, second], ended
    assert len(init_calls) == 1, init_calls
    assert not callback_errors, callback_errors
    assert all((result.ndarray == original).all() for result, original in retained), 'stale WtNpKline array'
    print(f'PASS: native CTA retained ticks and overnight position (missing close: {missing_close}), released DMB, '
          'read first and last m1/m5 and refreshed DSB in one process', flush=True)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, default=ROOT/'build/wt-native/runtime')
    parser.add_argument('--worker', action='store_true', help=SUPPRESS)
    parser.add_argument('--missing-close', action='store_true', help=SUPPRESS)
    parser.add_argument('--holiday-start', action='store_true', help=SUPPRESS)
    parser.add_argument('--range-gap', action='store_true', help=SUPPRESS)
    parser.add_argument('--hft', action='store_true', help='Run only the HFT rollover probe')
    parser.add_argument('--hft-no-rollover', action='store_true', help=SUPPRESS)
    parser.add_argument('--hft-slow-loader', action='store_true', help=SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        # Run the in-process asynchronous native engine in a disposable worker.
        faulthandler.enable()
        status = 0
        try:
            worker(args.runtime.resolve(), args.missing_close, args.holiday_start, args.range_gap,
                   args.hft, args.hft_no_rollover, args.hft_slow_loader)
        except Exception:
            print_exc()
            status = 1
        sys.stdout.flush()
        sys.stderr.flush()
        if os.name == 'nt':
            # os._exit invokes DLL detach on Windows while the probe's ticker is still live.
            from _winapi import GetCurrentProcess, TerminateProcess
            TerminateProcess(GetCurrentProcess(), status)
        os._exit(status)
    for flag in ('--hft', '--hft-no-rollover', '--hft-slow-loader'):
        with TemporaryDirectory() as tmp:
            subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--runtime',
                            str(args.runtime.resolve()), '--worker', flag], cwd=tmp, check=True, timeout=65)
    if args.hft:
        return
    for missing_close in (False, True):
        with TemporaryDirectory() as tmp:
            command = [sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--runtime',
                       str(args.runtime.resolve()), '--worker']
            if missing_close:
                command.append('--missing-close')
            subprocess.run(command, cwd=tmp, check=True, timeout=65)
    with TemporaryDirectory() as tmp:
        subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--runtime',
                        str(args.runtime.resolve()), '--worker', '--range-gap'], cwd=tmp, check=True, timeout=65)
    if os.name != 'nt':
        # Set the child wall clock to 08:xx using a fixed timezone, then mark that day as closed.
        shift = datetime.now(timezone.utc).hour - 8
        with TemporaryDirectory() as tmp:
            subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--runtime',
                            str(args.runtime.resolve()), '--worker', '--holiday-start'], cwd=tmp,
                           env=dict(os.environ, TZ=f'UTC{shift:+d}'), check=True, timeout=65)


if __name__ == '__main__':
    main()
