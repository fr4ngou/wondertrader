"""两个独立实例使用自己的证书、意图库，跨真实 gRPC/TLS 验证重放及仅关闭本方。"""
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

import grpc

ROOT = Path(__file__).resolve().parents[3]
BASE = ROOT/'src/QmtAdapters'
sys.path[:0] = [str(BASE),str(ROOT/'connectors/qmt_shm/agent'),str(ROOT/'connectors/qmt_shm/host')]
from proxy.generate import generate
generated = tempfile.TemporaryDirectory()
assert generate(Path(generated.name)) == 0
sys.path.insert(0,generated.name)
from proxy.identity import activate, initialize, issue
from proxy.identity import credentials
from proxy.market import MarketServices
from proxy.services import Services
from proxy.server import create_server
from qmt.proxy.v1 import market_pb2 as market, market_pb2_grpc
from qmt.proxy.v1 import reports_pb2 as reports, reports_pb2_grpc, orders_pb2 as orders, orders_pb2_grpc
from sdk.python_client import Client


class Source:
    generation = 1

    def call(self,operation,args,deadline):
        if operation == 'GetSnapshot':
            return dict(ticks=[],unavailable=[{'stock_code':code} for code in args['codes']])
        if operation == 'PollQuotes':
            return dict(ticks=[])
        return {}


class NetworkService(MarketServices,Services):
    pass


