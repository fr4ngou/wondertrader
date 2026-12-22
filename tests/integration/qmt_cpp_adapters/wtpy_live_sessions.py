"""在独立进程里验证原生 CTA/HFT 单日会话、DSB + DMB、复权 Tick 和自有切片。"""
from argparse import ArgumentParser, SUPPRESS
from ctypes import byref, c_double, c_uint32
from datetime import date, timedelta
import faulthandler
import json
import os
from pathlib import Path
import shutil
import subprocess
from struct import pack
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from traceback import print_exc

ROOT = Path(__file__).resolve().parents[3]
CODE = 'SSE.ETF.510300'
START, END = 930, 1305
LABELS = {'m1': (931, END), 'm5': (935, END)}
DMB_CAPACITY = 8


def worker(runtime, mode):
    adjusted_ticks = mode.split('-', 1)[1] if mode.startswith('adjusted-') else None
    is_hft = mode.startswith('hft') or adjusted_ticks == 'hft'
    intraday_cache = mode == 'intraday-cache'
    sys.path.insert(0, str(ROOT/'src/QmtAdapters'))
    from native_runtime import check_wheel

    check_wheel('WtPorter', 'WtDataStorage', 'WtDtHelper', runtime=runtime)
    from wtpy import BaseCtaStrategy, BaseHftStrategy, EngineType, WTSBarStruct, WtEngine
    from wtpy.ExtModuleDefs import BaseExtDataLoader, BaseExtParser
    from wtpy.WtCoreDefs import WTSOrdDtlStruct, WTSOrdQueStruct, WTSTickStruct, WTSTransStruct
    from wtpy.wrapper import WtDataHelper

    # 未来周五的首个 Tick 推动本地时钟，避免依赖当前交易时段。
    today = date.today()
    first = int((today + timedelta(days=(4 - today.weekday()) % 7 or 7)).strftime('%Y%m%d'))
    prior = int((today - timedelta(days=3)).strftime('%Y%m%d'))
    work = Path.cwd()
    base = ROOT/'tests/integration/qmt_cpp_adapters/fixtures/native_history'
    shutil.copyfile(ROOT/'dist/WtRunnerCta/logcfg.yaml', 'logcfg.yaml')
    sessions = {'SD0930': dict(name='short synthetic A-share day', offset=0,
                              sections=[{'from': START, 'to': 935}, {'from': 1300, 'to': END}])}
    if mode.endswith('-auction'):
        sessions['SD0930']['auction'] = {'from': 929, 'to': 930}
    if intraday_cache:
        sessions['SD0930']['sections'] = [{'from': START, 'to': 1000}]
    (work/'sessions.json').write_text(json.dumps(sessions), encoding='utf-8')
    (work/'holidays.json').write_text(json.dumps({'CHINA': []}), encoding='utf-8')
    config = dict(
        basefiles=dict(session=str(work/'sessions.json'), commodity=str(base/'commodities.json'),
                       contract=str(base/'contracts.json'), holiday=str(work/'holidays.json')),
        data=dict(store=dict(path=str(work/'history'))),
        env=dict(name='hft' if is_hft else 'cta', mode='product',
                 product=dict(session='SD0930')),
        parsers=[], traders=[], executers=[],
    )
    if adjusted_ticks:
        config['env']['poolsize'] = 2 if adjusted_ticks == 'pool' else 0
        config['data']['store']['adjust_flag'] = 3
        products = json.loads((base/'commodities.json').read_bytes())
        products['SSE']['ETF']['category'] = 4
        (work/'products.json').write_text(json.dumps(products), encoding='ascii')
        config['basefiles']['commodity'] = str(work/'products.json')
    (work/'wt.json').write_text(json.dumps(config), encoding='utf-8')
    dmb = {period: work/'history'/'rt'/f'min{period[-1]}'/'SSE'/'510300.dmb' for period in LABELS}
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
            path = work/'history'/'his'/directory/'SSE'/'510300.dsb'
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

    def write_dmb(subpath, block_type, day, struct_type, populate):
        path = work/'history'/'rt'/subpath/'SSE'/'510300.dmb'
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = (struct_type * DMB_CAPACITY)()
        populate(rows[0])
        header = pack('<8sHHIII', b'&^%$#@!', block_type, 3, 1, DMB_CAPACITY, day)
        path.write_bytes(header + bytes(rows))

    context = None
    callback_errors = []
    derived_bars = []

    class Factors(BaseExtDataLoader):
        def load_adj_factors(self, stdCode='', feeder=None):
            feeder(CODE, (c_uint32 * 1)(prior), (c_double * 1)(2))
            return True

    def tick(day, hhmm, millisecond=0, code=CODE, price=3.0):
        value = WTSTickStruct()
        exchange, _, symbol = code.split('.')
        value.exchg, value.code = exchange.encode(), symbol.encode()
        value.price = value.open = value.high = value.low = price
        value.pre_close = 3.0
        value.volume = 1
        if adjusted_ticks:
            value.volume = value.total_volume = 100
            value.turn_over = value.total_turnover = price * 100
        value.action_date = value.trading_date = day
        value.action_time = hhmm * 100000 + millisecond
        engine.push_quote_from_extended_parser('session_test', byref(value), 0)

    if adjusted_ticks:
        # 两个后复权策略共享同一个 Tick，不能重复调整价格或修改原价。
        probes = [('raw', '', 1), ('forward', '-', 1), ('backward', '+', 2), ('backward2', '+', 2)]
        samples = {}

        class TickProbe(BaseHftStrategy if is_hft else BaseCtaStrategy):
            def __init__(self, name, symbol):
                super().__init__(name)
                self.symbol = symbol

            def on_init(self, ctx):
                ctx.stra_sub_ticks(self.symbol)

            def on_tick(self, ctx, code, row):
                samples[self.name()] = (code, row['price'], row['volume'], row['total_volume'],
                                        row['turn_over'], row['total_turnover'])

        engine.init(str(base), str(work/'wt.json'))
        engine.set_extended_data_loader(Factors())
        engine.commitConfig()
        engine.add_exetended_parser(BaseExtParser('session_test'))
        for name, suffix, _ in probes:
            probe = TickProbe(name, CODE + suffix)
            if is_hft:
                engine.add_hft_strategy(probe, trader='')
            else:
                engine.add_cta_strategy(probe)
        engine.run(True)
        for n in range(1, 9):
            samples.clear()
            tick(first, START, n * 100, price=n)
            assert samples == {
                name: (CODE + suffix, n * ratio, 100 / ratio, 100 / ratio,
                       n * 100 * ratio, n * 100 * ratio)
                for name, suffix, ratio in probes
            }, samples
        if adjusted_ticks != 'cta-exit':
            engine.release()
        print(f'PASS: {adjusted_ticks} simultaneous raw/QFQ/HFQ Tick subscriptions with two HFQ consumers', flush=True)
        return

    if intraday_cache:
        labels = (935, 940, 945, 950, 955, 1000)
        rows = (WTSBarStruct * len(labels))()
        for i, hhmm in enumerate(labels):
            bar(rows[i], prior, hhmm, i + 1)
        path = work/'history/his/min5/SSE/510300.dsb'
        path.parent.mkdir(parents=True, exist_ok=True)
        assert helper.store_bars(str(path), rows, len(rows), 'm5')

        class CacheProbe(BaseCtaStrategy):
            def on_init(self, ctx):
                nonlocal context
                context = ctx
                ctx.stra_sub_ticks(CODE)

            def on_bar(self, ctx, code, period, row):
                derived_bars.append((code, period, row['date'], row['time'] % 10000,
                                     row['open'], row['high'], row['low'], row['close'], row['vol']))

        engine.init(str(base), str(work/'wt.json'))
        engine.set_extended_data_loader(Factors())
        engine.commitConfig()
        engine.add_exetended_parser(BaseExtParser('session_test'))
        engine.add_cta_strategy(CacheProbe('intraday_cache'))
        engine.run(True)
        write_realtime(first, 100)
        tick(first, 935)
        # 首次读取 4 根 m5，合成后有两根历史 m10 和今天一根未闭合的 m10。
        # 扩窗到三根时即使缓存总数足够，也必须回读昨日更早的两根 m5。
        code = CODE + '+'
        assert list(context.stra_get_bars(code, 'm10', 1).closes) == [12.]
        expanded = context.stra_get_bars(code, 'm10', 3)
        assert list(expanded.closes) == [4., 8., 12.], expanded.closes
        context.stra_sub_bar_events(code, 'm10')
        tick(first, 939)
        assert not derived_bars, derived_bars
        publish_realtime('m5', first, 940, 100)
        tick(first, 940)
        assert derived_bars == [(code, 'm10', first, 940, 2070., 2080., 2070., 2080., 200.)], derived_bars
        engine.release()
        print('PASS: expanded closed m10 window and completed pending m10 from DMB', flush=True)
        return

    if mode == 'hft-l2':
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

        class LocalHft(BaseHftStrategy):
            def on_init(self, ctx):
                try:
                    nonlocal context
                    context = ctx
                except Exception as exc:
                    callback_errors.append(exc)

        engine.init(str(base), str(work/'wt.json'))
        engine.commitConfig()
        engine.add_hft_strategy(LocalHft('hft_l2_probe'), trader='')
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
            assert (obj.ndarray == expected).all(), 'HFT array corrupted after return'
        assert not callback_errors, callback_errors
        engine.release()
        print('PASS: HFT queries force-copy all 5 slices and L2 layouts match', flush=True)
        return

    began, ended, ticks, bars, schedules = [], [], [], [], []

    class SessionProbe(BaseHftStrategy if is_hft else BaseCtaStrategy):
        def on_init(self, ctx):
            nonlocal context
            try:
                context = ctx
                ctx.stra_sub_ticks(CODE)
            except Exception as exc:
                callback_errors.append(exc)

        def on_session_begin(self, ctx, day):
            began.append(day)

        def on_session_end(self, ctx, day):
            ended.append(day)

        def on_tick(self, ctx, code, row):
            ticks.append(row['action_time'])
            if is_hft and ctx.stra_get_secs() != ticks[-1] % 100000:
                callback_errors.append(('stale HFT clock', ticks[-1], ctx.stra_get_secs()))
            if len(ticks) == 1:
                try:
                    options = {} if is_hft else {'isMain': True}
                    initial = ctx.stra_get_bars(CODE, 'm1', 3, **options)
                    assert list(initial.closes) == [1.0], initial.closes
                    if not is_hft:
                        ctx.stra_sub_bar_events(CODE, 'm1')
                except Exception as exc:
                    callback_errors.append(exc)

        def on_bar(self, ctx, code, period, row):
            try:
                bars.append((row['date'], period, row['time'] % 10000, row['close']))
                if is_hft:
                    reentered = ctx.stra_get_bars(code, period, 4)
                    assert reentered.closes[-1] == row['close']
            except Exception as exc:
                callback_errors.append(exc)

        def on_calculate(self, ctx):
            schedules.append(ctx.stra_get_time())

    write_history((prior, 1.0))
    engine.init(str(base), str(work/'wt.json'))
    engine.commitConfig()
    engine.add_exetended_parser(BaseExtParser('session_test'))
    probe = SessionProbe('local_data')
    if is_hft:
        engine.add_hft_strategy(probe, trader='')
    else:
        engine.add_cta_strategy(probe)
    engine.run(True)
    assert len(began) == 1 and context is not None and not callback_errors, (began, callback_errors)
    # Writer 在 09:30 就已写入当前尚未闭合的 09:31 行。首笔 Tick 取线不能提前读到它，
    # 也不能因此跳过随后更新完成的 09:31 通知。
    write_realtime(first, 0)
    expected_ticks = []
    if mode.endswith('-auction'):
        # 竞价 Tick 可见，但越过 09:30:00 不代表 09:31 已闭合。
        tick(first, 925)
        expected_ticks.append(92500000)
        assert context.stra_get_time() == 925, context.stra_get_time()
        tick(first, 929, 59999)
        expected_ticks.append(92959999)
        sleep(.4)
        assert not bars and not schedules, (bars, schedules)
    tick(first, START)
    expected_ticks.append(START * 100000)
    assert ticks == expected_ticks and not callback_errors, (ticks, callback_errors)
    if is_hft:
        tick(first, START, 12000)
        assert ticks[-1] == START * 100000 + 12000 and not callback_errors, (ticks, callback_errors)
    closed = WTSBarStruct()
    bar(closed, first, 931, 1031)
    with dmb['m1'].open('r+b', buffering=0) as handle:
        handle.seek(24)
        handle.write(bytes(closed))
    tick(first, 931)
    # DMB 没有 09:32，返回已有的历史和当日行，不补造中间行。
    tick(first, 932)
    publish_realtime('m1', first, 933, 100)
    tick(first, 933)
    assert list(context.stra_get_bars(CODE, 'm1', 4).closes) == [1., 1031., 1033.]
    tick(first, 1304)
    publish_realtime('m1', first, END, 100)
    tick(first, END)
    limit = monotonic() + 3
    while not ended and monotonic() < limit:
        sleep(.025)
    engine.release()
    assert ended == [first] and not callback_errors, (ended, callback_errors)
    assert bars == [(first, 'm1', t, t + 100) for t in (931, 933, END)], bars
    if not is_hft:
        assert schedules == [931, 933, END], schedules
    print(f'PASS: {mode} single session, local DSB + sparse DMB, first Tick and closing bar', flush=True)


