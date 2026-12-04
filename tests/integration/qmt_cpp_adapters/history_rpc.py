"""用实际双向 TLS 验证 Porter 加载器的分页、时钟、缺口和复权因子。"""
import argparse
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import grpc
from qmt.proxy.v1 import history_pb2 as h, history_pb2_grpc as rpc

START = 1704159000000
END = START + 600000


class Source(rpc.HistoryServiceServicer):
    def QueryBars(self, request, context):
        q = request.query
        assert context.auth_context().get('x509_common_name') == [b'client']
        assert q.instrument.stock_code == '510300.SH' and (q.range.start_ms, q.range.end_ms) == (START, END)
        assert not request.allow_download_if_missing
        info = h.HistoryPageInfo(source_version='frozen-1', scanned=q.range)
        if request.period == h.BAR_PERIOD_MINUTE:
            info.gaps.add(start_ms=START, end_ms=END)
            return h.BarPage(info=info)
        assert request.period == h.BAR_PERIOD_MINUTE_5 and request.adjustment == h.ADJUSTMENT_FORWARD_RATIO
        stamp = START
        if not q.page_token:
            info.next_page_token = b'page2'
        else:
            assert q.page_token == b'page2'
            stamp += 300000
        return h.BarPage(info=info, bars=[h.Bar(start_ms=stamp, trading_day=20240102,
            open=3, high=4, low=2, close=3.5, volume=1000, amount=3500)])

    def QueryAdjustmentFactors(self, q, context):
        return h.AdjustmentFactorPage(info=h.HistoryPageInfo(source_version='f', scanned=q.range),
            factors=[h.AdjustmentFactor(effective_day=20200101, source_factor=1.25),
                     h.AdjustmentFactor(effective_day=20220101, source_factor=2)])

    def QueryTicks(self, request, context):
        q = request.query
        assert q.range.end_ms - q.range.start_ms == 86400000
        result = h.TickPage(info=h.HistoryPageInfo(source_version='tick', scanned=q.range))
        if q.instrument.stock_code == '510500.SH':
            return result
        if q.instrument.stock_code == '510050.SH':
            context.abort(grpc.StatusCode.UNAVAILABLE, 'synthetic tick source failure')
        for volume in (200, 300):
            result.ticks.add(instrument=q.instrument, time_ms=START, trading_day=20240102,
                             last=3.5, volume=volume, amount=volume*3.5)
        return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('probe', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)

        def openssl(*command):
            subprocess.run(['openssl', *command], cwd=work, check=True, capture_output=True)

        openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=test-ca',
                '-keyout', 'ca.key', '-out', 'ca.crt')
        for name in ('localhost', 'client'):
            openssl('req', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=' + name,
                    '-keyout', name + '.key', '-out', name + '.csr')
            openssl('x509', '-req', '-days', '1', '-in', name + '.csr', '-CA', 'ca.crt',
                    '-CAkey', 'ca.key', '-CAcreateserial', '-out', name + '.crt')
        server = grpc.server(ThreadPoolExecutor(max_workers=2))
        rpc.add_HistoryServiceServicer_to_server(Source(), server)
        tls = grpc.ssl_server_credentials([((work/'localhost.key').read_bytes(), (work/'localhost.crt').read_bytes())],
                                          (work/'ca.crt').read_bytes(), require_client_auth=True)
        port = server.add_secure_port('localhost:0', tls)
        server.start()
        try:
            subprocess.run([str(args.probe.resolve()), 'localhost:' + str(port), work/'ca.crt',
                            work/'client.crt', work/'client.key'], check=True, timeout=35)
        finally:
            server.stop(0).wait()


if __name__ == '__main__':
    main()
