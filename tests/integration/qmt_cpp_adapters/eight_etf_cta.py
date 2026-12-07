"""通过双向 TLS 的 mock 历史接口，运行八 ETF 的原生 wtpy CTA 命令行回测。"""
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import grpc
from qmt.proxy.v1 import history_pb2 as pb, history_pb2_grpc, reference_pb2 as ref, reference_pb2_grpc

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT/'src/QmtAdapters'))
from proxy.identity import credentials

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
        assert request.period == pb.BAR_PERIOD_DAY and request.allow_download_if_missing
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
            page.bars.add(start_ms=stamp, trading_day=int(day.strftime('%Y%m%d')), open=price*ratio,
                          high=(price+.1)*ratio, low=(price-.1)*ratio, close=price*ratio,
                          volume=volume, amount=price*volume)
        return page


def rows(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def main():
    stubs = Path(pb.__file__).resolve().parents[3]
    market = Market()
    with TemporaryDirectory() as tmp, ThreadPoolExecutor() as pool:
        root = Path(tmp)
        keys = {}
        credentials(keys.__setitem__, str(uuid4()))
        for name in ('ca.pem','client.key','client.pem'):
            (root/name).write_bytes(keys[name])
        server = grpc.server(pool)
        history_pb2_grpc.add_HistoryServiceServicer_to_server(market,server)
        reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server(market,server)
        tls = grpc.ssl_server_credentials([(keys['server.key'],keys['server.pem'])],keys['ca.pem'],True)
        port = server.add_secure_port('127.0.0.1:0', tls)
        config = root/'client.json'
        config.write_text(json.dumps(dict(endpoint=f'127.0.0.1:{port}',timeout_ms=15000,
                          ca_file='ca.pem',key_file='client.key',cert_file='client.pem')))
        cmd = [sys.executable, '-B', str(ROOT/'strategies/strategy_v1_wtpy/runBT.py'),
               '--start', START.isoformat(), '--end', END.isoformat(), '--client', str(config),
               '--stubs', str(stubs)]
        spec = json.loads((ROOT/'strategies/strategy_v1_wtpy/strategy.json').read_bytes())
        settings = dict(strategy=spec['id'], entry='runBT.py', instruments=spec['instruments'],
                        benchmarks=spec['benchmarks'], parameters={k:f['default'] for k,f in spec['parameters'].items()})
        settings['parameters']['capital'] = 500000
        (root/'settings.json').write_text(json.dumps(settings))
        cmd.extend(['--settings', str(root/'settings.json')])
        env = dict(os.environ, PYTHONIOENCODING='utf-8', QMT_HISTORY_ALLOW_DOWNLOAD_IF_MISSING='true', GUANHENG_BACKTEST_ARCHIVE_ROOT=str(root/'backtests'))
        server.start()
        try:
            subprocess.run(cmd, check=True, env=env)
            strategy_runs = root/'backtests/resonance_v1'
            output, = strategy_runs.iterdir()
            assert market.queries == {(s, a) for s in CODES for a in (pb.ADJUSTMENT_RAW,pb.ADJUSTMENT_FORWARD_RATIO)}
            assert market.exchanges == {'SH','SZ'}
            summary = json.loads((output/'result.json').read_bytes())
            assert json.loads((output/'run-settings.json').read_bytes()) == settings
            assert summary['initial_capital_cny'] == '500000'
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
            assert all(r['result']['targets']['510500.SH'] == .20005332980598162 for r in decisions)
            market.omit = date(2024, 9, 2)
            bad = subprocess.run(cmd, capture_output=True, env=env)
            assert bad.returncode and '日线缺少交易日' in bad.stderr.decode('utf8', 'replace'), bad.stderr
            failed, = set(strategy_runs.iterdir()) - {output}
            assert (failed/'.wtpy-running').is_file() and not (failed/'result.json').exists()
            assert not (output/'.wtpy-running').exists() and (output/'result.json').is_file()
        finally:
            server.stop(0).wait()
    print('PASS 八 ETF CTA：双市场日历、16 组日线、五日资金与目标、一笔成交、预热缺日拒收')


if __name__ == '__main__':
    main()
