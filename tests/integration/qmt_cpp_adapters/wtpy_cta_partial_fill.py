"""用原版在线 WtPorter 验证两个 CTA 共用执行器时的部分成交。

参数仅接收本机编译的插件。行情、证书、柜台和运行目录均临时创建。
首次启动允许一笔模拟买单，收盘后用同一目录重新启动只读进程。
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from wtpy_native_history import SH, WT_CODE, day_label, native_bars, porters

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASE = HERE / 'fixtures/native_history'
TARGETS = {'probe_a': 300, 'probe_b': 200}


def write_json(path, value):
    stage = path.with_suffix('.tmp')
    stage.write_text(json.dumps(value), encoding='ascii')
    stage.replace(path)


def run_engine(sdk, trading_day, phase):
    # Keep the DLL directory and SDK loaded throughout the native process.
    dll_directory = os.add_dll_directory(str(sdk.parent)) if os.name == 'nt' else None
    native_sdk = ctypes.CDLL(str(sdk))
    import wtpy
    from wtpy import BaseCtaStrategy, EngineType, WtEngine, WTSBarStruct
    from wtpy.wrapper.WtDtHelper import WtDataHelper

    proof = porters('live', Path(wtpy.__file__).parent)
    print(json.dumps(proof), flush=True)
    if phase == 'first':
        yesterday = date.today() - timedelta(days=1)
        bars = native_bars(WTSBarStruct, [(day_label(yesterday), 4.25)])
        bars[0].time = (bars[0].date - 19900000) * 10000 + 931
        path = Path('storage/his/min1/SSE/510300.dsb')
        path.parent.mkdir(parents=True, exist_ok=True)
        if not WtDataHelper().store_bars(str(path.resolve()), bars, len(bars), 'm1'):
            raise RuntimeError('Could not seed the native minute reader')
        # In production QuoteFactory writes the intraday block. The live
        # reader needs a completed 09:31 bar to call both CTA strategies.
        current_day = day_label(trading_day)
        realtime = native_bars(WTSBarStruct, [(current_day, 4.25)])
        realtime[0].time = (current_day - 19900000) * 10000 + 931
        path = Path('storage/rt/min1/SSE/510300.dmb')
        path.parent.mkdir(parents=True)
        header = struct.pack('<8sHHIII', b'&^%$#@!', 1, 3, 1, 1, current_day)
        path.write_bytes(header + bytes(realtime))

    class Probe(BaseCtaStrategy):
        submitted = False

        def on_init(self, ctx):
            ctx.stra_sub_ticks(WT_CODE)
            if phase == 'first':
                bars = ctx.stra_get_bars(WT_CODE, 'm1', 1, isMain=True)
                if bars is None or len(bars.ndarray) != 1:
                    raise RuntimeError('Could not prime the CTA minute schedule')
            write_json(Path(f'{phase}-{self.name()}-init.json'), ctx.stra_get_position(WT_CODE))

        def on_calculate(self, ctx):
            if phase == 'first' and not self.submitted:
                ctx.stra_set_position(WT_CODE, TARGETS[self.name()], self.name())
                self.submitted = True

        def on_session_end(self, ctx, trading_day):
            write_json(Path(f'{phase}-{self.name()}-close.json'), ctx.stra_get_position(WT_CODE))

    engine = WtEngine(EngineType.ET_CTA, logCfg='logcfg.yaml')
    engine.init(str(BASE), 'wt.json')
    for name in TARGETS:
        engine.add_cta_strategy(Probe(name))
    engine.commitConfig()
    engine.run(True)
    # The parent owns the isolated process. Native CTA does not expose a full stop here.
    time.sleep(90)


def wait_for(description, predicate, child, timeout=25):
    until = time.monotonic() + timeout
    while time.monotonic() < until and child.poll() is None:
        if predicate():
            return
        time.sleep(.04)
    raise RuntimeError(f'未等到{description}，子进程退出码 {child.poll()}')


def run_demo(trader, parser, sdk):
    from plugin_rpc import (
        INSTRUMENT, Source, account, accounts_pb2_grpc, common, credentials, grpc,
        market, market_pb2_grpc, orders, orders_pb2_grpc, reports, reports_pb2_grpc,
    )
    from mock_trade_runtime import reference_pb2_grpc

    # The live CTA ticker starts at the host clock and treats older Tick
    # timestamps as price updates only. Put the mock session on a future day.
    trading_day = date.today() + timedelta(days=1)
    while trading_day.weekday() > 4:
        trading_day += timedelta(days=1)
    day = int(trading_day.strftime('%Y%m%d'))

    def stamp(minute, second=0, microsecond=0):
        value = datetime.combine(trading_day, datetime.min.time(), SH)
        return int((value + timedelta(hours=9, minutes=minute, seconds=second,
                                      microseconds=microsecond)).timestamp() * 1000)

    class Broker(Source):
        filled = False
        quote_ready = False
        close_market = False
        restarted = False
        placed = None

        def __init__(self, client_id):
            super().__init__(client_id)
            self.attempted_buy_quantities = []

        def observation(self, request):
            return self.account_info(request, day, stamp(32))

        def ListPositions(self, request, context):
            page = account.PositionPage(info=account.AccountPageInfo(observation=self.observation(request)))
            if self.filled:
                page.positions.add(instrument=INSTRUMENT, quantity=100, sellable_quantity=0, yesterday_quantity=0)
            return page

        def GetAccount(self, request, context):
            return account.AccountBalance(observation=self.observation(request), total_assets='100000',
                                          available_cash='99575' if self.filled else '100000')

        def ListOrders(self, request, context):
            page = account.OrderPage(info=account.AccountPageInfo(observation=self.observation(request)))
            if self.filled:
                page.orders.append(self.events[-1].order)
            return page

        def ListFills(self, request, context):
            page = account.FillPage(info=account.AccountPageInfo(observation=self.observation(request)))
            if self.filled:
                page.fills.append(self.events[1].fill)
            return page

        def WatchTradeReports(self, request, context):
            self.check_target(request, context)
            offset = int(request.after_cursor or b'0')
            while context.is_active():
                with self.changed:
                    if len(self.events) <= offset:
                        self.changed.wait(.1)
                    events = self.events[offset:]
                for event in events:
                    yield reports.TradeFrame(event=event)
                    offset += 1
                if not events:
                    yield reports.TradeFrame(heartbeat=common.Heartbeat(proxy_time_ms=stamp(32)))

        def WatchTicks(self, request, context):
            assert request.subscription in self.sets
            if self.restarted:
                return
            while context.is_active() and not self.quote_ready:
                yield market.QuoteFrame(heartbeat=common.Heartbeat(proxy_time_ms=stamp(30)))
                time.sleep(.1)
            ticks = (stamp(30, 10), stamp(30, 30), stamp(31, 1), stamp(31, 15), stamp(31, 30))
            for i, tick_time in enumerate(ticks, 1):
                tick = common.Tick(instrument=INSTRUMENT, time_ms=tick_time, trading_day=day,
                                   last=4.25, volume=i * 100, amount=i * 425)
                tick.bids.levels.add(price=4.24, quantity=500)
                tick.asks.levels.add(price=4.25, quantity=500)
                yield market.QuoteFrame(batch=market.TickBatch(
                    kind=market.QUOTE_BATCH_KIND_SNAPSHOT if i == 1 else market.QUOTE_BATCH_KIND_INCREMENTAL,
                    ticks=[tick], cursor=str(i).encode(), snapshot_complete=i == 1))
                time.sleep(.3)
            while context.is_active() and not self.close_market:
                yield market.QuoteFrame(heartbeat=common.Heartbeat(proxy_time_ms=stamp(32)))
                time.sleep(.1)
            if context.is_active():
                tick.time_ms = stamp(32, 59, 800_000)
                tick.volume += 100
                tick.amount += 425
                yield market.QuoteFrame(batch=market.TickBatch(
                    kind=market.QUOTE_BATCH_KIND_INCREMENTAL, ticks=[tick], cursor=b'close'))
            while context.is_active():
                yield market.QuoteFrame(heartbeat=common.Heartbeat(proxy_time_ms=stamp(33)))
                time.sleep(.1)

        def PlaceLimitOrder(self, request, context):
            self.check_target(request.key, context)
            with self.changed:
                if self.placed is not None:
                    self.attempted_buy_quantities.append(request.quantity)
                    context.abort(grpc.StatusCode.PERMISSION_DENIED, 'demo permits one order only')
                self.placed = request
                receipt = orders.CommandReceipt(key=request.key, phase=orders.COMMAND_PHASE_SDK_RETURNED)
                self.commands[request.key.command_id] = receipt
                return receipt

        def settle_partial(self):
            with self.changed:
                request = self.placed
                assert request.quantity == sum(TARGETS.values()) and request.side == common.SIDE_BUY, request
                order = dict(instrument=INSTRUMENT, broker_order_id='mock-500', side=request.side,
                             ordered_quantity=request.quantity, limit_price=request.limit_price)
                meta = dict(trading_day=day, command_id=request.key.command_id,
                            client_order_id=request.client_order_id)
                self.events[:] = [
                    reports.TradeEvent(cursor=b'1', order=reports.OrderUpdate(
                        **order, status=reports.ORDER_STATUS_ACCEPTED), **meta),
                    reports.TradeEvent(cursor=b'2', fill=reports.Fill(
                        instrument=INSTRUMENT, broker_order_id='mock-500', side=request.side,
                        execution_id='mock-fill-100', quantity=100, price=request.limit_price), **meta),
                    reports.TradeEvent(cursor=b'3', order=reports.OrderUpdate(
                        **order, filled_quantity=100, status=reports.ORDER_STATUS_CANCELED), **meta),
                ]
                self.filled = True
                self.changed.notify_all()

    with TemporaryDirectory(prefix='wt-cta-partial-fill-') as directory, ThreadPoolExecutor(max_workers=8) as pool:
        work = Path(directory)
        for name, plugin in (('parsers', parser), ('traders', trader)):
            (work / name).mkdir()
            shutil.copy2(plugin, work / name)
        for name in ('logcfg.yaml', 'actpolicy.yaml'):
            shutil.copy2(ROOT / 'dist/WtRunnerCta' / name, work)
        identity = str(uuid4())
        credentials(lambda name, data: (work / name).write_bytes(data), identity)
        (work / 'client.id').write_text(identity, encoding='ascii')
        source = Broker(identity)
        server = grpc.server(pool)
        for register in (accounts_pb2_grpc.add_AccountQueryServiceServicer_to_server,
                         market_pb2_grpc.add_MarketDataServiceServicer_to_server,
                         orders_pb2_grpc.add_OrderServiceServicer_to_server,
                         reports_pb2_grpc.add_TradeReportServiceServicer_to_server,
                         reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server):
            register(source, server)
        tls = grpc.ssl_server_credentials(
            [((work/'server.key').read_bytes(), (work/'server.pem').read_bytes())],
            (work/'ca.pem').read_bytes(), require_client_auth=True)
        port = server.add_secure_port('127.0.0.1:0', tls)
        proxy = dict(endpoint=f'127.0.0.1:{port}', timeout_ms=3000, client_id_file=str(work/'client.id'),
                     ca_file=str(work/'ca.pem'), cert_file=str(work/'client.pem'), key_file=str(work/'client.key'))
        files = {key: str(BASE / name) for key, name in (
            ('commodity', 'commodities.json'), ('contract', 'contracts.json'), ('holiday', 'holidays.json'))}
        write_json(work/'session.json', {'SD0930': dict(name='Mock close', offset=0,
                                                      sections=[{'from': 930, 'to': 933}])})
        files['session'] = str(work/'session.json')
        config = dict(basefiles=files, env=dict(name='cta', mode='product', product=dict(session='SD0930')),
                      bspolicy='actpolicy.yaml', data=dict(store=dict(module='WtDataStorage', path='storage')),
                      parsers=[dict(active=True, id='quotes', module='ParserQmtProxy',
                                    code='SSE.510300', check_time=False, proxy=proxy)],
                      traders=[dict(active=True, id='qmt', module='TraderQmtProxy', binding_id='offline-test',
                                    state_db=str(work/'trader.sqlite3'), proxy=proxy, writes_enabled=True,
                                    run_id='mock-cta-partial-fill', expected=source.identity)],
                      executers=[dict(active=True, local=True, id='exec', trader='qmt', scale=1, policy=dict(
                          default=dict(name='WtExeFact.WtMinImpactExeUnit', offset=0, expire=0,
                                       pricemode=1, span=500, byrate=False, lots=500, rate=0)))])
        server.start()
        observed = {}
        try:
            for phase, marker in (('first', 'close'), ('restart', 'init')):
                write_json(work/'wt.json', config)
                log = work / f'{phase}.log'
                with log.open('wb') as output, subprocess.Popen([
                        sys.executable, '-B', __file__, '--sdk', str(sdk), '--worker', phase,
                        '--day', trading_day.isoformat()],
                        cwd=work, stdout=output, stderr=subprocess.STDOUT) as child:
                    try:
                        if phase == 'first':
                            wait_for('首次交易通道和两个策略初始化',
                                     lambda: 'Trading channel ready' in log.read_text(errors='replace')
                                     and all((work/f'first-{name}-init.json').is_file() for name in TARGETS), child)
                            source.quote_ready = True
                            wait_for('合并委托', lambda: source.placed is not None, child)
                            source.settle_partial()
                            wait_for('100 份成交及剩余委托撤销',
                                     lambda: all(line in log.read_text(errors='replace')
                                                 for line in ('trdqty: 100', 'canceled:, action: OL, leftqty: 400')), child)
                            source.close_market = True
                        paths = {name: work/f'{phase}-{name}-{marker}.json' for name in TARGETS}
                        wait_for(f'{phase} 阶段的持仓读数和交易通道',
                                 lambda: all(path.is_file() for path in paths.values())
                                 and 'Trading channel ready' in log.read_text(errors='replace'), child)
                        observed[phase] = {name: json.loads(path.read_text()) for name, path in paths.items()}
                    finally:
                        if child.poll() is None:
                            child.kill()
                        child.wait(timeout=10)
                        print(log.read_text(errors='replace'))
                source.restarted = True
                source.allow_commands = False
                config['traders'][0]['writes_enabled'] = False
                config['executers'] = []
                config['parsers'] = []
        finally:
            server.stop(0).wait()
        assert source.filled and observed == {'first': TARGETS, 'restart': TARGETS}, observed
        restart_log = log.read_text(errors='replace')
        assert 'long:100[0]|0[0]' in restart_log, 'WT did not restore the mock broker position'
        fill = source.events[1].fill
        print(json.dumps(dict(order_quantity=source.placed.quantity, broker_fill=fill.quantity,
                              cta_context=observed, rejected_buy_quantities=source.attempted_buy_quantities)))


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--sdk', required=True, type=Path)
    cli.add_argument('--trader', type=Path)
    cli.add_argument('--parser', type=Path)
    cli.add_argument('--worker', choices=('first', 'restart'), help=argparse.SUPPRESS)
    cli.add_argument('--day', type=date.fromisoformat, help=argparse.SUPPRESS)
    args = cli.parse_args()
    if args.worker:
        run_engine(args.sdk.resolve(strict=True), args.day, args.worker)
    elif args.trader and args.parser:
        run_demo(args.trader.resolve(strict=True), args.parser.resolve(strict=True), args.sdk.resolve(strict=True))
    else:
        cli.error('--trader and --parser are required')
