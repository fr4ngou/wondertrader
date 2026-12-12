"""从已配对的 QMT Proxy 轮询四类账户事实，并原子发布给观衡。"""
import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from threading import Event, Thread
from time import monotonic, time_ns
from uuid import uuid4

INTERVAL_SECONDS = 15
ROUND_SECONDS = 10
MAX_ROWS = 4096  # 与观衡账户表的单组记录上限一致。
SHANGHAI = timezone(timedelta(hours=8))

QUERIES = (
    ('account', 'GetAccount', None),
    ('position', 'ListPositions', 'positions'),
    ('order', 'ListOrders', 'orders'),
    ('deal', 'ListFills', 'fills'),
)


def decimal_value(value):
    """定点人民币文本沿用源精度，浏览器按金额表格统一格式化。"""
    if not re.fullmatch(r'-?[0-9]{1,16}(?:\.[0-9]{1,18})?', value) or abs(Decimal(value)) > 2**53-1:
        raise ValueError('invalid amount')
    return value


def optional(message, name, convert=lambda value: value):
    return convert(getattr(message, name)) if message.HasField(name) else None


def timestamp_fields(row, name):
    value = optional(row, name, lambda ms: datetime.fromtimestamp(ms/1000, SHANGHAI))
    return {'date': value.date().isoformat(), 'time': value.strftime('%H:%M:%S')} if value else {}


def project_row(kind, row):
    """归一化证券身份与现有表格字段，源缺省值保持空。"""
    if kind == 'account':
        fields = {key: optional(row, field, decimal_value) for key, field in
                  [('total_asset', 'total_assets'), ('available', 'available_cash'),
                   ('frozen_cash', 'frozen_cash'), ('market_value', 'market_value')]}
        if fields['total_asset'] is None and fields['available'] is None:
            raise ValueError('account amounts unavailable')
        return {'identity': {}, 'fields': fields}
    match = re.fullmatch(r'([0-9]{6})\.(SH|SZ)', row.instrument.stock_code)
    if match is None:
        raise ValueError('invalid instrument')
    identity = dict(zip(('m_strInstrumentID', 'm_strExchangeID'), match.groups()))
    if kind == 'position':
        sellable = optional(row, 'sellable_quantity')
        if sellable is not None and sellable > row.quantity:
            raise ValueError('invalid sellable quantity')
        fields = dict(quantity=row.quantity, sellable=sellable, direction='多头',
                      yesterday=optional(row, 'yesterday_quantity'), frozen=optional(row, 'frozen_quantity'))
    else:
        identity['m_strOrderSysID'] = row.broker_order_id
        side = {1: 48, 2: 49}.get(row.side)  # 沿用观衡账户投影的买卖方向码。
        if kind == 'order':
            fields = dict(side=side, quantity=row.ordered_quantity, filled=row.filled_quantity,
                          price=optional(row, 'limit_price', decimal_value), state=optional(row, 'source_order_status'),
                          **timestamp_fields(row, 'created_at_ms'))
        else:
            identity['m_strTradeID'] = row.execution_id
            fields = dict(side=side, quantity=row.quantity, price=decimal_value(row.price),
                          **timestamp_fields(row, 'executed_at_ms'))
    if any(not re.fullmatch(r'[!-~]{1,128}', value) for value in identity.values()):
        raise ValueError('invalid row identity')
    if any(type(value) is int and abs(value) > 2**53-1 for value in fields.values()):
        raise ValueError('quantity outside browser precision')
    return {'identity': identity, 'fields': fields}


