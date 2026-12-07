"""逐项核验资金、持仓、当日委托及成交，只保存脱敏的观测统计。"""
import argparse
from datetime import date
import json
from pathlib import Path
import sys

import grpc


def collect(stub, binding, timeout):
    """接受只读 AccountQueryService；每页须属于同一次冻结观测。"""
    from qmt.proxy.v1 import accounts_pb2 as acct

    results = {}
    for name, field in (('GetAccount', None), ('ListPositions', 'positions'),
                        ('ListOrders', 'orders'), ('ListFills', 'fills')):
        summary = dict(status='OK', complete=False, pages=0, records=0, trading_day=None)
        results[name] = summary
        first = None
        tokens = set()
        req = acct.AccountListRequest(binding_id=binding) if field else acct.AccountRequest(binding_id=binding)
        try:
            while True:
                reply = getattr(stub, name)(req, timeout=timeout)
                obs = reply.info.observation if field else reply.observation
                if obs.binding_id != binding or not obs.source_id or obs.observed_at_ms <= 0:
                    raise ValueError
                day = str(obs.trading_day)
                if len(day) != 8:
                    raise ValueError
                date(int(day[:4]), int(day[4:6]), int(day[6:]))
                if first is not None and obs != first:
                    raise ValueError
                first = obs
                count = len(getattr(reply, field)) if field else 1
                token = reply.info.next_page_token if field else b''
                if token and (token in tokens or count == 0):
                    raise ValueError
                summary['trading_day'] = obs.trading_day
                if not field:
                    # 旧配对生成的 stub 没有此字段；报告只公布币种依据，不输出金额或账号。
                    summary['currency_source'] = {1: 'qmt', 2: 'account_binding'}.get(
                        getattr(reply, 'currency_source', 0), 'unspecified')
                summary['records'] += count
                summary['pages'] += 1
                if not token:
                    summary['complete'] = True
                    break
                tokens.add(token)
                req.page_token = token
        except grpc.RpcError as exc:
            summary['status'] = exc.code().name
        except ValueError:
            summary['status'] = 'DATA_LOSS'
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pair', required=True, type=Path)
    parser.add_argument('--binding', required=True, help='配对中的 binding_id')
    parser.add_argument('--out', required=True, type=Path, help='新建的 JSON 文件')
    args = parser.parse_args()
    sys.path.insert(0, str(args.pair.resolve() / 'sdk'))
    from sdk.python_client import Client

    client = Client(args.pair / 'client.json')
    try:
        results = collect(client.accounts, args.binding, client.timeout)
    finally:
        client.close()
    report = json.dumps(results, indent=2)
    with args.out.open('x', encoding='utf-8') as output:
        output.write(report + '\n')
    print(report)
    return int(any(not item['complete'] for item in results.values()))