class TestNetwork(unittest.TestCase):
    def test_manifest_detects_changed_missing_and_unexpected_sdk_sources(self):
        from proxy.manifest import build_manifest, verify_manifest
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            self.assertEqual(generate(directory/'sdk'),0)
            (directory/'proxy.json').write_text('{}')
            manifest = build_manifest(directory,'fixture')
            entry = directory/'pair.json'
            entry.write_text(json.dumps(manifest))
            verify_manifest(directory)
            stub = directory/'sdk/qmt/proxy/v1/orders_pb2_grpc.py'
            original = stub.read_bytes()
            stub.write_bytes(original+b'\n')
            with self.assertRaisesRegex(ValueError,'integrity'):
                verify_manifest(directory)
            stub.unlink()
            with self.assertRaisesRegex(ValueError,'inventory'):
                verify_manifest(directory)
            stub.write_bytes(original)
            (stub.parent/'extra.py').touch()
            with self.assertRaisesRegex(ValueError,'inventory'):
                verify_manifest(directory)
            entry.write_text(json.dumps({'schema':'qmt.proxy-pair.v1','files':{'proxy.json':manifest['files']['proxy.json']}}))
            verify_manifest(directory)

    def test_market_and_report_streams_share_workers_and_leave_command_lookup_available(self):
        class Streams:
            def WatchTicks(self,req,ctx):
                ended = threading.Event()
                ctx.add_callback(ended.set)
                yield market.QuoteFrame()
                ended.wait()

            def WatchTradeReports(self,req,ctx):
                ended = threading.Event()
                ctx.add_callback(ended.set)
                yield reports.TradeFrame()
                ended.wait()

            def GetCommand(self,req,ctx):
                return orders.CommandReceipt(key=req)

        server = create_server({'workers':3})
        # 注册实际生成的 RPC 路由，其他未使用的方法返回 UNIMPLEMENTED。
        class Fixture(Streams,market_pb2_grpc.MarketDataServiceServicer,
                      reports_pb2_grpc.TradeReportServiceServicer,orders_pb2_grpc.OrderServiceServicer):
            pass
        service = Fixture()
        market_pb2_grpc.add_MarketDataServiceServicer_to_server(service,server)
        reports_pb2_grpc.add_TradeReportServiceServicer_to_server(service,server)
        orders_pb2_grpc.add_OrderServiceServicer_to_server(service,server)
        port = server.add_insecure_port('127.0.0.1:0')
        server.start()
        try:
            with grpc.insecure_channel('127.0.0.1:'+str(port)) as channel:
                quotes = market_pb2_grpc.MarketDataServiceStub(channel)
                trade = reports_pb2_grpc.TradeReportServiceStub(channel)
                journal = orders_pb2_grpc.OrderServiceStub(channel)
                tick = quotes.WatchTicks(market.WatchTicksRequest(),timeout=5)
                next(tick)
                report = trade.WatchTradeReports(reports.WatchTradeReportsRequest(),timeout=5)
                next(report)
                for method,request in ((quotes.WatchTicks,market.WatchTicksRequest()),
                                       (trade.WatchTradeReports,reports.WatchTradeReportsRequest())):
                    with self.assertRaises(grpc.RpcError) as caught:
                        next(method(request,timeout=1))
                    self.assertEqual(caught.exception.code(),grpc.StatusCode.RESOURCE_EXHAUSTED)
                key = orders.CommandKey(command_id='test',binding_id='fixture')
                self.assertEqual(journal.GetCommand(key,timeout=1).key,key)
                tick.cancel()
                until = time.monotonic()+2
                while True:
                    resumed = trade.WatchTradeReports(reports.WatchTradeReportsRequest(),timeout=2)
                    try:
                        next(resumed)
                        break
                    except grpc.RpcError as exc:
                        if exc.code()!=grpc.StatusCode.RESOURCE_EXHAUSTED or time.monotonic()>=until:
                            raise
                        time.sleep(.01)
                resumed.cancel()
                report.cancel()
        finally:
            server.stop(0).wait()

    def test_concurrent_identity_rotation_and_authority(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            pair,local = base/'proxy',base/'client'
            pair.mkdir()
            credentials(lambda name,data:(pair/name).write_bytes(data),str(uuid.uuid4()))
            (pair/'proxy.json').write_text(json.dumps({'channel':{'profile':{'operations':[]}},'clients':{}}))
            with ThreadPoolExecutor(max_workers=4) as pool:
                requests = list(pool.map(lambda _: initialize(local),range(4)))
            self.assertEqual(len(set(requests)),1)
            csr = requests[0]
            old = local/'initial.pem'
            identity = issue(pair,csr,old)
            with self.assertRaisesRegex(ValueError,'exceeds'):
                issue(pair,csr,base/'bad.pem',download=True)
            new = base/'rotated'
            csr2 = initialize(new,reuse_id=identity)
            with self.assertRaisesRegex(ValueError,'already registered'):
                issue(pair,csr2,new/'new.pem')
            import hashlib
            from proxy.identity import registered
            oldfp = hashlib.sha256(old.read_bytes().strip()).hexdigest()
            with self.assertRaises(FileExistsError):
                issue(pair,csr2,old,rotate=True)
            self.assertIsNotNone(registered(pair,oldfp))
            issue(pair,csr2,new/'new.pem',rotate=True)
            self.assertIsNone(registered(pair,oldfp))
            self.assertEqual(activate(new,new/'new.pem',pair/'ca.pem','localhost',1234),(new/'client.json').resolve())

    def test_separate_clients_snapshot_resume_expiry_and_close(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            pair = root/'proxy'
            pair.mkdir()
            cfg = dict(channel={'profile':{'operations':['GetSnapshot']}},clients={},workers=6,
                       rpc_timeout_seconds=2,heartbeat_seconds=.03,reconnect_grace=30,quote_poll_seconds=.02,
                       quote_retention_batches=16,quote_poll_count=16,page_size=4,max_page_tokens=8,page_ttl_seconds=8)
            (pair/'proxy.json').write_text(json.dumps(cfg))
            credentials(lambda n,b:(pair/n).write_bytes(b), str(uuid.uuid4()),'sdk.example.test')
            def enroll(path):
                csr = initialize(path)
                self.assertEqual(csr,initialize(path))
                issue(pair,csr,path/'granted.pem')
            a,b = root/'a',root/'b'
            enroll(a)
            enroll(b)
            service = NetworkService(Source(),cfg)
            service.pair_directory = pair
            server = grpc.server(ThreadPoolExecutor(max_workers=8))
            market_pb2_grpc.add_MarketDataServiceServicer_to_server(service,server)
            creds = grpc.ssl_server_credentials([((pair/'server.key').read_bytes(),(pair/'server.pem').read_bytes())],
                                                 (pair/'ca.pem').read_bytes(),require_client_auth=True)
            port = server.add_secure_port('127.0.0.1:0',creds)
            clients = []
            service.init_market()
            server.start()
            try:
                for path in (a,b):
                    cfgpath = activate(path,path/'granted.pem',pair/'ca.pem','127.0.0.1',port)
                    clients.append(Client(cfgpath))
                first,second = clients
                self.assertNotEqual(first.identity,second.identity)
                # 关闭先到的 UUID 由账号凭据及修订隔离；另一实例仍可使用相同 UUID。
                early = market.Subscription(subscription_id=str(uuid.uuid4()),revision=1,client_id=first.identity)
                first.market.CloseSubscription(early,timeout=2)
                first.market.CloseSubscription(early,timeout=2)
                delayed = market.SetSubscriptionRequest(subscription=early)
                delayed.instruments.add(stock_code='510300.SH')
                with self.assertRaises(grpc.RpcError) as refused:
                    first.market.SetSubscription(delayed,timeout=2)
                self.assertEqual(refused.exception.code(),grpc.StatusCode.FAILED_PRECONDITION)
                early.revision = 2
                with self.assertRaises(grpc.RpcError) as stale:
                    first.market.CloseSubscription(early,timeout=2)
                self.assertEqual(stale.exception.code(),grpc.StatusCode.FAILED_PRECONDITION)
                delayed.subscription.client_id = second.identity
                opened = second.market.SetSubscription(delayed,timeout=2)
                second.market.CloseSubscription(opened,timeout=2)
                aid = first.subscribe(['510300.SH'])
                bid = second.subscribe(['510300.SH'])
                with self.assertRaises(grpc.RpcError) as caught:
                    first.market.CloseSubscription(market.Subscription(subscription_id=bid,
                                    revision=1,client_id=second.identity),timeout=2)
                self.assertEqual(caught.exception.code(),grpc.StatusCode.PERMISSION_DENIED)
                snapshots,gaps,stop = [],[],threading.Event()
                def consume(batch):
                    snapshots.append(batch)
                    stop.set()
                first.watch(aid,consume,gaps.append,stop)
                self.assertEqual(len(snapshots),1)
                self.assertTrue(snapshots[0].snapshot_complete)
                self.assertFalse(gaps)
                first.close()
                clients[0] = first = Client(a/'client.json')
                self.assertEqual(first.intents(),[aid])
                # 同一游标的来源代次改变，SDK 必须先报告缺口，再建新快照。
                service.invalidate()
                stop.clear()
                first.watch(aid,consume,gaps.append,stop)
                self.assertEqual(gaps,['cursor_expired'])
                self.assertEqual(len(snapshots),2)
                # 模拟宽限期超时，原远端 UUID 已被回收，须分配新 UUID。
                with service.source_lock, service.lock:
                    del service.subscriptions[first.identity,aid]
                stop.clear()
                first.watch(aid,consume,gaps.append,stop)
                self.assertEqual(gaps[-1],'subscription_expired')
                self.assertEqual(first.intents(),[aid])
                first.unsubscribe_all()
                self.assertEqual(first.intents(),[])
                self.assertEqual(second.intents(),[bid])
                self.assertEqual(list(service.subscriptions),[(second.identity,bid)])
                second.unsubscribe_all()
                # 一条已经建立的 mTLS 流，在旧证书被轮换后，下一次发布也须重新核验。
                live = first.subscribe(['510300.SH'])
                request = market.WatchTicksRequest(subscription=dict(
                    subscription_id=live,client_id=first.identity,revision=1))
                frames = first.market.WatchTicks(request, timeout=4)
                self.assertTrue(next(frames).batch.snapshot_complete)
                fresh = root/'rotated-live'
                replacement = initialize(fresh,reuse_id=first.identity)
                issue(pair,replacement,fresh/'issued.pem',rotate=True)
                with self.assertRaises(grpc.RpcError) as denied:
                    for frame in frames:
                        self.assertTrue(frame.HasField('heartbeat'))
                self.assertEqual(denied.exception.code(),grpc.StatusCode.PERMISSION_DENIED)
            finally:
                for client in clients:
                    client.close()
                server.stop(0).wait()
                service.close_market()


if __name__ == '__main__':
    unittest.main()
