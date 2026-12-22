"""独立走 mTLS QueryBars 读取 QMT 复核样本，并生成相同查询窗口的 WT 配置。"""
import argparse
import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys

import grpc

SHANGHAI = timezone(timedelta(hours=8))


def midnight(value):
    date = datetime.strptime(value, '%Y%m%d').replace(tzinfo=SHANGHAI)
    return int(date.timestamp()) * 1000


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pair', required=True, type=Path)
    parser.add_argument('--code', required=True)
    parser.add_argument('--first-day', required=True)
    parser.add_argument('--last-day', required=True)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r'[0-9]{6}\.(SH|SZ)', args.code):
        parser.error('--code requires a full QMT stock code')
    start = midnight(args.first_day)
    end = midnight(args.last_day) + 86400000
    if start >= end:
        parser.error('empty window')
    pair = args.pair.resolve(strict=True)
    sys.path.insert(0, str(pair / 'sdk'))
    from qmt.proxy.v1 import history_pb2 as pb, history_pb2_grpc as rpc
    from qmt.proxy.v1 import reference_pb2 as ref, reference_pb2_grpc
    client = json.loads((pair / 'client.json').read_bytes())
    credentials = grpc.ssl_channel_credentials(*(Path(client[key]).read_bytes() for key in ('ca_file','key_file','cert_file')))
    from history.bars import history_budget, single_bar_chunks
    rows = []
    timeout = client['timeout_ms'] / 1000
    with grpc.secure_channel(client['endpoint'], credentials) as channel:
        stub = rpc.HistoryServiceStub(channel)
        calendar = reference_pb2_grpc.ReferenceDataServiceStub(channel).GetTradingDays(
            ref.TradingDaysRequest(exchange=args.code[-2:], first_day=int(args.first_day),
                                   last_day=int(args.last_day)), timeout=timeout)
        for lo, hi, bars, cutoff in single_bar_chunks(
                stub, pb, args.code, pb.BAR_PERIOD_DAY, pb.ADJUSTMENT_RAW, start, end, end, history_budget(timeout)):
            for bar in bars:
                if not lo <= bar.time * 1000 < hi or bar.time * 1000 + 15 * 3600000 > cutoff:
                    raise RuntimeError('日线时间超出查询区间')
                trading_day = int(datetime.fromtimestamp(bar.time, SHANGHAI).strftime('%Y%m%d'))
                if rows and rows[-1][0] >= trading_day:
                    raise RuntimeError('日线顺序或唯一性不成立')
                rows.append((trading_day, bar.open, bar.high, bar.low, bar.close, bar.volume, bar.amount))
    if not rows or [row[0] for row in rows] != list(calendar.days):
        raise RuntimeError('没有完整的 QMT 日线对照数据')
    args.out.mkdir(parents=True, exist_ok=False)
    wt_code = {'SH':'SSE','SZ':'SZSE'}[args.code[-2:]] + '.ETF.' + args.code[:6]
    loader = dict(source='qmt_proxy', window_start_ms=start, window_end_ms=end, symbols=[wt_code], proxy=client)
    (args.out/'loader.json').write_text(json.dumps(loader,indent=2), encoding='utf-8')
    with (args.out/'source-bars.csv').open('x', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(('date','open','high','low','close','volume','amount'))
        writer.writerows(rows)
    result = dict(stock_code=args.code, rows=len(rows), first_day=rows[0][0],last_day=rows[-1][0],
                  start_ms=start, end_ms=end)
    (args.out/'source.json').write_text(json.dumps(result,indent=2), encoding='utf-8')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