def _collect_round(stub, messages, binding, source, timeout, rpc_error, *, paper_only=False):
    options = {'metadata': (('x-qmt-paper-only', '1'),)} if paper_only else {}
    """每个组独立验证；同时收集本轮成功观测到的路由环境与代际，用于剔除跨切换混合采样。"""
    groups = {}
    observed_routes = set()
    ok_count = 0
    transient_errors = 0
    deadline = monotonic() + ROUND_SECONDS
    for kind, method, field in QUERIES:
        try:
            request = (messages.AccountListRequest if field else messages.AccountRequest)(binding_id=binding)
            rows, observation, tokens = [], None, set()
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError
                reply = getattr(stub, method)(request, timeout=min(remaining, timeout), **options)
                observed = reply.info.observation if field else reply.observation
                if (observed.binding_id != binding or observed.source_id != source
                        or not 0 < observed.observed_at_ms <= time_ns()//1_000_000
                        or (observation is not None and observation != observed)):
                    raise ValueError('account observation mismatch')
                obs_env = getattr(observation, 'account_environment', '') if observation is not None else ''
                if not obs_env:
                    obs_env = getattr(observed, 'account_environment', '')
                if obs_env and obs_env not in ('simulation', 'live'):
                    raise ValueError('invalid account environment')
                obs_epoch = int(getattr(observed, 'route_epoch', 0) or 0)
                trading_day = str(observed.trading_day)
                if len(trading_day) != 8:
                    raise ValueError('invalid trading day')
                day = datetime.strptime(trading_day, '%Y%m%d').date().isoformat()
                observation = observed
                batch = getattr(reply, field) if field else (reply,)
                if len(rows) + len(batch) > MAX_ROWS:
                    raise ValueError('account table row limit')
                rows.extend(project_row(kind, row) for row in batch)
                token = reply.info.next_page_token if field else b''
                if not token:
                    break
                if not batch or token in tokens:
                    raise ValueError('invalid account page cursor')
                tokens.add(token)
                request.page_token = token
            groups[kind] = dict(received_ms=observation.observed_at_ms, trading_day=day, rows=rows)
            observed_routes.add((obs_env, obs_epoch))
            ok_count += 1
        except rpc_error as exc:
            code_name = exc.code().name
            groups[kind] = dict(error=code_name)
            if code_name in ('UNAVAILABLE', 'CANCELLED', 'ABORTED'):
                transient_errors += 1
        except (ValueError, TimeoutError, OverflowError, OSError):
            groups[kind] = dict(error='INVALID_OBSERVATION')
    return groups, observed_routes, ok_count, transient_errors


def collect(stub, messages, binding, source, timeout, rpc_error):
    """兼容仅需要分组结果的调用方。"""
    return _collect_round(stub, messages, binding, source, timeout, rpc_error)[0]


def publish(path, data):
    """写完并关闭临时文件后替换，读侧始终看到完整的一代文件。"""
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as output:
        pending = Path(output.name)
        try:
            json.dump(data, output, ensure_ascii=True, separators=(',', ':'))
            output.close()
            os.replace(pending, path)
        finally:
            output.close()
            pending.unlink(missing_ok=True)


def _load_metadata(args):
    if args.pair:
        pair = args.pair.resolve(strict=True)
        proxy = json.loads((pair/'proxy.json').read_bytes())
        profile = proxy['channel']['profile']
        binding = profile['trade_binding']
        account = profile['account_binding']
        if any(binding[key] != account[key] for key in ('account_id', 'account_environment')):
            raise ValueError('QMT 账户观察与交易配对的账户身份不一致')
        route_path = pair / '.manager' / 'trade_route.json'
        eff_env = binding['account_environment']
        transitioning = False
        if route_path.is_file():
            route_cfg = json.loads(route_path.read_bytes())
            transitioning = route_cfg.get('switch_state', 'committed') != 'committed'
            if route_cfg.get('mode') == 'local_paper':
                eff_env = 'simulation'
        elif 'paper_broker' in profile:
            eff_env = 'simulation'
        metadata = dict(binding_id=binding['binding_id'], source_id=proxy['source_id'],
                        account_environment=eff_env)
    else:
        metadata = json.loads(args.account_profile.read_bytes())
        transitioning = False
    if (set(metadata) != {'binding_id', 'source_id', 'account_environment'}
            or not all(isinstance(value, str) and value for value in metadata.values())
            or metadata['account_environment'] not in ('simulation', 'live')):
        raise ValueError('QMT account observer profile is invalid')
    return metadata, transitioning