def main():
    parser = ArgumentParser()
    parser.add_argument('--runtime', type=Path, default=ROOT/'build/wt-native/runtime')
    parser.add_argument('--worker', help=SUPPRESS)
    parser.add_argument('--hft', action='store_true', help='Run only HFT probes')
    args = parser.parse_args()
    if args.worker:
        faulthandler.enable()
        status = 0
        try:
            worker(args.runtime.resolve(), args.worker)
        except Exception:
            print_exc()
            status = 1
        sys.stdout.flush()
        sys.stderr.flush()
        if os.name == 'nt':
            from _winapi import GetCurrentProcess, TerminateProcess
            TerminateProcess(GetCurrentProcess(), status)
        if args.worker == 'adjusted-cta-exit':
            # 独立检查未显式调用 release 时 Python 正常退出和原生静态析构。
            sys.exit(status)
        os._exit(status)
    modes = ['hft', 'hft-auction', 'adjusted-hft', 'hft-l2']
    if not args.hft:
        modes += ['cta', 'cta-auction', 'intraday-cache', 'adjusted-cta', 'adjusted-pool']
        if os.name != 'nt':
            modes.append('adjusted-cta-exit')
    for mode in modes:
        with TemporaryDirectory() as tmp:
            subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--runtime',
                            str(args.runtime.resolve()), '--worker', mode], cwd=tmp, check=True, timeout=65)


if __name__ == '__main__':
    main()
