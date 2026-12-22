"""原生 CTA、HFT 读取本地历史、复权因子和非沪深证券。不注册行情 Loader。"""
from argparse import ArgumentParser, SUPPRESS
from datetime import datetime, time, timedelta
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from traceback import print_exc

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
CODE = 'SSE.ETF.510300'
ALT = 'SSE.ETF.510050'
MORE = 'SSE.ETF.510500'
FINAL = 'SSE.ETF.515080'
RAW = 'SSE.ETF.588000'
OVERSEAS = 'HKEX.STK.00700'


def finish(status):
    sys.stdout.flush()
    sys.stderr.flush()
    if os.name == 'nt':
        # 异步运行的 WT 在 DLL detach 时可能阻塞。各场景都运行在独立子进程中。
        from _winapi import GetCurrentProcess, TerminateProcess
        TerminateProcess(GetCurrentProcess(), status)
    os._exit(status)


def worker(directory):
    sys.path[:0] = [str(HERE), str(ROOT/'src/QmtAdapters')]
    from native_runtime import check_wheel
    check_wheel('WtPorter', 'WtDataStorage', 'WtDtHelper', runtime=directory)
    from wtpy import BaseCtaStrategy, BaseHftStrategy, EngineType, WTSBarStruct, WtEngine
    from wtpy.wrapper import WtDataHelper
    from history.bars import SHANGHAI, day_number
    from history.wtpy_loader import prepare_live_history
    from proxy.exchange_calendar import calendar_version

    here = Path.cwd()
    base = ROOT/'strategies/wtpy_demos/common'
    contracts = {}
    for instrument in (CODE, ALT, MORE, FINAL, RAW):
        exchange, product, code = instrument.split('.')
        contracts.setdefault(exchange, {})[code] = dict(code=code, exchg=exchange, product=product, name=code)
    (here/'contracts.json').write_text(json.dumps(contracts), encoding='ascii')
    shutil.copyfile(ROOT/'dist/WtRunnerCta/logcfg.yaml', 'logcfg.yaml')
    hft = args.engine == 'hft'
    engine = WtEngine(EngineType.ET_HFT if hft else EngineType.ET_CTA,
                      logCfg='logcfg.yaml', genDir=str(here/'generated'))
    today = datetime.now(SHANGHAI).date()
    first = today - timedelta(days=16)
    days = [first + timedelta(days=i) for i in range(17) if (first + timedelta(days=i)).weekday() < 5]
    holiday = max(d for d in days if d < today)
    days.remove(holiday)
    first = days[0]
    tomorrow = today + timedelta(days=1)
    calendar = dict(calendar_coverage={k: [day_number(first), day_number(tomorrow)] for k in ('SH','SZ')},
                    calendar_weekday_closures={k: [day_number(holiday)] for k in ('SH','SZ')})
    calendar['version'] = calendar_version(calendar)
    previous = max(d for d in days if d < today)
    factors = {code[4:]: [{'date': day_number(previous), 'factor': 2.0}] for code in (CODE, FINAL, RAW)}
    factors[ALT[4:]] = []
    factors[CODE[4:]].append({'date': day_number(tomorrow), 'factor': 4.0})
    past = [datetime.combine(d, time.min, SHANGHAI) for d in days if d < today][-4:]
    factors[RAW[4:]].insert(0, {'date': day_number(past[-2].date()), 'factor': 0.0})
    (here/'factors.json').write_text(json.dumps({'SSE': factors}))
    # 证券使用 SD0930，测试时段与交易终端独立。
    sessions = json.loads((ROOT/'dist/common/sessions.json').read_text(encoding='gbk'))
    sessions['PROBE'] = dict(name='probe', offset=0, sections=[{'from': 930, 'to': 2359}])
    Path('probe-session.json').write_text(json.dumps(sessions), encoding='ascii')
    config = dict(basefiles=dict(session=str(here/'probe-session.json'), commodity=str(base/'qmt_commodities.json'),
                                 contract=str(here/'contracts.json')),
                  data=dict(store=dict(path=str(here/'history'),
                                       adjfactor=str(here/'factors.json'))),
                  env=dict(name=args.engine, mode='product', product=dict(session='PROBE')),
                  parsers=[], traders=[], executers=[])
    config['data']['store']['adjust_flag'] = 3
    products = json.loads((base/'qmt_commodities.json').read_bytes())
    products['HKEX'] = {'STK': dict(products['SSE']['ETF'], exchg='HKEX', name='stock')}
    contracts['HKEX'] = {'00700': dict(code='00700', exchg='HKEX', product='STK', name='00700')}
    (here/'contracts.json').write_text(json.dumps(contracts), encoding='ascii')
    (here/'products.json').write_text(json.dumps(products), encoding='ascii')
    config['basefiles']['commodity'] = str(here/'products.json')
    files = {}
    last_close = datetime.combine(previous, time(15), SHANGHAI)

    def local(stamps, price):
        bars = (WTSBarStruct * len(stamps))()
        for row, stamp in zip(bars, stamps):
            row.date = day_number(stamp.date())
            row.time = (row.date - 19900000)*10000 + stamp.hour*100 + stamp.minute
            row.open = row.high = row.low = row.close = price
            row.vol, row.money = 100, price*100
        return bars

    class Probe(BaseHftStrategy if hft else BaseCtaStrategy):
        def on_init(self, ctx):
            try:
                def archive(period, stamps, code=CODE, *, zero_date=False):
                    directory = {'d1': 'day', 'm1': 'min1', 'm5': 'min5'}[period]
                    exchange, _, symbol = code.split('.')
                    path = here/'history/his'/directory/exchange/f"{symbol}.dsb"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    rows = local(stamps, 20)
                    if period == 'd1':
                        for bar in rows:
                            bar.time = 0
                        if zero_date:
                            rows[0].date = 0
                    assert WtDataHelper().store_bars(str(path), rows, len(rows), 'd' if period == 'd1' else period)
                    files[path] = path.read_bytes()

                def verify(result, period, stamps, prices):
                    if not stamps:
                        assert result is None
                        return
                    fmt = '%Y%m%d' if period == 'd1' else '%Y%m%d%H%M'
                    assert result is not None, period
                    assert list(result.bartimes) == [int(t.strftime(fmt)) for t in stamps], result.bartimes
                    assert list(result.closes) == prices, (period, list(result.closes), prices)

                old = [last_close - timedelta(minutes=i) for i in (2, 1, 0)]
                # 重复、倒序时间戳均拒绝整个文件，修正后同一进程重新加载。
                for code, bad in ((MORE, old + old[-1:]), (FINAL, old[::-1])):
                    archive('m1', bad, code)
                    assert ctx.stra_get_bars(code, 'm1', 4) is None
                    archive('m1', old, code)
                    verify(ctx.stra_get_bars(code, 'm1', 4), 'm1', old, [20.] * 3)
                # 旧前复权文件中除权前价格为 20，按当前基准应重算为 10。
                archive('d1', past[-2:])
                archive('d1', past[-2:-1], CODE + '-')
                verify(ctx.stra_get_bars(CODE + '-', 'd1', 2), 'd1', past[-2:], [10., 20.])
                # 无效因子对应的行不应挤掉更早的有效行。
                archive('d1', past, RAW)
                verify(ctx.stra_get_bars(RAW + '+', 'd1', 2), 'd1', past[-3::2], [20., 40.])
                # 日期为零而价格有效的坏行应单独剔除，保留其余有序日线。
                archive('d1', past, MORE, zero_date=True)
                verify(ctx.stra_get_bars(MORE, 'd1', 4), 'd1', past[1:], [20.] * 3)
                # 正式归档迟到时，同根数重试和扩窗都必须能读到新历史。
                for available, count in ((1, 3), (3, 3), (4, 4)):
                    archive('d1', past[-available:], ALT)
                    verify(ctx.stra_get_bars(ALT, 'd1', count), 'd1', past[-available:], [20.] * available)
                # 非沪深股票没有因子时保持 WT 原生因子 1 的处理。
                archive('m1', old, OVERSEAS)
                for suffix in ('+', '-'):
                    verify(ctx.stra_get_bars(OVERSEAS + suffix, 'm1', 3), 'm1', old, [20.] * 3)
                assert all(path.read_bytes() == data for path, data in files.items())
            except Exception:
                print_exc()
                finish(1)
            print(f'PASS {args.engine} local history and adjustment checks', flush=True)
            finish(0)
    prepare_live_history(engine, config, calendar, directory)
    assert config['data']['store']['module'] == 'WtDataStorage'
    assert not {'range_loader', 'calendar_first', 'calendar_last', 'loader_mode', 'raw_bar_role'}.intersection(config['data']['store'])
    assert json.loads(Path(config['basefiles']['holiday']).read_bytes()) == {'CHINA': [holiday.strftime('%Y%m%d')]}
    (here/'wt.json').write_text(json.dumps(config))
    engine.init(str(base), str(here/'wt.json'))
    engine.commitConfig()
    if hft:
        engine.add_hft_strategy(Probe('today_hft'), trader='')
    else:
        engine.add_cta_strategy(Probe('today_cta'))
    engine.run(False)
    raise RuntimeError('WT 未调用策略初始化')


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--reader-dir', type=Path, default=ROOT/'build/wt-native/runtime')
    parser.add_argument('--engine', choices=('cta', 'hft'), help='只运行一个引擎，默认两者都跑')
    parser.add_argument('--worker', action='store_true', help=SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        worker(args.reader_dir)
    for engine in ([args.engine] if args.engine else ['cta', 'hft']):
        with TemporaryDirectory() as tmp:
            subprocess.run([sys.executable, '-IB', str(Path(__file__).resolve()), '--reader-dir',
                            str(args.reader_dir.resolve()), '--worker', '--engine', engine],
                           cwd=tmp, check=True, timeout=60)
