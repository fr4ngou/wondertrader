"""独立订阅只读回报流，仅显示心跳时间及业务帧数。"""
import argparse
from pathlib import Path
import sys

import grpc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pair', required=True, type=Path)
    parser.add_argument('--client-config', type=Path, help='实际使用的客户端连接 JSON，默认读取配对中的 client.json')
    parser.add_argument('--binding', required=True)
    args = parser.parse_args()
    pair = args.pair.resolve(strict=True)
    sys.path[:0] = [str(pair / 'sdk'), str(Path(__file__).resolve().parents[1])]
    from qmt.proxy.v1 import reports_pb2 as reports
    from sdk.python_client import Client

    client = Client(args.client_config or pair / 'client.json')
    request = reports.WatchTradeReportsRequest(binding_id=args.binding, initial=reports.REPLAY_START_EARLIEST_RETAINED)
    events = 0
    heartbeats = 0
    try:
        stream = client.reports.WatchTradeReports(request, timeout=client.timeout)
        try:
            for frame in stream:
                if frame.HasField('heartbeat'):
                    heartbeats += 1
                    print(f'heartbeat {heartbeats}  proxy_time_ms={frame.heartbeat.proxy_time_ms}  events={events}',
                          flush=True)
                    if heartbeats == 3:
                        return 0
                elif frame.HasField('event'):
                    events += 1
        finally:
            stream.cancel()
    except grpc.RpcError as error:
        print(f'WatchTradeReports: {error.code().name}', file=sys.stderr)
    finally:
        client.close()
    return 1


if __name__ == '__main__':
    sys.exit(main())
