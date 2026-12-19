"""工程版 wtpy Porter + Reader + 模拟 QueryBars，使用临时合成文件，无交易插件。"""
from argparse import ArgumentParser, SUPPRESS
from datetime import datetime, time, timedelta
import gc
import json
import os
from pathlib import Path
import shutil
from struct import pack
import subprocess
import sys
from tempfile import TemporaryDirectory
from traceback import print_exc
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
CODE = 'SSE.ETF.510300'


def worker(directory):
    sys.path[:0] = [str(HERE), str(ROOT/'src/QmtAdapters')]
    from native_runtime import check_wheel
    check_wheel('WtPorter', 'WtDataStorage', 'WtDtHelper', runtime=directory)
    import plugin_rpc  # 生成临时 gRPC 桩
    from qmt.proxy.v1 import history_pb2 as pb
    from wtpy import BaseCtaStrategy, EngineType, WTSBarStruct, WtEngine
    from wtpy.ExtModuleDefs import BaseExtDataLoader
    from wtpy.wrapper import WtDataHelper
    from history.bars import HistorySource, SHANGHAI, day_number, expected_recent, milliseconds
    from history.wtpy_loader import QmtHistoryLoader, prepare_live_history
    from proxy.exchange_calendar import calendar_version

    here = Path.cwd()
    base = ROOT/'strategies/strategy_v1_wtpy/basefiles'
    shutil.copyfile(ROOT/'dist/WtRunnerCta/logcfg.yaml', 'logcfg.yaml')
    engine = WtEngine(EngineType.ET_CTA, logCfg='logcfg.yaml', genDir=str(here/'generated'))
    today = datetime.now(SHANGHAI).date()
    first = today - timedelta(days=16)
    days = [first + timedelta(days=i) for i in range(17) if (first + timedelta(days=i)).weekday() < 5]
    holiday = max(d for d in days if d < today)
    days.remove(holiday)
    first = days[0]
    calendar = dict(calendar_coverage={k: [day_number(first), day_number(today)] for k in ('SH','SZ')},
                    calendar_weekday_closures={k: [day_number(holiday)] for k in ('SH','SZ')})
    calendar['version'] = calendar_version(calendar)
    previous = max(d for d in days if d < today)
    (here/'factors.json').write_text(json.dumps({'SSE': {'ETF.510300': [
        {'date': day_number(previous), 'factor': 2.0}]}}))
    config = dict(basefiles=dict(session=str(ROOT/'dist/common/sessions.json'), commodity=str(base/'commodities.json'),
                                 contract=str(base/'contracts.json')),
                  data=dict(store=dict(path=str(here/'market'), his_path=str(here/'archive'),
                                       adjfactor=str(here/'factors.json'))),
                  env=dict(name='cta', mode='product', product=dict(session='SD0930')),
                  parsers=[], traders=[], executers=[])
    requests = []
    labels = {}
    files = {}
    holes = set()

    def query(req, timeout):
        assert req.query.instrument.stock_code == '510300.SH' and req.adjustment == pb.ADJUSTMENT_RAW
        period = {pb.BAR_PERIOD_MINUTE: 'm1', pb.BAR_PERIOD_MINUTE_5: 'm5', pb.BAR_PERIOD_DAY: 'd1'}[req.period]
        times = labels[period]
        assert req.query.range.start_ms == milliseconds(times[0])
        assert req.query.range.end_ms == milliseconds(times[-1]) + 1
        requests.append((period, req.query.page_token))
        page = pb.BarPage(info=dict(source_version='fixture'))
        if req.query.page_token:
            assert req.query.page_token == b'next'
            times = times[1:]
        else:
            page.info.next_page_token = b'next'
            times = times[:1]
        for stamp in times:
            if (period, stamp) not in holes:
                page.bars.add(time=int(stamp.timestamp()), open=10, high=11, low=9, close=10, volume=50, amount=500)
        return page

    def local(stamps, price):
        bars = (WTSBarStruct * len(stamps))()
        for row, stamp in zip(bars, stamps):
            row.date = day_number(stamp.date())
            row.time = (row.date - 19900000)*10000 + stamp.hour*100 + stamp.minute
            row.open = row.high = row.low = row.close = price
            row.vol, row.money = 100, price*100
        return bars

    class Probe(BaseCtaStrategy):
        def on_init(self, ctx):
            try:
                cutoff = datetime.strptime(f'{ctx.stra_get_date()}{ctx.stra_get_time():04d}', '%Y%m%d%H%M')
                cutoff = cutoff.replace(tzinfo=SHANGHAI)
                assert ctx.stra_get_bars(CODE, 'd1', 50000) is None
                assert not requests
                for period in ('m1', 'm5', 'd1'):
                    recent = expected_recent(list(map(day_number, days)), period,
                                             datetime.combine(first, time.min, SHANGHAI), cutoff)
                    # 日线覆盖恰好等于请求根数，前一交易日的预取不能越过 Agent 允许的起点。
                    count = len(recent) if period == 'd1' else 30 + sum(t.date() == today for t in recent)
                    times = labels[period] = recent[-count-1:]
                    assert len(times) == count + (period != 'd1')
                    expected = [10.] * count
                    if period == 'm1':
                        # 本地重叠行刻意设为不同价格。只允许在远端缺行时取本地。
                        old = [s for s in times if s.date() < today]
                        path = here/'archive/min1/SSE/510300.dsb'
                        path.parent.mkdir(parents=True)
                        assert WtDataHelper().store_bars(str(path), local(old, 20), len(old), period)
                        files[path] = path.read_bytes()
                        holes.add((period, old[-1]))
                        expected[len(old)-2] = 20
                        current = [s for s in times if s.date() == today]
                        if current:
                            path = here/'market/rt/min1/SSE/510300.dmb'
                            path.parent.mkdir(parents=True)
                            rows = local(current[-10:], 30)
                            files[path] = pack('<8sHHIII', b'&^%$#@!', 1, 3, len(rows), len(rows),
                                               day_number(today)) + bytes(rows)
                            path.write_bytes(files[path])
                            holes.add((period, current[-1]))
                            expected[-1] = 30
                    if period == 'm5':
                        holes.add((period, times[2]))
                        # 前一根富余历史不能顶替缺口，失败后同一窗口可以重新建缓存。
                        assert ctx.stra_get_bars(CODE, period, count) is None
                        holes.remove((period, times[2]))
                        holes.add((period, times[3]))
                        assert ctx.stra_get_bars(CODE, period, count) is None
                        holes.remove((period, times[3]))
                    result = ctx.stra_get_bars(CODE, period, count)
                    fmt = '%Y%m%d' if period == 'd1' else '%Y%m%d%H%M'
                    assert list(result.bartimes) == [int(t.strftime(fmt)) for t in times[-count:]]
                    assert list(result.closes) == expected
                    assert list(ctx.stra_get_bars(CODE, period, count).closes) == expected
                    if period == 'd1':
                        for suffix, basis in (('-', 2), ('+', 1)):
                            adjusted = ctx.stra_get_bars(CODE+suffix, period, count)
                            assert list(adjusted.closes) == [10*(2 if t.date() >= previous else 1)/basis
                                                             for t in times[-count:]]
                            assert list(adjusted.volumes) == [50]*count
                    print(period, count, 'bars, local rows', expected.count(20), expected.count(30), flush=True)
                assert requests == [(p,t) for p in ('m1','m5','m5','m5','d1') for t in (b'',b'next')], requests
                assert all(path.read_bytes() == data for path, data in files.items())
            except Exception:
                print_exc()
                os._exit(1)
            os._exit(0)

    source = HistorySource(SimpleNamespace(history=SimpleNamespace(QueryBars=query), timeout=1))
    loader = QmtHistoryLoader(source, as_of=lambda: datetime.now(SHANGHAI), calendar=calendar)
    prepare_live_history(engine, config, calendar, directory)
    # 引擎提交配置前可替换 Loader。旧 Reader 的进程全局注册不允许第二次注册。
    engine.set_extended_data_loader(QmtHistoryLoader(None, as_of=None))
    engine.set_extended_data_loader(BaseExtDataLoader())
    engine.set_extended_data_loader(loader)
    assert config['data']['store']['module'] == 'WtDataStorage'
    assert not {'range_loader', 'calendar_first', 'calendar_last'}.intersection(config['data']['store'])
    assert json.loads(Path(config['basefiles']['holiday']).read_bytes()) == {'CHINA': [holiday.strftime('%Y%m%d')]}
    assert engine.get_extended_data_loader() is loader
    (here/'wt.json').write_text(json.dumps(config))
    engine.init(str(base), str(here/'wt.json'))
    engine.commitConfig()
    for other in (BaseExtDataLoader(), QmtHistoryLoader(None, as_of=None)):
        try:
            engine.set_extended_data_loader(other)
        except RuntimeError:
            assert engine.get_extended_data_loader() is loader
        else:
            raise AssertionError('Reader 初始化后不应替换区间 Loader')
    # 直接经旧 C 入口清空回调也不能让已启用的 Reader 静默退回本地。
    legacy = engine.__wrapper__.api.register_ext_data_loader
    legacy(*(callback() for callback in legacy.argtypes))
    gc.collect()
    engine.add_cta_strategy(Probe('range_probe'))
    engine.run(False)
    raise RuntimeError('WT 未调用策略初始化')


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--reader-dir', type=Path, default=ROOT/'build/wt-native/runtime')
    parser.add_argument('--worker', action='store_true', help=SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        worker(args.reader_dir)
    else:
        with TemporaryDirectory() as tmp:
            subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--reader-dir',
                            str(args.reader_dir.resolve()), '--worker'], cwd=tmp, check=True, timeout=60)
        print('PASS 原生区间 Reader、分页、缺口重试、按标签回退与复权')
