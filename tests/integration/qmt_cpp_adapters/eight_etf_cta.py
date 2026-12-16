"""生成合成 WT 日线归档，运行八 ETF 的原生 wtpy CTA 命令行回测。"""
import csv
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta, timezone
import json
import logging
from math import isclose
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import plugin_rpc  # noqa: F401 生成共享 mock 使用的临时 gRPC 存根。
from qmt.proxy.v1 import history_pb2 as pb, history_pb2_grpc, reference_pb2 as ref, reference_pb2_grpc

ROOT = Path(__file__).resolve().parents[3]

START, END = date(2024, 9, 9), date(2024, 9, 13)
SH = timezone(timedelta(hours=8))
CODES = {'510300.SH', '510050.SH', '510500.SH', '512100.SH', '588000.SH', '588030.SH', '159780.SZ', '515080.SH'}


def calendar(first, last):
    for offset in range((last-first).days+1):
        day = first + timedelta(days=offset)
        if day.weekday() < 5 and day != date(2024, 1, 1):
            yield day


class Market(history_pb2_grpc.HistoryServiceServicer, reference_pb2_grpc.ReferenceDataServiceServicer):
    def __init__(self):
        self.queries = set()
        self.exchanges = set()
        self.omit = None

    def GetTradingDays(self, request, context):
        self.exchanges.add(request.exchange)
        first, last = [datetime.strptime(str(n), '%Y%m%d').date() for n in (request.first_day, request.last_day)]
        return ref.TradingDays(days=[int(d.strftime('%Y%m%d')) for d in calendar(first,last)])

    def QueryBars(self, request, context):
        symbol = request.query.instrument.stock_code
        adjustment = request.adjustment
        assert symbol in CODES and adjustment in (pb.ADJUSTMENT_RAW, pb.ADJUSTMENT_FORWARD_RATIO)
        assert request.period == pb.BAR_PERIOD_DAY
        self.queries.add((symbol, adjustment))
        bounds = request.query.range
        page = pb.BarPage()
        page.info.source_version = 'mock-etf'
        page.info.scanned.CopyFrom(bounds)
        first, last = [datetime.fromtimestamp(n/1000, SH).date() for n in (bounds.start_ms, bounds.end_ms-1)]
        for day in calendar(first, last):
            stamp = int(datetime.combine(day, time.min, SH).timestamp()*1000)
            if not bounds.start_ms <= stamp < bounds.end_ms or day == self.omit:
                continue
            price = 9. if symbol == '510500.SH' and day >= START else 10.
            volume = 500000 if symbol == '510500.SH' and day == START else 100000
            ratio = .5 if adjustment == pb.ADJUSTMENT_FORWARD_RATIO and day < date(2024, 2, 1) else 1.
            page.bars.add(time=stamp // 1000, open=price*ratio,
                          high=(price+.1)*ratio, low=(price-.1)*ratio, close=price*ratio,
                          volume=volume, amount=price*volume)
        return page


