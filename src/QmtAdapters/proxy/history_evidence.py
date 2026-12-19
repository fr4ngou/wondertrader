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
    req = pb.QueryBarsRequest(period=pb.BAR_PERIOD_DAY, adjustment=pb.ADJUSTMENT_RAW)
    req.query.instrument.stock_code = args.code
    req.query.range.start_ms, req.query.range.end_ms = start, end
    version = None
    seen = set()
    rows = []
    timeout = client['timeout_ms'] / 1000
    with grpc.secure_channel(client['endpoint'], credentials) as channel:
        stub = rpc.HistoryServiceStub(channel)
        calendar = reference_pb2_grpc.ReferenceDataServiceStub(channel).GetTradingDays(
            ref.TradingDaysRequest(exchange=args.code[-2:], first_day=int(args.first_day),
                                   last_day=int(args.last_day)), timeout=timeout)
        while True:
            page = stub.QueryBars(req, timeout=timeout)
            if not page.info.source_version or version and version != page.info.source_version:
                raise RuntimeError('历史来源版本变化')
            version = page.info.source_version
            for bar in page.bars:
                if not start <= bar.time * 1000 < end:
                    raise RuntimeError('日线时间超出查询区间')
                trading_day = int(datetime.fromtimestamp(bar.time, SHANGHAI).strftime('%Y%m%d'))
                if rows and rows[-1][0] >= trading_day:
                    raise RuntimeError('日线顺序或唯一性不成立')
                rows.append((trading_day, bar.open, bar.high, bar.low, bar.close, bar.volume, bar.amount))
            if not page.info.next_page_token:
                break
            if not page.bars or page.info.next_page_token in seen:
                raise RuntimeError('无效的历史分页令牌')
            seen.add(page.info.next_page_token)
            req.query.page_token = page.info.next_page_token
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
                  source_version=version, start_ms=start, end_ms=end)
    (args.out/'source.json').write_text(json.dumps(result,indent=2), encoding='utf-8')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
