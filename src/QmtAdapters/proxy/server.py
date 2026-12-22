"""使用单独配对目录启动 mTLS Proxy。配对信息只在本机进程内读取。"""
import argparse
from concurrent import futures
from contextlib import ExitStack
import json
import logging
from pathlib import Path
import sys
import threading
import tempfile

import grpc


class StreamAdmission(grpc.ServerInterceptor):
    """行情流和账户回报流共用名额，至少一个执行线程可处理普通查询、核单或撤单。"""
    def __init__(self, workers):
        if type(workers) is not int or workers < 1:
            raise ValueError('workers must be a positive integer')
        self.slots = threading.BoundedSemaphore(max(1, workers - (2 if workers >= 6 else 1)))

    def intercept_service(self, continuation, details):
        handler = continuation(details)
        if handler is None or details.method.rsplit('/', 1)[-1] in ('GetRuntimeInfo', 'CancelOrder', 'GetCommand'):
            return handler
        if details.method in ('/qmt.proxy.v1.HistoryService/QueryBars',
                               '/qmt.proxy.v1.HistoryService/QueryBarsBatch'):
            # 已由 Agent 按本 RPC 的输出类型编码。空 bytes 也是合法的单查空结果。
            handler = handler._replace(response_serializer=lambda data: data)
        if handler.unary_unary:
            def unary(request, context):
                if not self.slots.acquire(blocking=False):
                    context.set_trailing_metadata((('x-qmt-error-code', 'WORKERS_BUSY'),))
                    context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, 'QMT workers in use')
                try:
                    return handler.unary_unary(request, context)
                finally:
                    self.slots.release()
            return handler._replace(unary_unary=unary)
        if not handler.unary_stream:
            return handler

        def admitted(request, context):
            if not self.slots.acquire(blocking=False):
                context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED,'QMT streaming workers in use')
            try:
                yield from handler.unary_stream(request, context)
            finally:
                self.slots.release()

        return grpc.unary_stream_rpc_method_handler(admitted,request_deserializer=handler.request_deserializer,
                                                    response_serializer=handler.response_serializer)


def create_server(cfg, executor=None):
    workers = cfg['workers']
    admission = StreamAdmission(workers)
    return grpc.server(executor or futures.ThreadPoolExecutor(max_workers=workers),interceptors=(admission,),options=(
        ('grpc.so_reuseport', 0),
        ('grpc.keepalive_time_ms', cfg.get('keepalive_ms',60000)),
        ('grpc.keepalive_timeout_ms', cfg.get('keepalive_timeout_ms',20000))))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--pair', type=Path, required=True)
    cli.add_argument('--public-status-dir', type=Path, help='可选，此服务独占且与配对分开的公开状态目录')
    cli.add_argument('--run-id', help=argparse.SUPPRESS)
    cli.add_argument('--pair-manifest-sha256', help=argparse.SUPPRESS)
    args = cli.parse_args()
    directory = args.pair.resolve(strict=True)
    from manager.runtime import ProxyOwner
    with ProxyOwner(directory, args.public_status_dir, args.run_id, publish_starting=False) as owner:
        serve_pair(directory, args.public_status_dir, owner, manifest_digest=args.pair_manifest_sha256)


def serve_pair(directory, public_dir, owner, *, manifest_digest=None):
    from proxy.manifest import verify_manifest
    frozen = verify_manifest(directory, expected_digest=manifest_digest,
                             retain=('proxy.json', 'ca.pem', 'server.pem', 'server.key'))
    owner.publish('starting')
    # 从随服务分发的协议生成，已有配对的签名材料保持不变。
    from proxy.generate import generate
    with tempfile.TemporaryDirectory(dir=directory / '.manager', prefix='public-proto-') as output:
        if generate(Path(output)):
            raise RuntimeError('生成 QMT 公共协议失败')
        sys.path.insert(0, output)
        try:
            _serve_current(directory, public_dir, owner, frozen)
        finally:
            sys.path.remove(output)


