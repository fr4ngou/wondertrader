"""与真实 C++ Trader 配合的 mTLS 柜台替身，所有指令只进内存。"""
import json
import os
import shutil
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import grpc
from qmt.proxy.v1 import accounts_pb2 as account, accounts_pb2_grpc, common_pb2 as common
from qmt.proxy.v1 import orders_pb2 as orders, orders_pb2_grpc, reports_pb2 as reports, reports_pb2_grpc
from mock_trade_runtime import MockTradeRuntime, reference_pb2_grpc


class RecoverySource(MockTradeRuntime, orders_pb2_grpc.OrderServiceServicer):
    def __init__(self, path, day, timestamp, instrument):
        self.path = path
        self.day = day
        self.timestamp = timestamp
        self.instrument = instrument
        self.command = None
        self.order = reports.OrderUpdate(instrument=instrument, broker_order_id='recovery-7', side=common.SIDE_BUY,
            status=reports.ORDER_STATUS_ACCEPTED, ordered_quantity=100, limit_price='4.25')
        self.watches = []
        self.placements = 0
        self.cancels = 0
        self.snapshots = []
        self.host = False

    def info(self, request):
        return self.account_info(request, self.day, self.timestamp)

    def GetAccount(self, request, context):
        return account.AccountBalance(observation=self.info(request), total_assets='900', available_cash='700')

    def ListPositions(self, request, context):
        self.snapshots.append((self.day,'positions'))
        page = account.PositionPage(info=account.AccountPageInfo(observation=self.info(request)))
        if self.day == 20260106:
            return page
        page.positions.add(instrument=self.instrument, quantity=700, yesterday_quantity=900, sellable_quantity=420)
        return page

    def ListOrders(self, request, context):
        self.snapshots.append((self.day,'orders'))
        page = account.OrderPage(info=account.AccountPageInfo(observation=self.info(request)))
        if self.command and self.day == 20260105:
            page.orders.append(self.order)
        return page

    def ListFills(self, request, context):
        self.snapshots.append((self.day,'fills'))
        return account.FillPage(info=account.AccountPageInfo(observation=self.info(request)))

    def PlaceLimitOrder(self, req, context):
        self.check_target(req.key, context)
        self.placements += 1
        if self.command is None:
            self.command = req
            return orders.CommandReceipt(key=req.key, phase=orders.COMMAND_PHASE_OUTCOME_UNKNOWN)
        assert self.day == 20260106 and (self.path/'new-day-heartbeat').exists()
        return orders.CommandReceipt(key=req.key,phase=orders.COMMAND_PHASE_SDK_RETURNED)

    def GetCommand(self, req, context):
        self.check_target(req, context)
        assert req == self.command.key
        (self.path / 'startup-lookup').touch()
        return orders.CommandReceipt(key=req, phase=orders.COMMAND_PHASE_SDK_RETURNED)

    def CancelOrder(self, req, context):
        self.check_target(req.key, context)
        assert req.original_command_id == self.command.key.command_id and req.broker_order_id == 'recovery-7'
        assert (self.path/'caught-up').exists() and self.day == 20260105
        self.cancels += 1
        return orders.CommandReceipt(key=req.key,phase=orders.COMMAND_PHASE_SDK_RETURNED,cancel_signal_sent=True)

    def rejection(self, cursor):
        return reports.TradeFrame(event=reports.TradeEvent(trading_day=self.day, cursor=cursor,
            rejection=reports.Rejection(operation=reports.Rejection.OPERATION_CANCEL, reason_code='external_fixture')))

    def WatchTradeReports(self, req, ctx):
        self.check_target(req, ctx)
        self.watches.append(req.after_cursor)
        index = len(self.watches)
        def wait(name):
            while ctx.is_active() and not (self.path/name).exists():
                time.sleep(.01)
            return ctx.is_active()
        def beat():
            return reports.TradeFrame(heartbeat=common.Heartbeat(proxy_time_ms=self.timestamp))
        if self.host:
            assert not req.after_cursor
            yield reports.TradeFrame(event=reports.TradeEvent(trading_day=self.day, cursor=b'1', order=self.order,
                command_id=self.command.key.command_id, client_order_id=self.command.client_order_id))
            if wait('host-day-ready'):
                self.day += 1
                self.timestamp += 86400000
                # 账户观测和心跳也能识别新日，无需等待新交易日出现委托。
                while ctx.is_active():
                    yield beat()
                    time.sleep(.05)
            return
        if index == 1:
            # 先让 WT 下单，收到柜台回执后停止 WT。此连接从未消费归属回报。
            while ctx.is_active():
                yield beat()
                time.sleep(.05)
            return
        if index == 5 and req.after_cursor == b'3' and (self.path/'silence').exists():
            (self.path/'idle-reconnected').touch()
            yield beat()
            return
        if index == 4:
            assert req.after_cursor == b'2'
            yield self.rejection(b'3')
            if wait('new-day-heartbeat'):
                yield beat()
                while ctx.is_active() and not (self.path/'silence').exists():
                    yield beat()
                    time.sleep(.05)
                while ctx.is_active():
                    time.sleep(.05)
            return
        assert index in (2, 3) and self.command and not req.after_cursor
        yield reports.TradeFrame(event=reports.TradeEvent(trading_day=self.day, cursor=b'1', order=self.order,
            command_id=self.command.key.command_id, client_order_id=self.command.client_order_id))
        if not wait('next-report'):
            return
        yield self.rejection(b'2')
        if not wait('caught-up'):
            return
        start = time.monotonic()
        while ctx.is_active() and not (self.path/'rollover').exists():
            yield beat()
            if time.monotonic()-start >= 1.2:
                (self.path/'healthy-long-stream').touch()
            time.sleep(.05)
        if not ctx.is_active():
            return
        self.day += 1
        self.timestamp += 86400000
        yield self.rejection(b'3')


