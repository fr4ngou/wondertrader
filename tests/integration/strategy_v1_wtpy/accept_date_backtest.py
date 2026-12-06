"""在本机临时 mTLS mock 上验收生产日期入口、原生回测撮合、资金和归档。

用已安装 Proxy 依赖及生成的 SDK 的解释器运行本文件；--wt-python 与 --built-porter
必须架构相同，wtpy 包装路径和原生依赖沿回测手册配置。--output 应为新的测试目录。
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, datetime, time, timedelta
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import grpc
from proxy.identity import credentials
from proxy.services import Services, SH
from qmt.proxy.v1 import history_pb2_grpc, reference_pb2_grpc


ROOT = Path(__file__).resolve().parents[3]
DEMO = ROOT / 'strategies' / 'strategy_v1_wtpy'
SYMBOLS = {'510300.SH', '510050.SH', '510500.SH', '512100.SH', '588000.SH',
           '588030.SH', '159780.SZ', '515080.SH'}
START = date(2024, 9, 9)
END = date(2024, 9, 13)


def trading_days(start, end):
    while start <= end:
        if start.weekday() < 5 and start != date(2024, 1, 1):
            yield start
        start += timedelta(days=1)


class MockHistory:
    """只发布合成行情，510500 在首个回放日出现价格及成交量信号。"""
    def __init__(self):
        self.queries = set()
        self.change_last_bar = False

    def call(self, operation, args, deadline):
        if operation == 'GetTradingDays':
            first, last = (datetime.strptime(str(args[k]), '%Y%m%d').date() for k in ('first_day', 'last_day'))
            return {'days': [int(day.strftime('%Y%m%d')) for day in trading_days(first, last)]}
        if operation == 'QueryAdjustmentFactors':
            return []
        if operation != 'QueryBars' or args['period'] != '1d' or args['code'] not in SYMBOLS:
            raise ValueError('mock 仅接受八 ETF 日线读取')
        adjustment = args['adjustment']
        if adjustment not in ('none', 'front_ratio'):
            raise ValueError('mock 只实现未复权和等比前复权')
        self.queries.add((args['code'], adjustment))
        lo = datetime.fromtimestamp(args['start_ms'] / 1000, SH).date()
        hi = datetime.fromtimestamp((args['end_ms'] - 1) / 1000, SH).date()
        rows = []
        for day in trading_days(lo, hi):
            stamp = int(datetime.combine(day, time.min, SH).timestamp()) * 1000
            if not args['start_ms'] <= stamp < args['end_ms']:
                continue
            price, volume = 10., 100000
            if args['code'] == '510500.SH' and day >= START:
                price = 9.
                if day == START:
                    volume *= 5
                if self.change_last_bar and day == END:
                    price = 7.
            # 在预热区间内引入除权，用真实读取两套日线覆盖复权路径。
            ratio = .5 if adjustment == 'front_ratio' and day < date(2024, 2, 1) else 1.
            rows.append(dict(start_ms=stamp, trading_day=int(day.strftime('%Y%m%d')), volume=volume,
                             open=price*ratio, high=(price+.1)*ratio, low=(price-.1)*ratio,
                             close=price*ratio, amount=price*volume))
        return rows


def csv_rows(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def check_run(out, archives):
    report, = archives.glob('*/wtpy-completed.json')
    metadata = json.loads(report.read_bytes())
    native = out / 'outputs_bt' / metadata['strategy_name']
    for table in ('funds.csv', 'trades.csv'):
        original = (native / table).read_bytes()
        if (original != (report.parent / table).read_bytes()
                or hashlib.sha256(original).hexdigest() != metadata['files'][table]['sha256']):
            raise AssertionError(f'{table} 与原生结果不同')
    funds = csv_rows(native / 'funds.csv')
    days = [int(d.strftime('%Y%m%d')) for d in trading_days(START, END)]
    if [int(row['date']) for row in funds] != days:
        raise AssertionError(f'WT 资金日期未覆盖请求的交易日：{funds}')
    trades = csv_rows(native / 'trades.csv')
    if not any(row['code'].endswith('510500') and row['action'] == 'OPEN' and float(row['qty']) > 0 for row in trades):
        raise AssertionError(f'未收到 510500 合成信号的原生模拟成交：{trades}')
    decisions = json.loads((report.parent / 'decisions.json').read_bytes())
    if [d['trading_date'] for d in decisions] != days:
        raise AssertionError('决策日期与回放窗口不同')
    return decisions, funds, trades


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wt-python', required=True, type=Path)
    parser.add_argument('--built-porter', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--site', type=Path, help='Windows 上与 Porter 匹配的 wtpy 包父目录')
    parser.add_argument('--dll-dir', action='append', default=[], type=Path, help='Windows 原生依赖目录')
    args = parser.parse_args()
    if sys.platform != 'win32' and (args.site or args.dll_dir):
        parser.error('--site 和 --dll-dir 仅用于 Windows')
    wt = [args.wt_python.absolute(), '-B']
    if sys.platform == 'win32':
        wt += [ROOT/'src/QmtAdapters/wtpy_windows.py', '--porter', args.built_porter.resolve()]
        if args.site:
            wt += ['--site', args.site.resolve()]
        for folder in args.dll_dir:
            wt += ['--dll-dir', folder.resolve()]
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    source = MockHistory()
    with TemporaryDirectory() as temporary, ThreadPoolExecutor() as pool:
        path = Path(temporary)
        files = {}
        client_id = str(uuid4())
        fingerprint = credentials(files.__setitem__, client_id)
        for name in ('ca.pem', 'client.key', 'client.pem'):
            (path / name).write_bytes(files[name])
        service = Services(source, dict(source_id='synthetic', workers=1, page_size=32, max_page_tokens=64,
                                        page_ttl_seconds=300, rpc_timeout_seconds=30,
                                        clients={fingerprint: {'client_id': client_id}}))
        server = grpc.server(pool)
        history_pb2_grpc.add_HistoryServiceServicer_to_server(service, server)
        reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server(service, server)
        tls = grpc.ssl_server_credentials([(files['server.key'], files['server.pem'])], files['ca.pem'],
                                          require_client_auth=True)
        port = server.add_secure_port('127.0.0.1:0', tls)
        proxy = dict(endpoint=f'127.0.0.1:{port}', ca_file=str(path/'ca.pem'),
                     cert_file=str(path/'client.pem'), key_file=str(path/'client.key'), timeout_ms=30000)
        loader = path / 'loader.json'
        loader.write_text(json.dumps(dict(source='qmt_proxy', proxy=proxy)), encoding='utf-8')
        results = []
        server.start()
        try:
            for label in ('original', 'changed-last-close'):
                source.queries.clear()
                source.change_last_bar = label != 'original'
                out, archives = root / label, root / (label+'-archives')
                subprocess.run([*wt, DEMO/'run_date_backtest.py',
                                '--base-dir', DEMO/'example', '--loader', loader, '--built-porter',
                                args.built_porter.resolve(), '--log', ROOT/'dist/WtBtRunner/logcfgbt.yaml',
                                '--start', START.isoformat(), '--end', END.isoformat(),
                                '--initial-capital-cny', '100000', '--fee-reserve-cny', '5',
                                '--budget-fraction', '0.8', '--history-origin', 'unspecified',
                                '--output', out, '--archive-root', archives], check=True)
                expected = {(s, a) for s in SYMBOLS for a in ('none', 'front_ratio')}
                if source.queries != expected:
                    raise AssertionError(f'缺少原生历史请求：{expected - source.queries}')
                results.append(check_run(out, archives))
        finally:
            server.stop(0).wait()
    (decisions, funds, trades), (changed_decisions, changed_funds, changed_trades) = results
    if decisions[:-1] != changed_decisions[:-1] or funds[:-1] != changed_funds[:-1]:
        raise AssertionError('末日行情改变了更早日期的决策或资金')
    last_day = END.strftime('%Y%m%d')
    if [row for row in trades if row['time'][:8] < last_day] != [row for row in changed_trades if row['time'][:8] < last_day]:
        raise AssertionError('末日行情改变了更早的成交')
    if funds[-1]['dynbalance'] == changed_funds[-1]['dynbalance']:
        raise AssertionError('末日价格变化没有反映在 WT 的持仓估值')
    print(f'PASS 原生回测两次，交易日 {len(funds)}，模拟成交 {len(trades)}，归档位于 {root}')


if __name__ == '__main__':
    main()
