"""通过全推网关复核当日证券清单，不改动采集配置、订阅及已生成的清单。"""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('client', type=Path, help='全推只读 client.json')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / p) for p in ('apps/guanheng_manager', 'src/QmtAdapters', 'build/qmt-stubs')]
    from guanheng_manager.instrument_scope import catalogue
    from qmt.proxy.v1.reference_pb2 import ListInstrumentsRequest, RuntimeInfoRequest
    from sdk.python_client import Client

    with closing(Client(args.client)) as client:
        info = client.reference.GetRuntimeInfo(RuntimeInfoRequest(), timeout=5)
        if info.role != 'collection' or not info.agent_ready:
            parser.error('需要已握手的全推只读网关')
        day = int(datetime.fromtimestamp(info.server_time_ms / 1000, timezone(timedelta(hours=8))).strftime('%Y%m%d'))
        details = {}

        class Pages:
            def ListInstruments(self, request, timeout):
                page = client.reference.ListInstruments(request, timeout=timeout)
                for row in page.instruments:
                    details[row.instrument.stock_code] = (row.listing_day, row.delisting_day)
                return page

        contracts, version, skipped = catalogue(Pages(), ListInstrumentsRequest, day)
    print(day, version, 'total', len(details), 'excluded', len(skipped))
    for market, rows in contracts.items():
        print(market, dict(Counter(row['product'] for row in rows.values())))
    counts, examples = Counter(), {}
    for symbol, reason in skipped.items():
        first, last = details[symbol]
        key = reason, first if reason == 'before_listing' else last
        counts[key] += 1
        examples.setdefault(key, (symbol, first, last))
    for key, count in counts.most_common(12):
        print(*key, count, 'example', *examples[key])


if __name__ == '__main__':
    main()
