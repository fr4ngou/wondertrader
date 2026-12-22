"""验证 WT 仅用本地 DSB 回放及原生 CSV、Loader 和转存兼容性。"""
import argparse
from ctypes import c_double, c_uint32
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
from struct import pack
import subprocess
import sys
from tempfile import TemporaryDirectory
from traceback import format_exc

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASE = HERE / 'fixtures/native_history'
CODE = 'SSE.ETF.510300'
AUX_CODE = 'SSE.ETF.510050'
LATE_CODE = 'SSE.ETF.510500'
SHANGHAI = timezone(timedelta(hours=8))
CASES = ('legacy-csv', 'legacy-csv-cache', 'legacy-dsb', 'legacy-loader', 'legacy-export', 'qmt-raw',
         'legacy-raw', 'legacy-fallback', 'legacy-order', 'legacy-duplicate', 'dsb-factor-gap', 'dsb-duplicate', 'dsb-order',
         'dsb-gaps', 'dsb-short', 'dsb-cold', 'dsb-stale', 'dsb-close-only', 'dsb-missing', 'dsb-daily',
         'dsb-adjusted', 'dsb-hfq', 'dsb-aux', 'dsb-aux-daily', 'legacy-empty',
         'dsb-m5', 'dsb-aligned', 'dsb-invalid', 'dynamic-dsb', 'dynamic-csv', 'dynamic-loader',
         'dynamic-daily', 'dynamic-daily-gap', 'dynamic-minute-gap',
         'dynamic-cached-before', 'dynamic-cached-after',
         'legacy-retry', 'legacy-adjusted-retry', 'tick-retry', 'legacy-truncated-retry', 'legacy-old-truncated-retry', 'auto-old-truncated-retry')


def stamp(value):
    return datetime.strptime(str(value), '%Y%m%d%H%M').replace(tzinfo=SHANGHAI)


def label(value, period):
    return int(value.strftime('%Y%m%d' if period == 'd1' else '%Y%m%d%H%M'))


def bars(bar_type, rows, period):
    values = (bar_type * len(rows))()
    for row, (when, price) in zip(values, rows):
        row.date = label(when, 'd1')
        if period != 'd1':
            row.time = label(when, period) - 199000000000
        row.open = row.high = row.low = row.close = row.settle = price
        row.vol, row.money = 10, 10 * price
    return values