def _serve_current(directory, public_dir, owner, frozen):
    from qmt.proxy.v1 import history_pb2_grpc, reference_pb2_grpc, market_pb2_grpc
    from qmt.proxy.v1 import accounts_pb2_grpc, orders_pb2_grpc, reports_pb2_grpc
    from proxy.trades import TradeServices
    from proxy.services import Services
    from proxy.market import DEFAULTS, MarketServices
    from proxy.collection_profile import collection_symbols
    from shm.channel import Channel
    from shm.logon import interactive_route_owner
    from proxy.public_status import PublicStatus, ProxyStatus, configuration_digest
    configuration = frozen['proxy.json']
    cfg = dict(DEFAULTS)
    cfg.update(json.loads(configuration))
    collection = collection_symbols(cfg['channel']['profile'])
    from manager.network import effective_network
    cfg['endpoint'], server_cert = effective_network(directory, cfg, ca_pem=frozen['ca.pem'],
                                                     server_pem=frozen['server.pem'])
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    public_status = PublicStatus(public_dir, 'qmt_proxy', configuration_sha256=configuration_digest(configuration),
                                 private_dirs=(directory,))
    with interactive_route_owner(cfg['channel']), public_status as public:
        from proxy.paper_config import market_profile
        channel = Channel(dict(cfg['channel'], profile=market_profile(cfg['channel']['profile'])))
        # Keep the paired SHM handshake immutable. The versioned calendar is carried
        # only by calendar queries, never by the transport identity.
        from proxy.exchange_calendar import configure_calendar
        configure_calendar(cfg, directory)
        # 持有实际 RPC 执行池。gRPC 网络截止后，Python 业务可能仍在归档一次在途派发。
        workers = futures.ThreadPoolExecutor(max_workers=cfg['workers'])
        server = create_server(cfg, workers)
        class Proxy(TradeServices, MarketServices, Services):
            pass
        service = Proxy(channel,cfg)
        service.pair_directory = directory
        service.run_generation = getattr(owner, 'generation', None)
        if collection is None:
            accounts_pb2_grpc.add_AccountQueryServiceServicer_to_server(service,server)
            orders_pb2_grpc.add_OrderServiceServicer_to_server(service,server)
            reports_pb2_grpc.add_TradeReportServiceServicer_to_server(service,server)
        market_pb2_grpc.add_MarketDataServiceServicer_to_server(service,server)
        history_pb2_grpc.add_HistoryServiceServicer_to_server(service,server)
        reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server(service,server)
        creds = grpc.ssl_server_credentials([(frozen['server.key'], server_cert)],
                                            frozen['ca.pem'], require_client_auth=True)
        if not server.add_secure_port(cfg['endpoint'],creds):
            raise RuntimeError('QMT proxy failed to bind')
        with ExitStack() as resources:
            channel.start()
            resources.callback(channel.close)
            try:
                service.init_market()
                resources.callback(service.close_market)
                if collection is None:
                    resources.callback(service.close_trades)
                    service.init_trades(directory)
                server.start()
                components = {'qmt_proxy': 'ready', 'qmt_agent_link': 'starting'}
                if getattr(service, 'trade_worker', None) is not None:
                    components['qmt_report_source'] = 'starting'
                public.observe(ProxyStatus(channel, service))
                public.update('ready', components)
                logging.info('QMT Proxy listening at %s', cfg['endpoint'])
                owner.publish('ready', trade_mode_scope='instance',
                              trade_route=getattr(service, 'effective_trade_mode', None),
                              endpoint=cfg['endpoint'],
                              # 即便首次发布失败，私有快照和后续重试仍属于同一进程代。
                              public_control=public.control if public_dir is not None else None,
                              digest=configuration_digest(configuration))

                def shutdown():
                    public.update('stopping', {'qmt_proxy': 'stopping'})
                    server.stop(cfg['rpc_timeout_seconds'])  # 截止前允许进行中的调用完成。
                    service.stop_market.set()
                    service._wake_market_readers()
                    if collection is None:
                        service.trade_stop.set()
                        service.trade_poll_wake.set()
                        service._wake_trade_readers()

                with owner.watch_stop(shutdown):
                    try:
                        server.wait_for_termination()
                    except KeyboardInterrupt:
                        shutdown()
                        server.wait_for_termination()
            finally:
                public.update('stopping', {'qmt_proxy': 'stopping'})
                server.stop(0).wait()
                workers.shutdown(wait=True)  # 先等业务回调退出，再归还其 SQLite 与 SHM。


if __name__ == '__main__':
    main()
