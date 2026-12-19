"""验证 WT 回测区间加载、本地优先及回放游标。只使用临时行情和替身数据源。"""
import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from traceback import format_exc

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASE = HERE / 'fixtures/native_history'
CODE = 'SSE.ETF.510300'
AUX_CODE = 'SSE.ETF.510050'
SHANGHAI = timezone(timedelta(hours=8))
CASES = ('local', 'minutes', 'm5', 'aligned', 'daily', 'suspension', 'csv', 'csv-cache', 'unresolved',
         'legacy-csv', 'legacy-dsb', 'legacy-loader', 'legacy-export')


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

    use_csv = name in ('csv', 'csv-cache', 'legacy-csv')
    use_dsb = (not use_csv or name == 'csv-cache') and name != 'legacy-export'
    use_legacy_loader = name in ('legacy-dsb', 'legacy-loader', 'legacy-export')
    expect_legacy_call = name in ('legacy-loader', 'legacy-export')
    aligned = name == 'aligned'
    daily = name in ('daily', 'suspension')
    step = 5 if name == 'm5' else 1
    base_period = 'd1' if daily else f'm{step}'
    period = 'm3' if aligned else base_period
    if daily:
        before = [stamp(f'2024010{day}0000') for day in (2, 3, 4, 5)]
        during = [stamp(f'202401{day:02}0000') for day in (9, 10, 11)]
        start, end = 202401090930, 202401101500
        # 第三根是回测结束后的本地数据。
        visible_count = 2
        pre_roll = 3
        holes = {before[-1]} if name == 'suspension' else {before[-2], during[0]}
    elif aligned:
        # 对齐到小节时，原生 m3 把下午 13:03 放入 13:06 的合成线。
        before = [stamp(202401051500) - timedelta(minutes=i*3) for i in range(4, -1, -1)]
        during = [stamp(202401090930) + timedelta(minutes=i*3) for i in range(1, 41)]
        during += [stamp(202401091300) + timedelta(minutes=i*3) for i in range(1, 6)]
        start, end = 202401090930, 202401091312
        visible_count, pre_roll = 44, 5
        holes = {stamp(202401091303)}
    else:
        before = [stamp(202401051500) - timedelta(minutes=i*step) for i in range(13, -1, -1)]
        during = [stamp(202401090930) + timedelta(minutes=i*step) for i in range(1, 8)]
        start, end = 202401090930, label(during[-2], period)
        visible_count = 6
        pre_roll = 5
        holes = {
            'minutes': {before[-9], before[-2], during[3]},
            'm5': {before[-1], during[1]},
            'csv': {before[-2], during[1]},
            'unresolved': {before[-2]},
        }.get(name, set())
    suspended = holes if name == 'suspension' else set()
    if aligned:
        timeline = [stamp(202401051500) - timedelta(minutes=i) for i in range(16, -1, -1)]
        timeline += [stamp(202401090930) + timedelta(minutes=i) for i in range(1, 121)]
        timeline += [stamp(202401091300) + timedelta(minutes=i) for i in range(1, 16)]
    else:
        timeline = before + during
    visible_before = [when for when in before if when not in suspended]
    local_price = {when: float(index + 10) for index, when in enumerate(timeline)}
    local_rows = [(when, price) for when, price in local_price.items() if when not in holes]
    fetched_price = 99.
    storage = Path.cwd()/'storage'
    storage.mkdir()
    dsb = storage/'his'/('day' if daily else f'min{step}')/'SSE'/'510300.dsb'
    if use_dsb:
        dsb.parent.mkdir(parents=True)
        assert WtDataHelper().store_bars(str(dsb), bars(WTSBarStruct, local_rows, base_period),
                                        len(local_rows), 'd' if daily else base_period)
    if use_csv:
        csv = storage/'csv'/f'{CODE}_{period}.csv'
        csv.parent.mkdir()
        with csv.open('w', encoding='ascii', newline='\n') as file:
            file.write('date,time,open,high,low,close,volume,turnover,open_interest,diff_interest,settle\n')
            for when, price in local_rows:
                value = price + (100. if name == 'csv-cache' else 0.)
                file.write(f'{when:%Y-%m-%d},{when:%H:%M},{value},{value},{value},{value},10,{value*10},0,0,{value}\n')

    def dsb_snapshot():
        return {path: path.read_bytes() for path in storage.rglob('*.dsb')}

    originals = dsb_snapshot()
    requests = []
    aux_days = set()
    aux_ticks = []
    legacy_calls = []
    fetched = set()
    loader_errors = []

    class Loader(BaseExtDataLoader):
        def load_bars_by_range(self, code, requested_period, lower, upper, feeder):
            try:
                assert requested_period == base_period
                assert lower.utcoffset() == upper.utcoffset() == timedelta(hours=8)
                assert lower < upper
                if name == 'suspension' and code == AUX_CODE:
                    days = [label(when, 'd1') for when in during[:visible_count] if lower <= when < upper]
                    assert days
                    requests.append((lower, upper))
                    aux_days.update(days)
                    feeder.suspended_days(days)
                    return True
                assert code == CODE
                missing = {when for when in holes if lower <= when < upper}
                assert missing - fetched, (lower, upper, missing, fetched)
                requests.append((lower, upper))
                if name == 'unresolved':
                    return True  # QMT 响应成功，但没有缺失时间标签的 K 线。
                fetched.update(missing)
                if missing & suspended:
                    feeder.suspended_days([label(when, 'd1') for when in missing & suspended])
                # 返回与本地重叠的行，价格不同，用于验证合并时保留本地行。
                rows = [(when, fetched_price) for when in timeline if lower <= when < upper and when not in suspended]
                if rows:
                    feeder(bars(WTSBarStruct, rows, base_period), len(rows))
                return True
            except Exception:
                loader_errors.append(format_exc())
                return False

    class LegacyLoader(BaseExtDataLoader):
        def load_final_his_bars(self, code, requested_period, feeder):
            legacy_calls.append((code, requested_period))
            rows = [(when, fetched_price) for when in timeline]
            feeder(bars(WTSBarStruct, rows, period), len(rows))
            return True

    strategy_errors = []
    replayed = []
    completed = []
    init_calls = []
    expanded_before_close = []
    held = []

    class Probe(BaseCtaStrategy):
        def check_bars(self, ctx, expected, first=False):
            result = ctx.stra_get_bars(CODE, period, len(expected), isMain=first)
            assert result is not None, (name, expected, requests)
            assert [int(t) for t in result.bartimes] == [label(when, period) for when in expected]
            closing_rows = [when - timedelta(minutes=1) if aligned and 13 <= when.hour < 15 else when
                            for when in expected]
            assert list(result.closes) == [
                fetched_price if expect_legacy_call or when in holes else local_price[when] for when in closing_rows]
            if aligned and expected[-1] == stamp(202401091306):
                assert result.opens[-1] == fetched_price
            return result

        def on_init(self, ctx):
            try:
                if name == 'unresolved':
                    assert ctx.stra_get_bars(CODE, period, pre_roll, isMain=True) is None
                    return
                initial = self.check_bars(ctx, visible_before[-pre_roll:], first=True)
                if name == 'minutes':
                    held.extend((initial, initial.ndarray.copy()))
                    ctx.stra_sub_ticks(CODE)
                init_calls.extend(requests)
                self.check_bars(ctx, visible_before[-pre_roll:])
                assert requests == init_calls
                if name == 'suspension':
                    ctx.stra_sub_ticks(AUX_CODE)
            except Exception:
                strategy_errors.append(format_exc())

        def on_tick(self, ctx, code, tick):
            if code == AUX_CODE:
                aux_ticks.append(ctx.stra_get_date())
            if name != 'minutes' or ctx.stra_get_time() != 932 or expanded_before_close:
                return
            expanded_before_close.append(True)
            try:
                # 09:32 模拟 Tick 正在回放，09:32 的线还不能暴露给策略。
                assert replayed == during[:1]
                self.check_bars(ctx, (visible_before + replayed)[-12:])
                assert len(requests) > len(init_calls)
                previous, expected = held
                assert (previous.ndarray == expected).all(), '扩窗改变了策略之前保留的 K 线'
            except Exception:
                strategy_errors.append(format_exc())

        def on_calculate(self, ctx):
            try:
                index = len(replayed)
                expected = during[index]
                expected_stamp = label(expected.replace(hour=15), 'm1') if daily else label(expected, period)
                assert ctx.stra_get_date() * 10000 + ctx.stra_get_time() == expected_stamp
                replayed.append(expected)
                count = 12 if name == 'minutes' and index >= 1 else pre_roll
                self.check_bars(ctx, (visible_before + replayed)[-count:])
                if name == 'minutes' and index == 1:
                    assert len(requests) > len(init_calls)
            except Exception:
                strategy_errors.append(format_exc())

        def on_backtest_end(self, ctx):
            completed.append(True)

    shutil.copyfile(ROOT/'dist/WtBtRunner/logcfgbt.yaml', 'logcfgbt.yaml')
    Path('holidays.json').write_text('{"CHINA":["20240101","20240108"]}', encoding='ascii')
    files = {key: str(BASE/name) for key, name in (
        ('commodity', 'commodities.json'), ('contract', 'contracts.json'), ('session', 'sessions.json'))}
    files['holiday'] = str(Path('holidays.json').resolve())
    engine = WtBtEngine(EngineType.ET_CTA, logCfg='logcfgbt.yaml')
    engine.init_with_config(str(BASE), dict(env=dict(mocker='cta'), replayer=dict(
        basefiles=files, fees=str(BASE/'fees.json'), tick=False, align_by_section=aligned)))
    engine.configBacktest(start, end)
    engine.configBTStorage('csv' if use_csv else 'wtp', str(storage))
    if use_legacy_loader:
        engine.set_extended_data_loader(LegacyLoader(), bAutoTrans=name != 'legacy-loader')
    elif name != 'legacy-csv':
        # 默认 bAutoTrans=True 不能让区间 Loader 转储。
        engine.set_extended_data_loader(Loader())
    engine.commitBTConfig()
    engine.set_cta_strategy(Probe(f'bt_{name}'), persistData=False)
    error = None
    try:
        engine.run_backtest(bAsync=False, bNeedDump=False)
    except RuntimeError as failure:
        if name != 'unresolved':
            raise
        error = str(failure)
    finally:
        engine.release_backtest()
    assert not loader_errors, loader_errors
    assert not strategy_errors, strategy_errors
    assert legacy_calls == ([(CODE, period)] if expect_legacy_call else [])
    if name == 'unresolved':
        assert error and CODE in error and requests, (error, requests)
        assert completed and not replayed and dsb_snapshot() == originals
        print(f'PASS {name}: {error}', flush=True)
        return
    assert fetched == holes
    assert bool(expanded_before_close) == (name == 'minutes')
    assert completed and replayed == during[:visible_count], replayed
    if name == 'suspension':
        assert aux_days == {label(when, 'd1') for when in during[:visible_count]}
        assert not aux_ticks
    if name in ('legacy-csv', 'legacy-export'):
        assert not originals and list(dsb_snapshot()) == [dsb]
    else:
        assert dsb_snapshot() == originals, '区间 Loader 回测不应写入 DSB'
    print(f'PASS {name}: {len(requests)} range requests, {len(replayed)} replay bars', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, default=ROOT/'build/wt-native/runtime')
    parser.add_argument('--worker', choices=CASES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        run_case(args.worker, args.runtime.resolve())
    else:
        for case in CASES:
            with TemporaryDirectory() as directory:
                subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).resolve()),
                                '--runtime', str(args.runtime.resolve()), '--worker', case],
                               cwd=directory, check=True, timeout=45)


if __name__ == '__main__':
    main()