def run_case(name, runtime):
    sys.path.insert(0, str(ROOT/'src/QmtAdapters'))
    from native_runtime import check_wheel

    check_wheel('WtBtPorter', 'WtDataStorage', 'WtDtHelper', runtime=runtime)
    from wtpy import BaseCtaStrategy, EngineType, WTSBarStruct, WtBtEngine
    from wtpy.ExtModuleDefs import BaseExtDataLoader
    from wtpy.wrapper import WtDataHelper

    dynamic = name.startswith('dynamic-')
    prewarm = name in ('dynamic-cached-before', 'dynamic-cached-after')
    gap = {'dynamic-daily-gap': stamp(202401110000), 'dynamic-minute-gap': stamp(202401090932)}.get(name)
    retry = name.endswith('-retry')
    auto_retry = name == 'auto-old-truncated-retry'
    retry_adjusted = name == 'legacy-adjusted-retry'
    use_csv = name in ('legacy-csv', 'legacy-csv-cache', 'dynamic-csv')
    use_dsb = name not in ('legacy-csv', 'legacy-export', 'legacy-empty', 'dsb-missing', 'qmt-raw')
    if dynamic:
        use_dsb = name in ('dynamic-dsb', 'dynamic-daily') or gap is not None or prewarm
    bad_order = name in ('dsb-duplicate', 'dsb-order', 'legacy-duplicate')
    raw_loader = name in ('legacy-raw', 'legacy-fallback')
    adjusted = name in ('dsb-adjusted', 'dsb-hfq', 'dsb-factor-gap')
    auxiliary = name in ('dsb-aux', 'dsb-aux-daily')
    query_code = CODE + ('+' if name == 'dsb-hfq' else '-') if adjusted or retry_adjusted else CODE
    use_legacy_loader = auto_retry or raw_loader or retry_adjusted or name in ('legacy-retry', 'legacy-truncated-retry', 'legacy-old-truncated-retry') or name in (
        'legacy-order', 'legacy-duplicate', 'legacy-dsb', 'legacy-loader', 'legacy-export', 'legacy-empty', 'dynamic-loader')
    expect_legacy_call = use_legacy_loader and name not in ('legacy-dsb', 'legacy-duplicate')
    aligned = name == 'dsb-aligned'
    daily = name in ('dsb-daily', 'dynamic-daily', 'dynamic-daily-gap') or adjusted or retry_adjusted or raw_loader
    step = 5 if name == 'dsb-m5' else 1
    base_period = 'd1' if daily else f'm{step}'
    period = 'm3' if aligned else base_period
    if daily:
        # 预热和回放各缺一天，动态订阅场景回放两天，其余场景最后一根在回测结束后。
        before = [stamp(f'2024010{day}0000') for day in (2, 3, 5)]
        during = [stamp(f'202401{day:02}0000') for day in (10, 11)]
        start, end = 202401090930, 202401111500 if dynamic else 202401101500
        if gap:
            during[-1], end = stamp(202401120000), 202401121500
        visible_count = 2 if dynamic else 1
        pre_roll = 3
    elif aligned:
        # 对齐到小节时，原生 m3 把下午 13:03 放入 13:06 的合成线。
        before = [stamp(202401051500) - timedelta(minutes=i*3) for i in range(4, -1, -1)]
        during = [stamp(202401090930) + timedelta(minutes=i*3) for i in range(1, 41)]
        during += [stamp(202401091300) + timedelta(minutes=i*3) for i in range(1, 6)]
        start, end = 202401090930, 202401091312
        visible_count, pre_roll = 44, 5
    else:
        before = [stamp(202401051500) - timedelta(minutes=i*step) for i in range(13, -1, -1)]
        during = [stamp(202401090930) + timedelta(minutes=i*step) for i in range(1, 8)]
        start, end = 202401090930, label(during[-2], period)
        visible_count = 6
        pre_roll = 5
        # 窗口按真实存在的行计数。最后一条晚于结束时刻，不可见。
        if gap:
            during = [during[0], during[2]]
            end, visible_count = label(during[-1], period), 2
        elif name == 'dsb-close-only':
            during = [stamp(202401091500), stamp(202401101500)]
            end, visible_count = 202401101500, 2
        elif name == 'dsb-short':
            before = before[-2:]
        elif name in ('dsb-cold', 'dsb-missing', 'legacy-empty'):
            before = []
        elif name in ('dsb-gaps', 'dsb-m5'):
            del before[-2]
            del during[2]
            visible_count -= 1
        if bad_order or name in ('dsb-stale', 'dsb-missing', 'dsb-invalid', 'legacy-empty'):
            during, visible_count = [], 0
    if aligned:
        timeline = [stamp(202401051500) - timedelta(minutes=i) for i in range(16, -1, -1)]
        timeline += [stamp(202401090930) + timedelta(minutes=i) for i in range(1, 121)]
        timeline += [stamp(202401091300) + timedelta(minutes=i) for i in range(1, 16)]
    else:
        timeline = before + during
    local_price = {when: float(index + 10) for index, when in enumerate(timeline)}
    local_rows = list(local_price.items())
    fetched_price = 99.
    storage = Path.cwd()/'storage'
    storage.mkdir()
    dsb = storage/'his'/('day' if daily else f'min{step}')/'SSE'/'510300.dsb'
    if use_dsb:
        dsb.parent.mkdir(parents=True)
        if bad_order:
            local_rows.insert(2, local_rows[0 if name == 'dsb-order' else 1])
        elif name == 'dsb-gaps':
            local_rows.insert(1, (timeline[0], -1.))  # 无效价格不参与重复时间检查
        elif name == 'dsb-factor-gap':
            del before[1]  # DSB 仍含 1 月 3 日原价，只有当天的复权因子无效
        assert WtDataHelper().store_bars(str(dsb), bars(WTSBarStruct, local_rows, base_period),
                                        len(local_rows), 'd' if daily else base_period)
        if retry_adjusted:
            # 预复权文件已经读入两根，原价文件校验失败时不能保留这两根或据此生成 d2。
            assert WtDataHelper().store_bars(str(dsb.with_name('510300-.dsb')),
                                            bars(WTSBarStruct, local_rows[:2], 'd1'), 2, 'd')
        if name == 'dsb-daily':
            # 辅助证券仅有回测开始后的日线，初始化时已闭合根数为零。
            assert WtDataHelper().store_bars(str(dsb.with_name('510050.dsb')),
                                            bars(WTSBarStruct, local_rows[-2:], 'd1'), 2, 'd')
        if auxiliary:
            shutil.copyfile(dsb, dsb.with_name('510050.dsb'))
            if name == 'dsb-aux-daily':
                day = storage/'his/day/SSE/510050.dsb'
                day.parent.mkdir(parents=True)
                assert WtDataHelper().store_bars(str(day), bars(WTSBarStruct, local_rows[:1], 'd1'), 1, 'd')
    if use_csv:
        csv = storage/'csv'/f'{CODE}_{period}.csv'
        csv.parent.mkdir()
        with csv.open('w', encoding='ascii', newline='\n') as file:
            file.write('date,time,open,high,low,close,volume,turnover,open_interest,diff_interest,settle\n')
            for when, price in local_rows:
                value = price + (100. if name == 'legacy-csv-cache' else 0.)
                file.write(f'{when:%Y-%m-%d},{when:%H:%M},{value},{value},{value},{value},10,{value*10},0,0,{value}\n')

    def dsb_snapshot():
        return {path: path.read_bytes() for path in storage.rglob('*.dsb')}

    if dynamic:
        for symbol in (AUX_CODE, LATE_CODE):
            target = dsb.with_name(symbol.rsplit('.', 1)[-1] + '.dsb')
            if gap:
                # 主序列缺一根，两只辅助证券在这段时间都有线。
                rows = local_rows[:-1] + [(gap, 77.), local_rows[-1]]
                assert WtDataHelper().store_bars(str(target), bars(WTSBarStruct, rows, period),
                                                len(rows), 'd' if daily else period)
            elif use_dsb:
                shutil.copyfile(dsb, target)
            if use_csv:
                shutil.copyfile(csv, csv.with_name(f'{symbol}_{period}.csv'))
    originals = dsb_snapshot()
    legacy_calls = []
    raw_calls, factor_calls = [], []

    class LegacyLoader(BaseExtDataLoader):
        def load_final_his_bars(self, code, requested_period, feeder):
            legacy_calls.append((code, requested_period))
            if retry:
                return False
            if name == 'legacy-empty':
                return True
            for batch in ((during, before) if name == 'legacy-order' else (before, during)):
                rows = [(when, 77. if raw_loader else fetched_price) for when in batch]
                feeder(bars(WTSBarStruct, rows, period), len(rows))
            return not raw_loader

        def load_raw_his_bars(self, code, requested_period, feeder):
            raw_calls.append((code, requested_period))
            if retry:
                return False
            for batch in ((during, before) if name == 'legacy-order' else (before, during)):
                feeder(bars(WTSBarStruct, [(t, fetched_price) for t in batch], period), len(batch))
            return name in ('legacy-raw', 'legacy-order')

        def load_adj_factors(self, stdCode='', feeder=None):
            if not raw_loader:
                return False
            factor_calls.append(stdCode)
            feeder(CODE, (c_uint32 * 2)(20240102, 20240109), (c_double * 2)(1.5, 8.))
            if not stdCode or name == 'legacy-fallback':
                return False
            # 全市场加载失败后按证券重试。同日取最后一条，传统模式按完整因子序列复权。
            feeder(CODE, (c_uint32 * 2)(20240111, 20240109), (c_double * 2)(4., 2.))
            return True

    strategy_errors = []
    opened, settled = [], []
    replayed = []
    completed = []
    expanded_before_close = []
    held = []
    ticks = []
    dynamic_ticks = []
    dynamic_bars = []

    class Probe(BaseCtaStrategy):
        def check_bars(self, ctx, expected, first=False):
            count = max(pre_roll, len(expected))
            result = ctx.stra_get_bars(query_code, period, count, isMain=first)
            if not expected:
                assert result is None, (name, result)
                return
            assert result is not None, (name, expected)
            assert [int(t) for t in result.bartimes] == [label(when, period) for when in expected]
            closing_rows = [when - timedelta(minutes=1) if aligned and 13 <= when.hour < 15 else when
                            for when in expected]
            assert list(result.closes) == [
                fetched_price if (expect_legacy_call and not retry and name not in ('legacy-fallback', 'legacy-order')) or name == 'qmt-raw' else
                local_price[when] * (2 if name == 'dsb-hfq' else 1)
                / (2 if adjusted and when in before else 1) for when in closing_rows]
            if aligned and expected[-1] == stamp(202401091306):
                assert result.opens[-1] == local_price[stamp(202401091303)]
            if raw_loader:
                for suffix in ('-', '+'):
                    result_adj = ctx.stra_get_bars(CODE + suffix, period, count)
                    if name == 'legacy-fallback':
                        assert result_adj is None
                    else:
                        assert list(result_adj.closes) == [
                            fetched_price * (1.5 if t in before else 2) / (4 if suffix == '-' else 1)
                            for t in expected]
            return result

        def on_init(self, ctx):
            try:
                if retry_adjusted:
                    pair = ctx.stra_get_bars(query_code, 'd2', 2)
                    if broken:
                        assert pair is None
                        return
                    assert list(pair.bartimes) == [20240103]
                elif broken:
                    assert ctx.stra_get_bars(query_code, period, pre_roll, isMain=True) is None
                    return
                if name == 'dsb-invalid' or bad_order:
                    assert ctx.stra_get_bars(CODE, period if bad_order else 'm241', pre_roll, isMain=True) is None
                    return
                if name == 'dsb-daily':
                    # 先读原生合成周期会创建尚未定位的 d1 缓存，随后仍应按回放时钟读 d1。
                    pair = ctx.stra_get_bars(CODE, 'd2', 2)
                    assert list(pair.bartimes) == [20240103]
                    assert list(pair.closes) == [local_price[before[1]]]
                    for _ in range(2):
                        assert ctx.stra_get_bars(AUX_CODE, 'd2', 1) is None
                if name == 'dsb-missing':
                    # 反过来，无日线的空缓存也不能作为多日合成的非空输入。
                    assert ctx.stra_get_bars(CODE, 'd1', 1) is None
                    assert ctx.stra_get_bars(CODE, 'd2', 1) is None
                # m3 预热创建 m1 缓存，首次订阅 m1 则等到主序列的闭合回调中。
                if name == 'dynamic-cached-before':
                    assert ctx.stra_get_bars(LATE_CODE, 'm3', 1) is not None
                initial = self.check_bars(ctx, before[-pre_roll:], first=True)
                if name == 'dynamic-cached-after':
                    assert ctx.stra_get_bars(LATE_CODE, 'm3', 1) is not None
                if dynamic:
                    ctx.stra_sub_ticks(CODE)
                    ctx.stra_sub_bar_events(CODE, period)
                if auxiliary or name == 'dsb-hfq':
                    ctx.stra_sub_ticks(AUX_CODE if auxiliary else CODE)
                if name == 'dsb-gaps':
                    held.extend((initial, initial.ndarray.copy()))
                    ctx.stra_sub_ticks(CODE)
                self.check_bars(ctx, before[-pre_roll:])
            except Exception:
                strategy_errors.append(format_exc())

        def on_tick(self, ctx, code, tick):
            if dynamic:
                try:
                    dynamic_ticks.append((code, ctx.stra_get_date() if daily else ctx.stra_get_time()))
                    if gap and len(replayed) == 1:
                        assert tick['price'] == local_price[during[-1]], (code, tick['price'])
                        # 包括主序列先收到 Tick、辅助序列尚未模拟的时刻。不能提前消费闭合事件。
                        for symbol in (AUX_CODE, LATE_CODE):
                            result = ctx.stra_get_bars(symbol, period, 2)
                            assert list(result.bartimes) == [label(during[0], period), label(gap, period)]
                            assert list(result.closes) == [local_price[during[0]], 77.]
                    if len(dynamic_ticks) == 1:
                        # 在首个模拟 Tick 内扩容，新增证券从第二个价格开始接收。
                        result = ctx.stra_get_bars(AUX_CODE, period, 1)
                        assert result.bartimes[-1] == label(before[-1], period)
                        ctx.stra_sub_ticks(AUX_CODE)
                        ctx.stra_sub_bar_events(AUX_CODE, period)
                except Exception:
                    strategy_errors.append(format_exc())
                return
            if auxiliary or name == 'dsb-hfq':
                ticks.append((code, tick['price']))
            if name != 'dsb-gaps' or ctx.stra_get_time() != 932 or expanded_before_close:
                return
            expanded_before_close.append(True)
            try:
                # 09:32 模拟 Tick 正在回放，09:32 的线还不能暴露给策略。
                assert replayed == during[:1]
                self.check_bars(ctx, (before + replayed)[-12:])
                previous, expected = held
                assert (previous.ndarray == expected).all(), '扩窗改变了策略之前保留的 K 线'
            except Exception:
                strategy_errors.append(format_exc())

        def on_bar(self, ctx, code, bar_period, row):
            if not dynamic:
                return
            try:
                dynamic_bars.append((code, row['date'] if daily else row['time'] % 10000))
                if len(dynamic_bars) == 1:
                    # 回调内重查主线不应取消本轮 on_calculate。
                    assert ctx.stra_get_bars(CODE, period, 1).bartimes[-1] == label(before[-1], period)
                    # 闭合分发时再次扩容，不能漏掉 AUX 或在本轮补发 LATE。
                    for _ in range(2):
                        result = ctx.stra_get_bars(LATE_CODE, period, 1)
                        assert result.bartimes[-1] == label(before[-1], period)
                    ctx.stra_sub_ticks(LATE_CODE)
                    ctx.stra_sub_bar_events(LATE_CODE, period)
            except Exception:
                strategy_errors.append(format_exc())

        def on_calculate(self, ctx):
            try:
                index = len(replayed)
                expected = during[index]
                expected_stamp = label(expected.replace(hour=15), 'm1') if daily else label(expected, period)
                assert ctx.stra_get_date() * 10000 + ctx.stra_get_time() == expected_stamp
                replayed.append(expected)
                self.check_bars(ctx, (before + replayed)[-pre_roll:])
                if prewarm:
                    result = ctx.stra_get_bars(LATE_CODE, period, 1)
                    assert result.bartimes[-1] == label(expected, period)
                if name == 'dsb-daily' or retry_adjusted:
                    pair = ctx.stra_get_bars(query_code, 'd2', 2)
                    assert list(pair.bartimes) == [20240103, 20240110]
                    assert pair.closes[-1] == local_price[expected]
                if name == 'dsb-aux' and index == 0:
                    # 原先仅订 Tick 的证券转为显式取线，不应生成两份模拟 Tick。
                    assert ctx.stra_get_bars(AUX_CODE, 'm1', 1).closes[-1] == local_price[expected]
                if name == 'dsb-aux-daily' and index == 0:
                    assert ctx.stra_get_bars(AUX_CODE, 'd1', 1).closes[-1] == local_price[before[0]]
            except Exception:
                strategy_errors.append(format_exc())

        def on_session_begin(self, ctx, trading_day):
            opened.append(trading_day)

        def on_session_end(self, ctx, trading_day):
            settled.append(trading_day)

        def on_backtest_end(self, ctx):
            completed.append(True)

    shutil.copyfile(ROOT/'dist/WtBtRunner/logcfgbt.yaml', 'logcfgbt.yaml')
    Path('holidays.json').write_text('{"CHINA":["20240101","20240108"]}', encoding='ascii')
    files = {key: str(BASE/name) for key, name in (
        ('commodity', 'commodities.json'), ('contract', 'contracts.json'), ('session', 'sessions.json'))}
    files['holiday'] = str(Path('holidays.json').resolve())
    replay = dict(basefiles=files, fees=str(BASE/'fees.json'), tick=name == 'tick-retry', align_by_section=aligned)
    if adjusted or retry_adjusted:
        if name == 'dsb-hfq':
            commodities = json.loads(Path(files['commodity']).read_text(encoding='utf8'))
            commodities['SSE']['ETF']['category'] = 4  # 与内置 ETF 示例的品种表一致
            Path('etf.json').write_text(json.dumps(commodities), encoding='ascii')
            files['commodity'] = str(Path('etf.json').resolve())
        # 回测窗口结束后的因子不得改变当次前复权基准。
        factors = [dict(date=20240109, factor=2), dict(date=20240111, factor=4)]
        if retry_adjusted:
            factors = [dict(date=20240102, factor=1)]
        if name == 'dsb-factor-gap':
            factors.extend([dict(date=20240103, factor=0), dict(date=20240105, factor=1)])
        Path('factors.json').write_text(json.dumps({'SSE': {'ETF.510300': factors}}), encoding='ascii')
        replay['adjfactor'] = str(Path('factors.json').resolve())
    if name == 'legacy-fallback':
        Path('empty.json').write_text('{"SSE":{"ETF.510300":[]}}', encoding='ascii')
        replay['adjfactor'] = str(Path('empty.json').resolve())
    engine = WtBtEngine(EngineType.ET_CTA, logCfg='logcfgbt.yaml')
    engine.init_with_config(str(BASE), dict(env=dict(mocker='cta'), replayer=replay))
    engine.configBacktest(start, end)
    engine.configBTStorage('csv' if use_csv else 'wtp', str(storage))
    if use_legacy_loader:
        auto = auto_retry or name in ('legacy-duplicate', 'legacy-dsb', 'legacy-export', 'legacy-empty')
        engine.set_extended_data_loader(LegacyLoader(), bAutoTrans=auto)
    elif name == 'qmt-raw':
        from unittest.mock import Mock
        from history.bars import Bar, HistoryResult
        from history.wtpy_loader import QmtHistoryLoader

        # 走原生回测回调，仅替换远端行情源。范围包含预热期和最后一根闭合线。
        source = Mock()
        cutoff = stamp(end)
        until = cutoff + timedelta(milliseconds=1)
        source.query.return_value = HistoryResult(tuple(
            Bar(t, fetched_price, fetched_price, fetched_price, fetched_price, 10, fetched_price * 10)
            for t in timeline if t < until), 'qmt', True)
        loader = QmtHistoryLoader(source, start=timeline[0], end=until, as_of=cutoff)
        engine.set_extended_data_loader(loader)
    engine.commitBTConfig()
    engine.set_cta_strategy(Probe(f'bt_{name}'), persistData=False)
    error = None
    broken = retry
    try:
        if retry:
            invalid = local_rows.copy()
            invalid.insert(2, local_rows[0 if name == 'tick-retry' else 1])
            assert WtDataHelper().store_bars(str(dsb), bars(WTSBarStruct, invalid, base_period),
                                            len(invalid), 'd' if daily else base_period)
            expected_error = 'duplicate or out-of-order DSB bars'
            if name == 'legacy-truncated-retry':
                dsb.write_bytes(originals[dsb][:-1])
                expected_error = 'cannot read local DSB'
            elif name.endswith('old-truncated-retry'):
                # 旧版裸文件末尾残缺，即使前一行完整也不能按短历史缓存。
                row = pack('<II6dIIi', 20240108, 3401081500, *([20.] * 6), 10, 0, 0)
                dsb.write_bytes(pack('<8sHH', b'&^%$#@!', 21, 1) + row + row[:-1])
                expected_error = 'Invalid transferred bars' if auto_retry else 'cannot read local DSB'
            for _ in range(2):
                try:
                    engine.run_backtest(bAsync=False, bNeedDump=False)
                except RuntimeError as failure:
                    assert '510300' in str(failure) and expected_error in str(failure), failure
                else:
                    raise AssertionError('同一引擎再次读取损坏 DSB 时必须继续报错')
                assert not strategy_errors and not replayed and completed, (strategy_errors, replayed, completed)
                completed.clear()
            dsb.write_bytes(originals[dsb])
            broken = False
        engine.run_backtest(bAsync=False, bNeedDump=False)
        if name in ('legacy-order', 'legacy-retry'):
            # Loader 回退 DSB 后复用同一个引擎延长结束时间，不能丢掉新增的最后一分钟。
            assert completed and replayed == during[:visible_count]
            replayed.clear()
            completed.clear()
            visible_count = len(during)
            engine.set_time_range(start, label(during[-1], period))
            engine.run_backtest(bAsync=False, bNeedDump=False)
    except RuntimeError as failure:
        if name != 'dsb-invalid' and not bad_order:
            raise
        error = str(failure)
    finally:
        engine.release_backtest()
    assert not strategy_errors, strategy_errors
    codes = (CODE, AUX_CODE, LATE_CODE) if dynamic else (CODE,)
    if name == 'legacy-order':
        assert raw_calls == [(CODE, period)], raw_calls
    if raw_loader:
        codes = (CODE, CODE + '-', CODE + '+')
        assert raw_calls == [(CODE, period)] * 3, raw_calls
        assert factor_calls == ['', CODE], factor_calls
    if auto_retry:
        assert not legacy_calls and not raw_calls, (legacy_calls, raw_calls)
    elif retry and use_legacy_loader:
        # 修正文件后第三次才建立缓存。复权证券还需单独加载原价模拟 Tick。
        assert legacy_calls == [(query_code, period)] * 3 + ([(CODE, period)] if retry_adjusted else []), legacy_calls
        assert raw_calls == [(CODE, period)] * len(legacy_calls), raw_calls
    else:
        assert legacy_calls == ([(code, period) for code in codes] if expect_legacy_call else []), legacy_calls
    if dynamic:
        stamps = [label(t, period) if daily else label(t, period) % 10000 for t in during[:visible_count]]
        # LATE 首次取线时当根不可见。闭合后不能补发这根线，下一轮从开盘价开始模拟。
        if prewarm:
            codes = ((LATE_CODE, CODE, AUX_CODE) if name == 'dynamic-cached-before'
                     else (CODE, LATE_CODE, AUX_CODE))
        expected_bars = [(code, t) for t in stamps for code in codes if code != LATE_CODE or t != stamps[0]]
        if gap:
            # 只模拟当前价格，闭合时仍需按证券依次分发两根辅助线。
            missing = label(gap, period) if daily else label(gap, period) % 10000
            expected_bars = [(CODE, stamps[0]), (AUX_CODE, stamps[0]), (CODE, stamps[1]),
                             (AUX_CODE, missing), (AUX_CODE, stamps[1]),
                             (LATE_CODE, missing), (LATE_CODE, stamps[1])]
        expected_ticks = [(code, t) for t in stamps for price in range(4) for code in codes
                          if t != stamps[0] or code == CODE or (code == AUX_CODE and price)]
        assert dynamic_ticks == expected_ticks, dynamic_ticks
        assert dynamic_bars == expected_bars, dynamic_bars
    if name == 'qmt-raw':
        assert not loader.failures, loader.failures
        source.query.assert_called_once_with(CODE, period, timeline[0], until, as_of=cutoff, adjustment='none')
    if name == 'dsb-invalid':
        assert error and CODE in error and 'invalid backtest bar period' in error, error
    if bad_order:
        assert error and '510300' in error and 'duplicate or out-of-order DSB bars' in error, error
    assert bool(expanded_before_close) == (name == 'dsb-gaps')
    assert completed and replayed == during[:visible_count], replayed
    if auxiliary or name == 'dsb-hfq':
        ticker = AUX_CODE if auxiliary else CODE
        assert ticks == [(ticker, local_price[t]) for t in during[:visible_count] for _ in range(4)], ticks
    if name in ('dsb-stale', 'dsb-missing', 'dsb-close-only'):
        expected_days = [int(d.strftime('%Y%m%d')) for d in during]
        assert opened == settled == expected_days, (opened, settled, expected_days)
    if name == 'dynamic-csv':
        assert not originals and set(dsb_snapshot()) == {dsb.with_name(c.rsplit('.', 1)[-1] + '.dsb') for c in codes}
    elif name in ('legacy-csv', 'legacy-export'):
        assert not originals and list(dsb_snapshot()) == [dsb]
    else:
        assert dsb_snapshot() == originals, '未启用转存时不应写入 DSB'
    print(f'PASS {name}: {len(replayed)} replay bars', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, default=ROOT/'build/wt-native/runtime')
    parser.add_argument('--native', action='store_true',
                        help='运行 08b230dd 的 CSV、本地 DSB、原价 Loader 和 5 分钟回放冒烟测试')
    parser.add_argument('--worker', choices=CASES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        run_case(args.worker, args.runtime.resolve())
    else:
        cases = ('legacy-csv', 'legacy-dsb', 'qmt-raw', 'dsb-m5') if args.native else CASES
        for case in cases:
            with TemporaryDirectory() as directory:
                subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).resolve()),
                                '--runtime', str(args.runtime.resolve()), '--worker', case],
                               cwd=directory, check=True, timeout=45)


if __name__ == '__main__':
    main()
