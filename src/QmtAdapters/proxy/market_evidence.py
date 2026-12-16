"""核对一个证券的资料、快照、订阅基线和主动退订。每项保存其实际状态。"""
import argparse
import json
from pathlib import Path
import sys
import uuid

import grpc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pair', required=True, type=Path)
    parser.add_argument('--code', required=True)
    parser.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    sys.path.insert(0,str(args.pair.resolve()/'sdk'))
    from qmt.proxy.v1 import common_pb2, market_pb2 as m
    from sdk.python_client import Client

    client = Client(args.pair/'client.json')
    instrument = common_pb2.Instrument(stock_code=args.code)
    sub = m.Subscription(client_id=client.identity,subscription_id=str(uuid.uuid4()),revision=1)
    results = {}
    def record(name, verify):
        try:
            results[name] = dict(status='ok', **verify())
        except grpc.RpcError as exc:
            results[name] = dict(status=exc.code().name)
        except ValueError as exc:
            results[name] = dict(status='invalid', reason=str(exc))

    def reference():
        item = client.reference.GetInstrument(instrument,timeout=client.timeout)
        if item.instrument != instrument:
            raise ValueError('different instrument')
        return dict(stock_code=item.instrument.stock_code,name=item.name,price_tick=item.price_tick)

    def snapshot(response):
        if [tick.instrument.stock_code for tick in response.ticks] != [args.code] or response.unavailable:
            raise ValueError('QMT returned no snapshot for requested instrument')
        tick = response.ticks[0]
        return dict(time_ms=tick.time_ms,last=tick.last,volume=tick.volume)

    def baseline():
        saved = client.market.SetSubscription(m.SetSubscriptionRequest(subscription=sub,instruments=[instrument]),
                                              timeout=client.timeout)
        if saved != sub:
            raise ValueError('subscription handle changed')
        stream = client.market.WatchTicks(m.WatchTicksRequest(subscription=sub),timeout=client.timeout)
        try:
            batch = next(stream).batch
            if not batch.snapshot_complete or batch.kind != m.QUOTE_BATCH_KIND_SNAPSHOT:
                raise ValueError('missing snapshot baseline')
            return snapshot(batch)
        finally:
            stream.cancel()

    def close():
        client.market.CloseSubscription(sub,timeout=client.timeout)
        return {}

    try:
        record('instrument',reference)
        record('snapshot',lambda:snapshot(client.market.GetSnapshot(m.GetSnapshotRequest(instruments=[instrument]),
                                                                    timeout=client.timeout)))
        record('subscription_baseline',baseline)
    finally:
        record('close_subscription',close)
        client.close()
    with args.out.open('x',encoding='utf-8') as stream:
        json.dump(results,stream,indent=2,ensure_ascii=False)
    print(json.dumps(results,ensure_ascii=True))
    return int(any(item['status'] != 'ok' for item in results.values()))
