"""在 Qt 原线程替身上联测交易源、SQLite、生成的 gRPC 消息及分页/恢复。"""
import sys
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import Future
from unittest.mock import Mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ADAPTER = ROOT/'src/QmtAdapters'
sys.path[:0] = [str(ADAPTER), str(ROOT/'connectors/qmt_shm/agent')]
from proxy.generate import generate
generated = tempfile.TemporaryDirectory()
assert generate(Path(generated.name)) == 0
sys.path.insert(0,generated.name)

from proxy.services import Services
from proxy.account_evidence import collect
from proxy import trade_mode
from proxy.trades import TradeServices
from qmt.proxy.v1 import accounts_pb2 as acct, orders_pb2 as orders, reference_pb2 as ref, reports_pb2 as reports
from shm.channel import Channel, SourceError, TradeDispatchTimeout
import grpc

agent = {}
for name in ('market', 'account_currency', 'trade', 'entry'):
    path = ADAPTER/'agent'/(name+'.py')
    exec(compile(path.read_bytes(), str(path), 'exec'), agent)


class Context:
    def is_active(self):
        return True

    def time_remaining(self):
        return 5

    def abort(self, code, reason):
        raise SourceError(code.name)

    def set_account(self, account):
        self.account = account


def common_target():
    from qmt.proxy.v1.common_pb2 import TradeIdentity
    return TradeIdentity(source_id='fake', binding_id='fixture', active_trade_route='qmt_counter', route_epoch=1)


class Harness(TradeServices, Services):
    def principal(self, ctx):
        return self.client