def rows(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def native_log(helper):
    # Windows 版 WtDtHelper 可能以 GBK 输出中文，wtpy 默认只接受 UTF-8。
    if sys.platform != 'win32' or not hasattr(helper, 'cb_dthelper_log'):
        return nullcontext()

    def log(message):
        try:
            text = message.decode('utf8')
        except UnicodeDecodeError:
            text = message.decode('gb18030', errors='replace')
        logging.info('%s', text)

    return patch.object(helper, 'cb_dthelper_log', type(helper.cb_dthelper_log)(log))


def write_history(helper, bar_type, market, storage, instruments, first, last):
    lo = int(datetime.combine(first, time.min, SH).timestamp()) * 1000
    hi = int(datetime.combine(last + timedelta(days=1), time.min, SH).timestamp()) * 1000
    for code in instruments:
        exchange, _, symbol = code.split('.')
        vendor = f"{symbol}.{'SH' if exchange == 'SSE' else 'SZ'}"
        request = pb.QueryBarsRequest(period=pb.BAR_PERIOD_DAY, adjustment=pb.ADJUSTMENT_RAW,
            query=dict(instrument=dict(stock_code=vendor), range=dict(start_ms=lo, end_ms=hi)))
        page = market.QueryBars(request, None)
        bars = (bar_type * len(page.bars))()
        for target, row in zip(bars, page.bars):
            target.date = int(datetime.fromtimestamp(row.time, SH).strftime('%Y%m%d'))
            target.open, target.high, target.low, target.close = row.open, row.high, row.low, row.close
            target.vol, target.money = row.volume, row.amount
        path = storage/'history/his/day'/exchange/(symbol+'.dsb')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        with native_log(helper):
            if not helper.store_bars(str(path), bars, len(bars), 'd'):
                raise RuntimeError(f'未写入合成日线 {code}')


def write_market_config(root, first, last, instruments, porter_hashes, *, config_version=1):
    from history.factors import PROOF, SNAPSHOT, wt_rows
    from proxy.exchange_calendar import calendar_version

    start, end = [int(day.strftime('%Y%m%d')) for day in (first, last)]
    sessions = set(calendar(first, last))
    closures = [int(day.strftime('%Y%m%d')) for offset in range((last-first).days+1)
                if (day := first + timedelta(days=offset)).weekday() < 5 and day not in sessions]
    doc = dict(source='mock', calendar_coverage=dict(SH=[start, end], SZ=[start, end]),
               calendar_weekday_closures=dict(SH=closures, SZ=closures))
    calendar_file = root/'calendar.json'
    calendar_file.write_text(json.dumps(dict(doc, version=calendar_version(doc))))
    storage = root/'market-data'
    factors = storage/'factors'
    factors.mkdir(parents=True)
    records = {code: dict(through=end, events=[[20240201, 2.]]) for code in instruments}
    (factors/SNAPSHOT).write_text(json.dumps(dict(schema=1, source_id='mock-etf', records=records)))
    benchmark = 'SSE.ETF.510300'
    (factors/PROOF).write_text(json.dumps(dict(schema=1, source_id='mock-etf', code=benchmark, through=end,
                                            factors=wt_rows(records[benchmark], end), porters=porter_hashes)))
    config = root/'market-data.json'
    config.write_text(json.dumps(dict(version=config_version, storage_root=str(storage), calendar_file=str(calendar_file))))
    return config, storage


def main():
    import wtpy
    from wtpy.wrapper import WtDataHelper
    from wtpy_native_history import porters

    sys.path.insert(0, str(ROOT/'src/QmtAdapters'))
    hashes = {purpose: porters(mode, Path(wtpy.__file__).parent)['sha256']
              for purpose, mode in (('online', 'live'), ('backtest', 'backtest'))}
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        market, helper = Market(), WtDataHelper()
        first = date(2024, 1, 1)
        spec = json.loads((ROOT/'strategies/strategy_v1_wtpy/strategy.json').read_bytes())
        config, storage = write_market_config(root, first, END, spec['instruments'], hashes)
        write_history(helper, wtpy.WTSBarStruct, market, storage, spec['instruments'], first, END)
        cmd = [sys.executable, '-B', str(ROOT/'strategies/strategy_v1_wtpy/runBT.py'),
               '--start', START.isoformat(), '--end', END.isoformat(), '--market-data-config', str(config)]
        settings = dict(strategy=spec['id'], entry='runBT.py', instruments=spec['instruments'],
                        benchmarks=spec['benchmarks'], parameters={k:f['default'] for k,f in spec['parameters'].items()})
        settings['parameters']['capital'] = 500000
        (root/'settings.json').write_text(json.dumps(settings))
        cmd.extend(['--settings', str(root/'settings.json')])
        env = dict(os.environ, PYTHONIOENCODING='utf-8', GUANHENG_BACKTEST_ARCHIVE_ROOT=str(root/'backtests'))
        env.pop('GUANHENG_BACKTEST_JOB_RECEIPT', None)
        subprocess.run(cmd, check=True, env=env)
        strategy_runs = root/'backtests/resonance_v1'
        output, = strategy_runs.iterdir()
        summary = json.loads((output/'result.json').read_bytes())
        assert json.loads((output/'run-settings.json').read_bytes()) == settings
        assert summary['initial_capital_cny'] == '500000' and summary['source'] == 'wt_local'
        assert summary['strategy_version'] == '1.2.2' and summary['evaluated_days'] == 5
        assert not (output/'resonance_v1').exists()
        funds, trades = rows(output/'funds.csv'), rows(output/'trades.csv')
        decisions = json.loads((output/'decisions.json').read_bytes())
        assert [int(r['date']) for r in funds] == [r['trading_date'] for r in decisions]
        assert len(trades) == 1
        trade = trades[0]
        assert (trade['code'], trade['time'], trade['action'], float(trade['price']), int(trade['qty']),
                float(trade['fee'])) == ('SSE.ETF.510500', '202409101500', 'OPEN', 9., 11100, 29.97)
        assert [float(r['dynbalance']) for r in funds] == [0.] + [-29.97]*4
        for decision in decisions:
            weights = decision['result']['targets']
            assert set(weights) == CODES
            # Check the signal within 0.1 bp of portfolio weight. Execution is checked exactly above.
            assert isclose(weights['510500.SH'], .20005332980598162, rel_tol=0, abs_tol=1e-5), weights
            assert all(weights[code] == 0 for code in CODES - {'510500.SH'}), weights
        market.omit = date(2024, 9, 2)
        write_history(helper, wtpy.WTSBarStruct, market, storage, ['SSE.ETF.510500'], first, END)
        bad = subprocess.run(cmd, capture_output=True, env=env)
        assert bad.returncode and '已闭合的完整日线窗口' in bad.stderr.decode('utf8', 'replace'), bad.stderr
        failed, = set(strategy_runs.iterdir()) - {output}
        assert (failed/'.wtpy-running').is_file() and not (failed/'result.json').exists()
        assert not (output/'.wtpy-running').exists() and (output/'result.json').is_file()
    print('PASS 八 ETF CTA：本地日历、原价与前复权、五日资金与目标、一笔成交、预热缺日拒收')


if __name__ == '__main__':
    main()