def _paper_ready(control):
    try:
        route = json.loads((control / 'trade_route.json').read_bytes())
        process = json.loads((control / 'process.json').read_bytes())
        return (isinstance(route, dict) and isinstance(process, dict)
                and route.get('mode') == 'local_paper' and route.get('switch_state') == 'committed'
                and process.get('state') == 'ready' and process.get('trade_route') == 'local_paper')
    except (OSError, ValueError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('client', 'output'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--pair', type=Path, help='legacy local server pairing')
    parser.add_argument('--stubs', type=Path, help='generated public protocol modules')
    parser.add_argument('--account-profile', type=Path, help='read-only binding and source metadata')
    parser.add_argument('--local-paper', type=Path, help='only observe the local simulator in this control directory')
    parser.add_argument('--standalone', action='store_true', help='run until stopped by the service manager')
    parser.add_argument('--interval', type=float, default=INTERVAL_SECONDS, help=argparse.SUPPRESS)
    args = parser.parse_args()

    import grpc

    if args.pair:
        if args.stubs or args.account_profile:
            parser.error('--pair and remote observer settings are mutually exclusive')
        stubs = args.pair.resolve(strict=True)/'sdk'
    else:
        if not args.stubs or not args.account_profile:
            parser.error('--stubs and --account-profile are required for a remote observer')
        stubs = args.stubs.resolve(strict=True)
    metadata, _ = _load_metadata(args)
    interval_seconds = max(0.05, float(args.interval))
    sys.path.insert(0, str(stubs))
    from qmt.proxy.v1 import accounts_pb2, accounts_pb2_grpc

    path = args.client.resolve(strict=True)
    client = json.loads(path.read_bytes())
    credentials = grpc.ssl_channel_credentials(
        *((path.parent/client[key]).read_bytes() for key in ('ca_file', 'key_file', 'cert_file')))
    timeout = client['timeout_ms']/1000
    if not 0 < timeout < float('inf'):
        raise ValueError('账户观察客户端超时必须为正数')
    stop = Event()

    def wait_for_owner():
        sys.stdin.buffer.read()
        stop.set()

    if not args.standalone:
        Thread(target=wait_for_owner, daemon=True).start()
    scope, revision, last_route_key = uuid4().hex, 0, None
    with grpc.secure_channel(client['endpoint'], credentials) as channel:
        stub = accounts_pb2_grpc.AccountQueryServiceStub(channel)
        while not stop.is_set():
            started = monotonic()
            if args.local_paper and not _paper_ready(args.local_paper):
                args.output.unlink(missing_ok=True)
                stop.wait(min(2, interval_seconds))
                continue
            try:
                meta_before, trans_before = _load_metadata(args)
            except (OSError, json.JSONDecodeError):
                stop.wait(min(0.1, interval_seconds))
                continue
            if (meta_before['binding_id'] != metadata['binding_id']
                    or meta_before['source_id'] != metadata['source_id']):
                raise ValueError('QMT account observer identity changed')
            if args.local_paper and meta_before['account_environment'] != 'simulation':
                args.output.unlink(missing_ok=True)
                stop.wait(min(2, interval_seconds))
                continue
            groups, observed_routes, ok_count, transient_errors = _collect_round(
                stub, accounts_pb2, meta_before['binding_id'], meta_before['source_id'], timeout, grpc.RpcError,
                paper_only=bool(args.local_paper))
            if args.local_paper and (not _paper_ready(args.local_paper)
                                     or any(env != 'simulation' for env, _ in observed_routes)):
                args.output.unlink(missing_ok=True)
                stop.wait(min(2, interval_seconds))
                continue
            try:
                meta_after, trans_after = _load_metadata(args)
            except (OSError, json.JSONDecodeError):
                stop.wait(min(0.1, interval_seconds))
                continue
            # 若采集期间正在切路由、观测来自不同代际/环境，或因重启引发部分成功部分失联，直接丢弃该轮混合样本。
            if (trans_before or trans_after or meta_before != meta_after
                    or len(observed_routes) > 1 or (ok_count > 0 and transient_errors > 0)):
                stop.wait(min(0.25, interval_seconds))
                continue
            if len(observed_routes) == 1:
                obs_env, obs_epoch = next(iter(observed_routes))
                effective_env = obs_env or meta_after['account_environment']
                route_key = (effective_env, obs_epoch)
            else:
                effective_env = meta_after['account_environment']
                route_key = (effective_env, last_route_key[1] if last_route_key else 0)
            if last_route_key is not None and route_key != last_route_key:
                scope = uuid4().hex
            last_route_key = route_key
            revision += 1
            publish(args.output, dict(schema='guanheng.qmt-proxy-account.v1', scope=scope, environment=effective_env,
                                      revision=revision, published_ms=time_ns()//1_000_000, groups=groups))
            stop.wait(max(0, interval_seconds-(monotonic()-started)))


if __name__ == '__main__':
    main()