def run_recovery(probe, path, tls, environment, day, stamp, instrument, trader_host=None, trader_library=None):
    server = grpc.server(ThreadPoolExecutor(max_workers=6))
    source = RecoverySource(path, day, stamp, instrument)
    reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server(source,server)
    accounts_pb2_grpc.add_AccountQueryServiceServicer_to_server(source,server)
    orders_pb2_grpc.add_OrderServiceServicer_to_server(source,server)
    reports_pb2_grpc.add_TradeReportServiceServicer_to_server(source,server)
    port = server.add_secure_port('127.0.0.1:0',tls)
    server.start()
    try:
        subprocess.run([str(probe.resolve()),'127.0.0.1:'+str(port),str(path),'trade-recovery'],
                       env=environment,check=True,timeout=35)
        assert source.watches == [b'', b'', b'', b'2', b'3'], source.watches
        assert source.placements == 2 and source.cancels == 1
        assert source.snapshots == [(d,query) for d in [day,day,day,day+1] for query in ['positions','orders','fills']]
        with closing(sqlite3.connect((path/'recovery.db').as_uri()+'?mode=ro', uri=True)) as db:
            links = db.execute('SELECT r.run,b.broker,b.command FROM command_runs r '
                               'JOIN broker_links b ON b.command=r.command').fetchall()
            assert links == [(b'1'*32, b'recovery-7', source.command.key.command_id.encode())], links
        if trader_host:
            source.host = True
            source.day, source.timestamp = day, stamp
            plugins = path/'traders'
            plugins.mkdir(exist_ok=True)
            name = 'TraderQmtProxy.dll' if os.name == 'nt' else 'libTraderQmtProxy.so'
            shutil.copyfile(trader_library.resolve(),plugins/name)
            (path/'recovery-commodities.json').write_text(json.dumps({'SSE':{'ETF':dict(
                session='DAY',holiday='CHINA',name='mock ETF',category=0,pricetick=.001,volscale=1)}}))
            (path/'recovery-contracts.json').write_text(json.dumps({'SSE':{'510300':dict(product='ETF',name='mock ETF',
                exchg='SSE',opendate=20000101,expiredate=20991231)}}))
            subprocess.run([str(trader_host.resolve()),'127.0.0.1:'+str(port),'TraderQmtProxy','offline-test','recovery'],
                           cwd=path, env=environment,check=True,timeout=15)
            print('Standard WT order local ID, undone quantity, positions and rollover replacement passed')
        print('Trader replay gate, order attribution after restart, intraday sell, rollover and idle watchdog passed')
    finally:
        server.stop(0).wait()