class TradeTest(unittest.TestCase):
    def test_trade_transport_reads_expiry_evidence_after_the_send_deadline(self):
        from shm.channel import SourceNotDispatched

        channel = Channel.__new__(Channel)
        channel.settings = {'io_seconds': 2, 'profile': {'agent_tick_ms': 100}}
        session = Mock()
        deadline = time.monotonic() + 1

        def expired_reply(until):
            packet, send_deadline = session.send.call_args.args
            self.assertEqual(send_deadline, deadline)
            self.assertGreater(until, send_deadline)
            return agent['_dispatch'](dict(packet, expires_ms=1))

        session.receive.side_effect = expired_reply
        with self.assertRaisesRegex(SourceNotDispatched, 'DEADLINE_EXCEEDED'):
            channel._request(session, 'CancelOrder', {}, deadline)

        def in_flight(op, args, until, future):
            future.set_running_or_notify_cancel()

        channel._enqueue = in_flight
        with self.assertRaises(TradeDispatchTimeout) as timed_out:
            channel.call('PlaceLimitOrder', {}, time.monotonic() - 1)
        self.assertTrue(timed_out.exception.response.running())

    def test_agent_pre_dispatch_expiry_clears_only_the_matching_fence(self):
        normal_call = self.call
        self.call = Mock(side_effect=lambda op, args, deadline: Channel._result(agent['_dispatch']({
            'id': 'expired-wire', 'v': 1, 'op': op, 'args': args, 'expires_ms': 1,
        }), 'expired-wire', op))
        request = self.order_req()
        receipt = self.service.PlaceLimitOrder(request, self.ctx)
        self.assertEqual((receipt.phase, receipt.reason_code), (orders.COMMAND_PHASE_NOT_CALLED, 'deadline_expired'))
        self.assertEqual(self.calls, [])
        self.call = normal_call
        self.assertEqual(self.service.PlaceLimitOrder(self.order_req(), self.ctx).phase, orders.COMMAND_PHASE_SDK_RETURNED)

    def test_late_trade_expiry_clears_only_a_proven_not_called_command(self):
        response = Future()
        response.set_running_or_notify_cancel()
        normal_call = self.call
        self.call = Mock(side_effect=TradeDispatchTimeout(response))
        request = self.order_req()
        self.assertEqual(self.service.PlaceLimitOrder(request, self.ctx).phase, orders.COMMAND_PHASE_OUTCOME_UNKNOWN)
        self.call = normal_call
        self.service.ListOrders(acct.AccountListRequest(binding_id='fixture'), self.ctx)
        with self.assertRaisesRegex(SourceError, 'FAILED_PRECONDITION'):
            self.service.PlaceLimitOrder(self.order_req(), self.ctx)
        try:
            Channel._result(agent['_dispatch']({
                'id': 'late-wire', 'v': 1, 'op': 'PlaceLimitOrder', 'args': {}, 'expires_ms': 1,
            }), 'late-wire', 'PlaceLimitOrder')
        except SourceError as error:
            response.set_exception(error)
        receipt = self.service.GetCommand(request.key, self.ctx)
        self.assertEqual((receipt.phase, receipt.reason_code), (orders.COMMAND_PHASE_NOT_CALLED, 'deadline_expired'))
        self.assertEqual(self.service.PlaceLimitOrder(self.order_req(), self.ctx).phase, orders.COMMAND_PHASE_SDK_RETURNED)

    def test_ordinary_deadline_has_no_dispatch_evidence(self):
        response = Future()
        response.set_running_or_notify_cancel()
        self.call = Mock(side_effect=TradeDispatchTimeout(response))
        request = self.order_req()
        self.assertEqual(self.service.PlaceLimitOrder(request, self.ctx).phase, orders.COMMAND_PHASE_OUTCOME_UNKNOWN)
        response.set_exception(SourceError('DEADLINE_EXCEEDED'))
        self.assertEqual(self.service.GetCommand(request.key, self.ctx).phase, orders.COMMAND_PHASE_OUTCOME_UNKNOWN)
        with self.assertRaisesRegex(SourceError, 'FAILED_PRECONDITION'):
            self.service.PlaceLimitOrder(self.order_req(), self.ctx)

    def test_local_non_dispatch_receipt_does_not_fence_next_order(self):
        from shm.channel import Channel, _RequestQueue
        req = self.order_req()
        normal = self.service.channel
        full = Channel.__new__(Channel)
        full.lock, full.stop, full.ready = threading.Lock(), threading.Event(), threading.Event()
        full.ready.set()
        full.pending = _RequestQueue(1)
        full.pending.put('occupied')
        self.service.channel = full
        receipt = self.service.PlaceLimitOrder(req,self.ctx)
        self.assertEqual((receipt.phase,receipt.reason_code,len(self.calls)),(3,'RESOURCE_EXHAUSTED',0))
        self.assertEqual(self.service.PlaceLimitOrder(req,self.ctx), receipt)
        self.assertEqual(full.pending.get_nowait(),'occupied')
        self.service.channel = normal
        self.assertEqual(self.service.PlaceLimitOrder(self.order_req(),self.ctx).phase,4)
        self.assertEqual(len(self.calls),1)

    def test_uncertain_wire_failure_still_fences_next_order(self):
        self.call = Mock(side_effect=SourceError('RESOURCE_EXHAUSTED'))
        self.assertEqual(self.service.PlaceLimitOrder(self.order_req(),self.ctx).phase,5)
        with self.assertRaisesRegex(SourceError,'FAILED_PRECONDITION'):
            self.service.PlaceLimitOrder(self.order_req(),self.ctx)
        self.assertEqual(self.call.call_count,1)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.assets = [dict(m_strAccountID='example',m_strMoneyType='CNY',m_strTradingDate='20240104',
                            m_dBalance=10,m_dAvailable=0)]
        row = dict(m_strAccountID='example', m_strInstrumentID='510300', m_strExchangeID='SH', m_nVolume=100)
        self.positions = [row, dict(row, m_strInstrumentID='510500')]
        self.order = dict(row, m_nOrderPriceType=50,m_strOrderSysID='broker-1',m_nOffsetFlag=48,m_dLimitPrice=2.1,
                          m_nVolumeTotalOriginal=100,m_nVolumeTraded=0,m_nVolumeTotal=100,m_nOrderStatus=50,
                          m_strInsertDate='20240104',m_strInsertTime='09:31:00')
        self.fill = dict(row,m_strOrderSysID='broker-1',m_nOffsetFlag=48,m_strTradeID='fill-1',
                         m_nVolume=100,m_dPrice=2.1,m_strTradeDate='20240104',m_strTradeTime='10:00:02')
        self.rows = {'account':self.assets, 'position':self.positions,'order':[self.order],'deal':[self.fill]}
        self.calls = []
        self.cfg = dict(operations=['GetAccount','ListPositions','ListOrders','ListFills','PlaceLimitOrder','CancelOrder'],
                        writes_enabled=True,max_trade_reports=3,trade_binding=dict(schema_version='qmt.trade-binding.v1',
                        account_type='stock',account_environment='live',strategy_name='fixture',binding_id='fixture',
                        account_id='example',max_commands=32,symbol_rules={'510300.SH':dict(price_tick='0.001',
                        buy_min=100,buy_step=100,sell_min=100,sell_step=100)}))
        self.ctx = Context()
        self.source = agent['TradingSource'](self.ctx,self.cfg,dict(passorder=self.place,cancel=self.cancel,
                                       get_trade_detail_data=lambda acc,typ,kind: self.rows[kind]))
        self.service = Harness(self,dict(workers=1,heartbeat_seconds=.02,source_id='fake',page_size=1,
                               page_ttl_seconds=60,max_page_tokens=4,rpc_timeout_seconds=3,channel={'profile':self.cfg}))
        self.service.client = dict(bindings=['fixture'],client_id='test-client',writes_enabled=True)
        self.service.init_trades(self.tmp.name)
        trade_mode.change(Path(self.tmp.name), 'fake', False, True)

    def tearDown(self):
        self.service.close_trades()
        self.tmp.cleanup()

    def call(self, op, args, deadline):
        try:
            return self.source.call(op,args)
        except agent['SourceFault'] as exc:
            raise SourceError(str(exc)) from None

    def place(self, *args):
        self.order['m_strRemark'] = args[-2]
        self.fill['m_strRemark'] = args[-2]
        self.calls.append(('place',args))

    def cancel(self, *args):
        self.calls.append(('cancel',args))
        return False

    def order_req(self):
        req = orders.PlaceLimitOrderRequest(side=1,quantity=100,limit_price='02.100',
               client_order_id=str(uuid.uuid4()),expires_at_ms=int(time.time()*1000)+60000)
        req.key.command_id,req.key.binding_id = str(uuid.uuid4()),'fixture'
        req.key.expected.CopyFrom(common_target())
        req.instrument.stock_code = '510300.SH'
        return req

    def test_auto_observer_cannot_query_counter_after_route_switch(self):
        self.ctx.invocation_metadata = lambda: (('x-qmt-paper-only', '1'),)
        self.call = Mock(side_effect=AssertionError('unexpected counter request'))
        with self.assertRaisesRegex(SourceError, 'FAILED_PRECONDITION'):
            self.service.GetAccount(acct.AccountRequest(binding_id='fixture'), self.ctx)
        self.call.assert_not_called()

    def test_access_pagination_and_source_day(self):
        r = acct.AccountListRequest(binding_id='fixture')
        balance = self.service.GetAccount(acct.AccountRequest(binding_id='fixture'),self.ctx)
        self.assertTrue(balance.HasField('available_cash'))
        self.assertEqual(balance.available_cash, '0')
        self.assertFalse(balance.HasField('frozen_cash'))
        page = self.service.ListPositions(r,self.ctx)
        self.positions.clear()
        r.page_token = page.info.next_page_token
        self.assertEqual(self.service.ListPositions(r,self.ctx).positions[0].instrument.stock_code,'510500.SH')
        self.assertEqual(page.info.observation.trading_day,20240104)
        r.ClearField('page_token')
        self.assertEqual(self.service.ListOrders(r,self.ctx).orders[0].limit_price,'2.1')
        self.assertEqual(self.service.ListFills(r,self.ctx).fills[0].execution_id,'fill-1')
        self.service.client['bindings'] = []
        with self.assertRaisesRegex(SourceError,'PERMISSION_DENIED'):
            self.service.ListOrders(r,self.ctx)

    def test_old_dated_position_preserves_contents_and_observation_date(self):
        request = acct.AccountListRequest(binding_id='fixture')
        self.rows['position'][:] = [
            dict(self.positions[0], m_strOpenDate='20240103', m_strTradingDate='20240104'),
            dict(self.positions[0], m_strOpenDate='20240104', m_strTradingDate='20240104',
                 m_strInstrumentID='159915', m_strExchangeID='SZ'),
        ]
        page = self.service.ListPositions(request, self.ctx)
        last = self.service.ListPositions(acct.AccountListRequest(
            binding_id='fixture', page_token=page.info.next_page_token), self.ctx)
        self.assertEqual({p.instrument.stock_code: p.quantity for p in [*page.positions, *last.positions]},
                         {'510300.SH': 100, '159915.SZ': 100})
        self.assertEqual(page.info.observation.trading_day, 20240104)
        self.rows['position'][:] = [dict(self.positions[0], m_strOpenDate='20240103', m_strTradingDate='20240103')]
        page = self.service.ListPositions(request, self.ctx)
        self.assertEqual(len(page.positions), 1)
        self.assertEqual(page.positions[0].instrument.stock_code, '510300.SH')
        self.assertEqual(page.positions[0].quantity, 100)
        self.assertEqual(page.info.observation.trading_day, 20240103)
        # 持仓跨多交易日仍须按原校验拒绝，不能静默吞掉或改写为当日。
        self.rows['position'].append(dict(self.rows['position'][0], m_strInstrumentID='159915',
                                          m_strExchangeID='SZ', m_strTradingDate='20240104'))
        with self.assertRaisesRegex(SourceError, 'FAILED_PRECONDITION'):
            self.service.ListPositions(request, self.ctx)

    def test_actual_fee_aliases_and_unknown(self):
        request = acct.AccountListRequest(binding_id='fixture')
        for values, expected in [({}, None), (dict(m_dComssion=0), '0'),
                                 (dict(m_dCommission=1.23, m_dComission=1.23), '1.23'),
                                 (dict(m_dCommission=1, m_dComssion=2), None),
                                 (dict(m_dComission=-1), None)]:
            self.rows['deal'][:] = [dict(self.fill, **values)]
            fill, = self.service.ListFills(request, self.ctx).fills
            self.assertEqual(fill.actual_fee if fill.HasField('actual_fee') else None, expected)

    def test_multiday_historical_orders_and_fills_filtered_to_account_day(self):
        prior_terminal = dict(self.order, m_strInsertDate='20240103', m_strTradingDate='20240104', m_strOrderSysID='prior',
                              m_nOrderStatus=56, m_nVolumeTraded=100, m_nVolumeTotal=0)
        self.rows['order'].insert(0, prior_terminal)
        self.rows['deal'].insert(0, dict(self.fill, m_strTradeDate='20240103',
                                       m_strTradingDate='20240104', m_strTradeID='prior'))
        request = acct.AccountListRequest(binding_id='fixture')
        for page in (self.service.ListOrders(request, self.ctx), self.service.ListFills(request, self.ctx)):
            self.assertEqual(page.info.observation.trading_day, 20240104)
            self.assertFalse(page.info.next_page_token)
        self.assertEqual([o.broker_order_id for o in self.service.ListOrders(request, self.ctx).orders], ['broker-1'])
        self.assertEqual([f.execution_id for f in self.service.ListFills(request, self.ctx).fills], ['fill-1'])
        # 仅有昨日已终结历史委托/成交时返回当日空集合而非报错。
        self.rows['order'][:] = [prior_terminal]
        self.rows['deal'][:] = [dict(self.fill, m_strTradeDate='20240103', m_strTradeID='prior')]
        orders_only_prior = self.service.ListOrders(request, self.ctx)
        fills_only_prior = self.service.ListFills(request, self.ctx)
        self.assertEqual(orders_only_prior.info.observation.trading_day, 20240104)
        self.assertFalse(orders_only_prior.orders)
        self.assertEqual(fills_only_prior.info.observation.trading_day, 20240104)
        self.assertFalse(fills_only_prior.fills)
        # 昨日仍为未终结状态（例如 WORKING=50）的委托不能静默过滤，必须阻断。
        self.rows['order'][:] = [dict(self.order, m_strInsertDate='20240103', m_strTradingDate='20240104', m_strOrderSysID='prior-live',
                                      m_nOrderStatus=50)]
        with self.assertRaisesRegex(SourceError, 'FAILED_PRECONDITION'):
            self.service.ListOrders(request, self.ctx)
        # 未来日期的成交/委托仍须报错。
        self.rows['deal'][0]['m_strTradeDate'] = '20240105'
        with self.assertRaisesRegex(SourceError, 'FAILED_PRECONDITION'):
            self.service.ListFills(request, self.ctx)

    def test_pending_command_reconciles_against_prior_day_terminal_order(self):
        def lost_reply(*args):
            self.place(*args)
            raise RuntimeError('lost reply')
        self.source.kernel._passorder = lost_reply
        req = self.order_req()
        self.assertEqual(self.service.PlaceLimitOrder(req, self.ctx).phase, 5)
        self.assets[0]['m_strTradingDate'] = '20240105'
        self.order.update(m_nOrderStatus=54, m_nVolumeTotal=0)
        page = self.service.ListOrders(acct.AccountListRequest(binding_id='fixture'), self.ctx)
        self.assertEqual(page.info.observation.trading_day, 20240105)
        self.assertFalse(page.orders)
        self.assertTrue(self.service.GetCommand(req.key, self.ctx).terminal_order_observed)

    def test_account_amounts_require_currency_from_the_account_object(self):
        request = acct.AccountRequest(binding_id='fixture')
        for currency in ('CNY', 'RMB', '人民币'):
            with self.subTest(currency=currency):
                self.assets[0]['m_strMoneyType'] = currency
                balance = self.service.GetAccount(request, self.ctx)
                self.assertEqual(balance.total_assets, '10')
                self.assertEqual(balance.available_cash, '0')
                self.assertEqual(balance.currency_source, acct.ACCOUNT_CURRENCY_SOURCE_QMT)
        for currency in ('', None, 'USD', 'HKD', '0', '156'):
            with self.subTest(currency=currency):
                if currency is None:
                    del self.assets[0]['m_strMoneyType']
                else:
                    self.assets[0]['m_strMoneyType'] = currency
                self.assets[0]['m_dInstrumentValueRMB'] = 0
                with self.assertRaisesRegex(SourceError, 'FAILED_PRECONDITION'):
                    self.service.GetAccount(request, self.ctx)

    def test_currency_from_private_binding_only_with_unreported_source(self):
        self.cfg.update(writes_enabled=False, account_binding=dict(account_id='example',
                        account_environment='live', currency='CNY', financial_profile='cny_cash_shsz_v1'))
        api = {'get_trade_detail_data': lambda account, typ, table: self.rows[table]}
        self.source = agent['TradingSource'](self.ctx, self.cfg, api)
        req = acct.AccountRequest(binding_id='fixture')
        for field in ({'m_strMoneyType': ''}, {}, {'m_strMoneyType': 'RMB'}):
            self.assets[0].pop('m_strMoneyType', None)
            self.assets[0].update(field)
            reply = self.service.GetAccount(req, self.ctx)
            expected = acct.ACCOUNT_CURRENCY_SOURCE_QMT if field.get('m_strMoneyType') else acct.ACCOUNT_CURRENCY_SOURCE_BINDING
            self.assertEqual(reply.currency_source, expected)
            self.assertEqual((reply.total_assets, reply.available_cash), ('10', '0'))
            self.assertFalse(reply.HasField('frozen_cash'))
        for invalid in ('HKD', '0', ' ', 0, None):
            self.assets[0]['m_strMoneyType'] = invalid
            with self.assertRaisesRegex(SourceError, 'FAILED_PRECONDITION'):
                self.service.GetAccount(req, self.ctx)
        self.assets[0].update(m_strAccountID='another', m_strMoneyType='')
        with self.assertRaisesRegex(SourceError, 'DATA_LOSS'):
            self.service.GetAccount(req, self.ctx)
        for change in (dict(account_id='other'), dict(currency='USD'), dict(account_environment='simulation'),
                       dict(financial_profile='other')):
            bad = dict(self.cfg, account_binding=dict(self.cfg['account_binding'], **change))
            with self.assertRaisesRegex(ValueError, 'account_binding'):
                agent['TradingSource'](self.ctx, bad, api)
        self.assertEqual(self.calls, [])

    def test_redacted_account_evidence_reads_to_last_page(self):
        names = ['GetAccount', 'ListPositions', 'ListOrders', 'ListFills']
        stub = Mock(spec_set=names)
        for name in names:
            def read(req, timeout, method=getattr(self.service, name)):
                self.assertEqual(timeout, 3)
                return method(req, self.ctx)
            getattr(stub, name).side_effect = read
        self.service.client['writes_enabled'] = False
        binding = dict(self.cfg['trade_binding'], schema_version='qmt.trade-binding.v2')
        del binding['symbol_rules']
        self.cfg.update(operations=names, writes_enabled=False, trade_binding=binding)
        self.source = agent['TradingSource'](self.ctx, self.cfg, {
            'get_trade_detail_data': lambda account, kind, table: self.rows[table]})
        self.rows['deal'] = []
        result = collect(stub, 'fixture', 3)
        expected = {
            name: dict(status='OK', complete=True, trading_day=20240104, pages=pages, records=rows)
            for name, pages, rows in zip(names, (1, 2, 1, 1), (1, 2, 1, 0))}
        expected['GetAccount']['currency_source'] = 'qmt'
        self.assertEqual(result, expected)
        self.assertEqual(self.calls, [])

    def test_redacted_account_evidence_surfaces_failed_and_inconsistent_pages(self):
        class Denied(grpc.RpcError):
            def code(self):
                return grpc.StatusCode.PERMISSION_DENIED

        stub = Mock(spec_set=['GetAccount', 'ListPositions', 'ListOrders', 'ListFills'])
        stub.GetAccount.side_effect = Denied('private account detail')
        obs = acct.AccountObservation(binding_id='fixture', trading_day=20240104,
                                      source_id='private-source', observed_at_ms=1)
        page = acct.PositionPage(info=acct.AccountPageInfo(observation=obs, next_page_token=b'private'))
        page.positions.add(quantity=3456)
        stub.ListPositions.return_value = page  # 重复的续页游标。
        orders_first = acct.OrderPage(info=page.info)
        orders_first.orders.add()
        orders_last = acct.OrderPage(info=acct.AccountPageInfo(observation=obs))
        orders_last.info.observation.observed_at_ms += 1
        stub.ListOrders.side_effect = [orders_first, orders_last]
        stub.ListFills.return_value = acct.FillPage(info=acct.AccountPageInfo(observation=obs))
        result = collect(stub, 'fixture', 3)
        self.assertEqual(result['GetAccount'], dict(status='PERMISSION_DENIED', complete=False,
                                                     trading_day=None, pages=0, records=0))
        for name in ('ListPositions', 'ListOrders'):
            self.assertEqual(result[name], dict(status='DATA_LOSS', complete=False,
                                                trading_day=20240104, pages=1, records=1))
        self.assertTrue(result['ListFills']['complete'])

    def test_durable_command_receipts_and_cancel_proof(self):
        req = self.order_req()
        self.assertEqual(self.service.PlaceLimitOrder(req,self.ctx).phase,4)
        self.assertEqual(self.calls[0][1][0:7],(23,1101,'example','510300.SH',11,2.1,100))
        self.service.close_trades()
        self.service.init_trades(self.tmp.name)
        req.limit_price='2.1'
        self.assertEqual(self.service.PlaceLimitOrder(req,self.ctx).phase,4)
        self.assertEqual(len(self.calls),1)
        req.quantity = 200
        with self.assertRaisesRegex(SourceError,'ALREADY_EXISTS'):
            self.service.PlaceLimitOrder(req,self.ctx)
        cancel = orders.CancelOrderRequest(original_command_id=req.key.command_id,
                                           broker_order_id='wrong-broker', expires_at_ms=req.expires_at_ms)
        cancel.key.binding_id,cancel.key.command_id = 'fixture',str(uuid.uuid4())
        cancel.key.expected.CopyFrom(common_target())
        self.assertEqual(self.service.CancelOrder(cancel,self.ctx).phase,3)
        self.assertEqual(len(self.calls),1)
        cancel.key.command_id,cancel.broker_order_id = str(uuid.uuid4()),'broker-1'
        receipt = self.service.CancelOrder(cancel,self.ctx)
        self.assertEqual(receipt.phase,4)
        self.assertTrue(receipt.HasField('cancel_signal_sent'))
        self.assertFalse(receipt.cancel_signal_sent)
        self.assertEqual(self.calls[-1][1][0:3],('broker-1','example','STOCK'))

    def test_reused_legacy_pair_keeps_frozen_limits(self):
        for code,quantity,price in [('159919.SZ',100,'2.1'),('510300.SH',99,'2.1'),('510300.SH',100,'2.1001')]:
            request = self.order_req()
            request.instrument.stock_code,request.quantity,request.limit_price = code,quantity,price
            self.assertEqual(self.service.PlaceLimitOrder(request,self.ctx).phase,orders.COMMAND_PHASE_NOT_CALLED)
        self.assertEqual(self.calls, [])

    def test_account_scope_without_symbol_rules_obeys_global_mode(self):
        binding = dict(self.cfg['trade_binding'], schema_version='qmt.trade-binding.v2')
        del binding['symbol_rules']
        self.cfg['trade_binding'] = binding
        self.source = agent['TradingSource'](self.ctx, self.cfg, dict(
            passorder=self.place, cancel=self.cancel, get_trade_detail_data=lambda acc,typ,kind:self.rows[kind]))
        trade_mode.change(Path(self.tmp.name), 'fake', True, False)
        request = self.order_req()
        request.instrument.stock_code = '159919.SZ'
        with self.assertRaisesRegex(SourceError, 'PERMISSION_DENIED'):
            self.service.PlaceLimitOrder(request,self.ctx)
        self.assertEqual(self.calls, [])
        trade_mode.change(Path(self.tmp.name), 'fake', False, True)
        self.assertEqual(self.service.PlaceLimitOrder(request,self.ctx).phase, 4)
        self.assertEqual(self.calls[0][1][2:4], ('example', '159919.SZ'))
        self.order.update(m_strInstrumentID='159919', m_strExchangeID='SZ')
        cancel = orders.CancelOrderRequest(original_command_id=request.key.command_id,
            broker_order_id='broker-1', expires_at_ms=request.expires_at_ms)
        cancel.key.binding_id, cancel.key.command_id = 'fixture', str(uuid.uuid4())
        cancel.key.expected.CopyFrom(common_target())
        trade_mode.change(Path(self.tmp.name), 'fake', True, False)
        with self.assertRaisesRegex(SourceError, 'PERMISSION_DENIED'):
            self.service.CancelOrder(cancel,self.ctx)
        trade_mode.change(Path(self.tmp.name), 'fake', False, True)
        self.assertEqual(self.service.CancelOrder(cancel,self.ctx).phase, 4)
        self.assertEqual([name for name,_ in self.calls], ['place','cancel'])

    def test_writes_optin_expiry_unknown_and_reconciliation(self):
        req = self.order_req()
        self.service.client['writes_enabled'] = True
        trade_mode.change(Path(self.tmp.name), 'fake', True, False)
        disabled = self.service.GetRuntimeInfo(ref.RuntimeInfoRequest(), self.ctx)
        self.assertFalse(disabled.account.writes_enabled)
        self.assertNotIn('PlaceLimitOrder', disabled.operations)
        with self.assertRaisesRegex(SourceError,'PERMISSION_DENIED'):
            self.service.PlaceLimitOrder(req,self.ctx)
        trade_mode.change(Path(self.tmp.name), 'fake', False, True)
        self.service.client['writes_enabled'] = False  # 客户端旧写入位不决定实例模式。
        enabled = self.service.GetRuntimeInfo(ref.RuntimeInfoRequest(), self.ctx)
        self.assertTrue(enabled.account.writes_enabled)
        self.assertIn('PlaceLimitOrder', enabled.operations)
        expired = self.order_req()
        expired.expires_at_ms = 1
        self.assertEqual(self.service.PlaceLimitOrder(expired,self.ctx).phase,3)
        self.assertFalse(self.calls)
        def lost_reply(*args):
            self.place(*args)
            raise RuntimeError('test')
        self.source.kernel._passorder = lost_reply
        self.assertEqual(self.service.PlaceLimitOrder(req,self.ctx).phase,5)
        self.assertEqual(self.service.GetCommand(req.key,self.ctx).phase,5)
        self.assertEqual(self.service.PlaceLimitOrder(req,self.ctx).phase,5)
        with self.assertRaisesRegex(SourceError,'FAILED_PRECONDITION'):
            self.service.PlaceLimitOrder(self.order_req(),self.ctx)
        self.assertEqual(len(self.calls),1)
        self.order.update(m_nOrderStatus=56,m_nVolumeTraded=100,m_nVolumeTotal=0)
        self.service.ListOrders(acct.AccountListRequest(binding_id='fixture'),self.ctx)
        evidence = self.service.GetCommand(req.key,self.ctx)
        self.assertTrue(evidence.terminal_order_observed)
        self.assertEqual(evidence.phase, orders.COMMAND_PHASE_OUTCOME_UNKNOWN)
        self.source.kernel._passorder = self.place
        self.assertEqual(self.service.PlaceLimitOrder(self.order_req(),self.ctx).phase,4)

    def test_second_proxy_cannot_mark_live_dispatches_as_interrupted(self):
        other = Harness(self,self.service.cfg)
        with self.assertRaisesRegex(RuntimeError,'active Proxy'):
            other.init_trades(self.tmp.name)
        other.close_trades()
        self.assertEqual(self.service.PlaceLimitOrder(self.order_req(),self.ctx).phase,4)

    def test_concurrent_retry_shares_original_and_new_id_cannot_repeat_business_order(self):
        req = self.order_req()
        entered, verified = threading.Event(), threading.Event()
        seen = []
        def duplicate():
            if entered.wait(3):
                try:
                    seen.append(self.service.PlaceLimitOrder(req,self.ctx).phase)
                finally:
                    verified.set()
        def block(*args):
            self.place(*args)
            entered.set()
            if not verified.wait(3):
                raise RuntimeError('concurrent lookup timeout')
        self.source.kernel._passorder = block
        reader = threading.Thread(target=duplicate)
        reader.start()
        try:
            self.assertEqual(self.service.PlaceLimitOrder(req,self.ctx).phase,4)
        finally:
            reader.join()
        self.assertEqual(seen,[orders.COMMAND_PHASE_DISPATCHING])
        req.key.command_id = str(uuid.uuid4())
        with self.assertRaisesRegex(SourceError,'ALREADY_EXISTS'):
            self.service.PlaceLimitOrder(req,self.ctx)
        self.assertEqual(len(self.calls),1)

    def test_unknown_cancel_cannot_be_sent_again_with_another_command_id(self):
        req = self.order_req()
        self.service.PlaceLimitOrder(req,self.ctx)
        def lost(*args):
            self.cancel(*args)
            raise RuntimeError('simulated lost callback')
        self.source.kernel._cancel = lost
        cancel=orders.CancelOrderRequest(original_command_id=req.key.command_id,broker_order_id='broker-1',
                                         expires_at_ms=req.expires_at_ms)
        cancel.key.binding_id,cancel.key.command_id='fixture',str(uuid.uuid4())
        cancel.key.expected.CopyFrom(common_target())
        self.assertEqual(self.service.CancelOrder(cancel,self.ctx).phase,5)
        self.assertEqual(self.service.CancelOrder(cancel,self.ctx).phase,5)
        cancel.key.command_id=str(uuid.uuid4())
        with self.assertRaisesRegex(SourceError,'ALREADY_EXISTS'):
            self.service.CancelOrder(cancel,self.ctx)
        self.assertEqual([op for op,_ in self.calls],['place','cancel'])

        request = acct.AccountListRequest(binding_id='fixture')
        # 订单仍在挂（非终态）时，撤单 unknown 栅栏保持阻断。
        self.service.ListOrders(request, self.ctx)
        with self.assertRaisesRegex(SourceError, 'FAILED_PRECONDITION'):
            self.service.PlaceLimitOrder(self.order_req(), self.ctx)
        # 终态但券商委托号不匹配时，Agent 仍保持阻断。
        self.order.update(m_nOrderStatus=54, m_nVolumeTotal=0, m_strOrderSysID='other-broker')
        self.service.ListOrders(request, self.ctx)
        with self.assertRaisesRegex(SourceError, 'FAILED_PRECONDITION'):
            self.service.PlaceLimitOrder(self.order_req(), self.ctx)
        # 原下单 ID、撤单 ID 与券商委托号全部匹配且达终态后，Agent 解除栅栏，新单可通过。
        self.order['m_strOrderSysID'] = 'broker-1'
        self.service.ListOrders(request, self.ctx)
        self.assertEqual(self.service.PlaceLimitOrder(self.order_req(), self.ctx).phase, 4)

    def test_unverified_sdk_result_remains_unknown_and_source_staleness_gates_new_orders(self):
        self.cfg['operations'].append('PollTradeReports')
        req=self.order_req()
        with self.assertRaisesRegex(SourceError,'FAILED_PRECONDITION'):
            self.service.PlaceLimitOrder(req,self.ctx)
        self.service._pump_once()
        source=self.call
        def altered(op,args,deadline):
            result=source(op,args,deadline)
            if op=='PlaceLimitOrder':
                result['command_sha256']='0'*64
            return result
        self.call=altered
        self.assertEqual(self.service.PlaceLimitOrder(req,self.ctx).phase,5)
        self.assertEqual(len(self.calls),1)
        self.service.trade_observed = time.monotonic()-10
        with self.assertRaisesRegex(SourceError,'UNAVAILABLE'):
            next(self.service.WatchTradeReports(reports.WatchTradeReportsRequest(expected=common_target(), binding_id='fixture',initial=1),self.ctx))

    def test_order_error_callback_preserves_unlinked_rejection(self):
        from unittest.mock import patch

        self.cfg['operations'].append('PollTradeReports')
        self.service._pump_once()
        with patch.dict(agent, _closed=False, _native=self.source):
            agent['orderError_callback'](self.ctx, dict(accountID='example', opType=23), 'error')
        self.service._pump_once()
        query = reports.WatchTradeReportsRequest(expected=common_target(), binding_id='fixture', initial=1)
        stream = self.service.WatchTradeReports(query, self.ctx)
        event = next(stream).event
        stream.close()
        self.assertTrue(event.cursor)
        self.assertEqual(event.rejection.reason_code, 'qmt_order_error')
        self.assertFalse(event.HasField('command_id'))
        self.assertEqual(event.rejection.operation, reports.Rejection.OPERATION_PLACE)

    def test_report_replay_fill_identity_and_gap(self):
        self.cfg['operations'].append('PollTradeReports')   # 单步推进源和 Journal 以检验每个边界。
        self.service._pump_once()
        req = self.order_req()
        self.service.PlaceLimitOrder(req,self.ctx)
        self.source.on_trade_report('order',dict(self.order,m_strAccountID='foreign'))
        self.source.on_trade_report('order',self.order)
        self.source.on_trade_report('fill',dict(self.fill, m_dComssion=0.0))
        self.service._pump_once()
        query = reports.WatchTradeReportsRequest(expected=common_target(), binding_id='fixture', initial=1)
        # 首次看见零初值时停留在上一游标，补费后可从相同位置追平。
        early = self.service.WatchTradeReports(query, self.ctx)
        accepted, pending = next(early).event, next(early).event
        self.assertFalse(pending.fill.HasField('actual_fee'))
        early.close()
        self.source.on_trade_report('fill',dict(self.fill, m_dComssion=1.25))
        self.source.on_trade_report('fill',self.fill)
        self.service._pump_once()
        query = reports.WatchTradeReportsRequest(expected=common_target(), binding_id='fixture',initial=1)
        stream = self.service.WatchTradeReports(query,self.ctx)
        order,fill = next(stream).event,next(stream).event
        self.assertEqual(order.command_id,req.key.command_id)
        self.assertEqual(fill.client_order_id,req.client_order_id)
        self.assertEqual(fill.cursor, pending.cursor)
        self.assertEqual(fill.fill.actual_fee, '1.25')
        self.assertEqual(next(stream).WhichOneof('payload'),'heartbeat')
        stream.close()
        self.service.client['client_id'] = 'second-client'
        external = next(self.service.WatchTradeReports(query,self.ctx)).event
        self.assertTrue(external.HasField('order'))
        self.assertFalse(external.HasField('command_id'))
        self.assertFalse(external.HasField('client_order_id'))
        self.service.client['client_id'] = 'test-client'
        query.after_cursor = accepted.cursor
        self.assertEqual(next(self.service.WatchTradeReports(query,self.ctx)).event, fill)
        for _ in range(5):
            self.source.on_trade_report('order',self.order)
        self.service._pump_once()
        query.after_cursor = fill.cursor
        with self.assertRaisesRegex(SourceError,'OUT_OF_RANGE'):
            next(self.service.WatchTradeReports(query,self.ctx))
        query.initial = 1
        self.assertEqual(next(self.service.WatchTradeReports(query,self.ctx)).event.order.broker_order_id,'broker-1')

    def test_order_and_fill_timestamps_do_not_import_strptime(self):
        from datetime import datetime, timedelta, timezone
        sentinel = object()
        previous = sys.modules.get('_strptime', sentinel)
        sys.modules['_strptime'] = None
        try:
            order = agent['trade_row']('order', dict(self.order, m_strInsertDate='20261221', m_strInsertTime='9:31:05'))
            fill = agent['trade_row']('fill', dict(self.fill, m_strTradeDate='20261221', m_strTradeTime='130043'))
        finally:
            if previous is sentinel:
                sys.modules.pop('_strptime', None)
            else:
                sys.modules['_strptime'] = previous
        sh = timezone(timedelta(hours=8))
        self.assertEqual(order['created_at_ms'], int(datetime(2026, 12, 21, 9, 31, 5, tzinfo=sh).timestamp() * 1000))
        self.assertEqual(fill['executed_at_ms'], int(datetime(2026, 12, 21, 13, 0, 43, tzinfo=sh).timestamp() * 1000))

    def test_account_and_position_optional_fields_passthrough_and_bad_float_guard(self):
        self.assets[0].update(
            m_dFrozenCash=1.5,
            m_dInstrumentValue=100.25,
            m_dPreBalance=98.0,
            m_dCommission=0.12,
            m_dFrozenMargin=0.0,
            m_dFrozenCommission=0.01,
            m_dPositionProfit=2.5,
            m_dFloatProfit=-1.25,
        )
        self.positions[0].update(
            m_nCanUseVolume=80,
            m_nYesterdayVolume=100,
            m_nFrozenVolume=20,
            m_nOnRoadVolume=-10,
            m_dAvgPrice='4.12345678901234567890',
            m_dOpenPrice=4.1,
            m_dMarketValue=420.5,
            m_dPositionProfit=10.5,
            m_dFloatProfit=-0.75,
        )
        self.positions[1].update(
            m_nOnRoadVolume=2**60,
            m_dAvgPrice=float('nan'),
            m_dOpenPrice=float('inf'),
            m_dMarketValue=1.7976931348623157e+308,
            m_dPositionProfit=-1e20,
            m_dFloatProfit=0.0,
        )

        balance = self.service.GetAccount(acct.AccountRequest(binding_id='fixture'), self.ctx)
        self.assertEqual(balance.previous_balance, '98')
        self.assertEqual(balance.commission, '0.12')
        self.assertEqual(balance.frozen_margin, '0')
        self.assertEqual(balance.frozen_commission, '0.01')
        self.assertEqual(balance.position_profit, '2.5')
        self.assertEqual(balance.float_profit, '-1.25')

        first_page = self.service.ListPositions(acct.AccountListRequest(binding_id='fixture'), self.ctx)
        p0 = first_page.positions[0]
        self.assertEqual(p0.onroad_quantity, -10)
        self.assertEqual(p0.average_price, '4.123456789012345679')
        self.assertEqual(p0.open_price, '4.1')
        self.assertEqual(p0.market_value, '420.5')
        self.assertEqual(p0.position_profit, '10.5')
        self.assertEqual(p0.float_profit, '-0.75')

        second_page = self.service.ListPositions(
            acct.AccountListRequest(binding_id='fixture', page_token=first_page.info.next_page_token),
            self.ctx,
        )
        p1 = second_page.positions[0]
        self.assertFalse(p1.HasField('onroad_quantity'))
        self.assertFalse(p1.HasField('average_price'))
        self.assertFalse(p1.HasField('open_price'))
        self.assertFalse(p1.HasField('market_value'))
        self.assertFalse(p1.HasField('position_profit'))
        self.assertEqual(p1.float_profit, '0')

    def test_paper_position_projects_market_value_cost_and_live_marks(self):
        from datetime import datetime, timedelta, timezone
        import json
        import sqlite3
        from proxy.paper import PaperBroker

        conn = sqlite3.connect(':memory:')
        conn.row_factory = sqlite3.Row
        profile = dict(
            paper_broker=dict(initial_cash=100000, commission_bps=0, minimum_fee=0, sell_tax_bps=0, t0_etfs=[]),
            calendar_coverage=dict(SH=(20260101, 20261231), SZ=(20260101, 20261231)),
            calendar_weekday_closures=dict(SH=[], SZ=[]),
        )
        broker = PaperBroker(conn, profile, lambda _: None)
        t0 = int(datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000)
        # 510300.SH has known cost lot; 510500.SH simulates legacy lot with unknown cost (None).
        conn.execute('INSERT INTO paper_positions VALUES(?,?,?,?,?,?)', ('510300.SH', 100, 0, 20261221, 4100, t0))
        conn.execute('INSERT INTO paper_costs VALUES(?,?)', ('510300.SH', json.dumps([[20261221, 100, 400000]])))
        conn.execute('INSERT INTO paper_positions VALUES(?,?,?,?,?,?)', ('510500.SH', 200, 0, 20261221, 6000, t0))

        pos_data = broker.query('ListPositions', t0 + 2000)
        by_sym = {r['instrument']['stock_code']: r for r in pos_data['rows']}
        self.assertEqual(by_sym['510300.SH']['market_value'], '410')
        self.assertEqual(by_sym['510300.SH']['average_price'], '4.00000000')
        self.assertEqual(by_sym['510300.SH']['open_price'], '4.00000000')
        self.assertEqual(by_sym['510300.SH']['position_profit'], '10')
        self.assertEqual(by_sym['510300.SH']['float_profit'], '10')
        self.assertEqual(by_sym['510500.SH']['market_value'], '1200')
        self.assertNotIn('average_price', by_sym['510500.SH'])
        self.assertNotIn('float_profit', by_sym['510500.SH'])

        acct_data = broker.query('GetAccount', t0 + 2000)
        self.assertNotIn('float_profit', acct_data['rows'][0])

        marks = broker.marks()
        ticks = [
            dict(instrument={'stock_code': '510300.SH'}, last='4.25', time_ms=t0 + 1500),
            dict(instrument={'stock_code': '510500.SH'}, last='6.50', time_ms=t0 + 1500),
        ]
        broker.mark_positions(pos_data, dict(marks), ticks)
        self.assertEqual(by_sym['510300.SH']['market_value'], '425.00')
        self.assertEqual(by_sym['510300.SH']['position_profit'], '25.00')
        self.assertEqual(by_sym['510300.SH']['float_profit'], '25.00')
        self.assertEqual(by_sym['510500.SH']['market_value'], '1300.00')
        self.assertNotIn('float_profit', by_sym['510500.SH'])


if __name__ == '__main__':
    unittest.main()
