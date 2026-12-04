"""使用单独配对目录启动 mTLS Proxy。配对信息只在本机进程内读取。"""
import argparse
from concurrent import futures
from contextlib import ExitStack
import json
import logging
from pathlib import Path
import sys
import threading

import grpc


class StreamAdmission(grpc.ServerInterceptor):
    """行情流和账户回报流共用名额，至少一个执行线程可处理普通查询、核单或撤单。"""
    def __init__(self, workers):
        if type(workers) is not int or workers < 1:
            raise ValueError('workers must be a positive integer')
        self.slots = threading.BoundedSemaphore(workers-1)

    def intercept_service(self, continuation, details):
        handler = continuation(details)
        if handler is None or not handler.unary_stream:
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


def create_server(cfg):
    workers = cfg['workers']
    admission = StreamAdmission(workers)
    return grpc.server(futures.ThreadPoolExecutor(max_workers=workers),interceptors=(admission,),options=(
        ('grpc.keepalive_time_ms', cfg.get('keepalive_ms',60000)),
        ('grpc.keepalive_timeout_ms', cfg.get('keepalive_timeout_ms',20000))))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--pair', type=Path, required=True)
    cli.add_argument('--public-status-dir', type=Path, help='可选，此服务独占且与配对分开的公开状态目录')
    args = cli.parse_args()
    directory = args.pair.resolve(strict=True)
    from proxy.manifest import verify_manifest
    verify_manifest(directory)
    sys.path.insert(0,str(directory/'sdk'))
    from qmt.proxy.v1 import history_pb2_grpc, reference_pb2_grpc, market_pb2_grpc
    from qmt.proxy.v1 import accounts_pb2_grpc, orders_pb2_grpc, reports_pb2_grpc
    from proxy.trades import TradeServices
    from proxy.services import Services
    from proxy.market import DEFAULTS, MarketServices
    from shm.channel import Channel
    from proxy.public_status import PublicStatus, ProxyStatus, configuration_digest
    configuration = (directory/'proxy.json').read_bytes()
    cfg = dict(DEFAULTS)
    cfg.update(json.loads(configuration))
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    with PublicStatus(args.public_status_dir, 'qmt_proxy',
                      configuration_sha256=configuration_digest(configuration), private_dirs=(directory,)) as public:
        channel = Channel(cfg['channel'])
        server = create_server(cfg)
        class Proxy(TradeServices, MarketServices, Services):
            pass
        service = Proxy(channel,cfg)
        service.pair_directory = directory
        accounts_pb2_grpc.add_AccountQueryServiceServicer_to_server(service,server)
        orders_pb2_grpc.add_OrderServiceServicer_to_server(service,server)
        reports_pb2_grpc.add_TradeReportServiceServicer_to_server(service,server)
        market_pb2_grpc.add_MarketDataServiceServicer_to_server(service,server)
        history_pb2_grpc.add_HistoryServiceServicer_to_server(service,server)
        reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server(service,server)
        creds = grpc.ssl_server_credentials([((directory/'server.key').read_bytes(),
            (directory/'server.pem').read_bytes())],(directory/'ca.pem').read_bytes(),require_client_auth=True)
        if not server.add_secure_port(cfg['endpoint'],creds):
            raise RuntimeError('QMT proxy failed to bind')
        with ExitStack() as resources:
            channel.start()
            resources.callback(channel.close)
            try:
                service.init_market()
                resources.callback(service.close_market)
                resources.callback(service.close_trades)
                service.init_trades(directory)
                server.start()
                components = {'qmt_proxy': 'ready', 'qmt_agent_link': 'starting'}
                if service.trade_worker is not None:
                    components['qmt_report_source'] = 'starting'
                public.observe(ProxyStatus(channel, service))
                public.update('ready', components)
                logging.info('QMT Proxy listening at %s', cfg['endpoint'])
                server.wait_for_termination()
            finally:
                public.update('stopping', {'qmt_proxy': 'stopping'})
                server.stop(0).wait()


if __name__ == '__main__':
    main()
