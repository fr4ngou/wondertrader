"""旧分钟窗口退出lookback后，原请求先交接完整终态，禁止新派发。"""
from pathlib import Path
from contextlib import nullcontext
from collections import deque
from datetime import datetime
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from guanheng_qmt_shm_agent.protocol import canonical,decode
from guanheng_qmt_shm_agent.results import finalize_result
from guanheng_qmt_shm_agent.control_messages import host_binding
from guanheng_qmt_shm_agent.read_capabilities import build_read_profile,HISTORY
from guanheng_qmt_shm.read_retention_journal import RetainedReadJournal
from guanheng_qmt_shm import bound
from types import SimpleNamespace
from integrations.guanheng.source_history_reads import HistoryReadOperations
from integrations.guanheng.source_history_preparation import SourcePreparingMarket,SourcePending,SourcePreparationBudget
from integrations.guanheng.source_history_repository import PreparedHistoryRepository
from tests.integration.qmt_shm_trading.test_trade_capabilities import CONTROL,read_entries
from guanheng_qmt_shm.read_retention_client import RetainedReadClient,RetainedReadPending
from integrations.guanheng.source_history_transport import BoundHistorySource
from integrations.guanheng import collection_maintenance
from integrations.guanheng.collection_maintenance import MinuteCollectionMaintenance


class RetainedResumeTests(unittest.TestCase):
    def test_new_transport_port_keeps_the_original_producer_binding(self):
        original = {'base_url': 'http://127.0.0.1:50885', 'key_id': 'fixture',
                    'secret_env': 'FIXTURE_SECRET', 'timeout': 1}
        environment = {'FIXTURE_SECRET': 's' * 32}
        old = BoundHistorySource(original, environ=environment)
        new = BoundHistorySource(original, environ=environment, transport_port=18149)
        self.assertEqual((old.host, old.port), ('127.0.0.1', 50885))
        self.assertEqual((new.host, new.port), ('127.0.0.1', 18149))
        self.assertEqual((new.key_id, new.secret), (old.key_id, old.secret))
        self.assertEqual(original['base_url'], 'http://127.0.0.1:50885')
        for port in (0, True, '18149', 65536):
            with self.subTest(port=port), self.assertRaises(ValueError):
                BoundHistorySource(original, environ=environment, transport_port=port)

    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        parent=Path(temporary.name);self.root=parent/'recovery';self.root.mkdir()
        clock=SimpleNamespace(seconds=lambda:1000.)
        profile=build_read_profile([HISTORY],1000,CONTROL,read_entries([HISTORY]),max_result_bytes=16384,
            read_retention=dict(schema='qmt.read-retention.v1',max_lifetime_ms=5000))
        route=dict(route_id='minute-resume',executor_id='synthetic',route_epoch=1)
        binding=host_binding(route=route,generation='c'*32,host_instance_id='a'*32,journal_generation=None,
            observation_identity=None,capability_sha256=bound.digest(canonical(profile)))
        metadata=dict(schema_version=bound.SCHEMA,binding=binding,binding_sha256=bound.digest(canonical(binding)),
            read_profile_body_b64=bound.b64(canonical(profile)),read_profile_body_sha256=bound.digest(canonical(profile)),
            profile=profile,limits=dict(max_request_bytes=4096,max_result_bytes=16384,
            max_http_request_bytes=65536,max_http_response_bytes=65536),order_ready=False)
        journal=RetainedReadJournal(parent/'retained.sqlite',route,max_records=8,max_result_bytes=16384,
            max_request_bytes=4096,max_journal_bytes=8*(4096+16384+16384),read_profile=profile,clock=clock)
        self.addCleanup(journal.close)
        fixture=SimpleNamespace(args=dict(symbol='000001.SZ',start_time='20261022093100',end_time='20261022100000',max_rows=100),
            old=metadata,active=metadata,journal=journal,calls=[],executions=0)
        def initial_exchange(method,path,body,deadline):
            fixture.calls.append((method,path))
            if path.endswith('/read-binding'):return 200,metadata
            if path.endswith('/read-retention-status'):return 200,journal.retention_status(binding['host_instance_id'])
            if '/bound-operations/'in path:
                envelope=decode(body);request=decode(bound.unb64(envelope['request_body_b64'],4096))
                rid=journal.submit_ticket(canonical(request),binding,envelope['ticket'],queue_timeout_ms=2000)
                journal.claim_bound(binding);fixture.executions+=1
                raise SourcePending('synthetic reply lost after original dispatch')
            if path.endswith('/consumed'):
                rid=path.split('/')[-2];return 200,journal.consumed(rid,decode(body),binding['host_instance_id'])
            if path.endswith('/lookup'):
                rid=path.split('/')[-2];return journal.lookup(rid,decode(body),binding['host_instance_id'])
            if method=='GET'and'/bound-results/'in path:
                result=journal.get_bound(path.rsplit('/',1)[-1]);return 202,result
            raise AssertionError('Unexpected source path')
        transport=SimpleNamespace(exchange=initial_exchange,clock=time.monotonic,rpc_budget=lambda unused:nullcontext())
        transport.plan=lambda *args:BoundHistorySource.plan(transport,*args)
        fixture.transport=transport;fixture.client=RetainedReadClient(transport,clock=clock)
        self.fixture=fixture
        args=fixture.args;code,market=args['symbol'].split('.')
        query=dict(exchange={'SH':'SSE','SZ':'SZSE'}[market],code=code,
                   **{'from':int(args['start_time'][:12]),'to':int(args['end_time'][:12])})
        self.repository=PreparedHistoryRepository(self.root,'a'*64,'qmt.source-history-preparation-receipt.v5',100,partitioned=True)
        unused,self.directory=self.repository.directory(query)
        slot=self.directory/'retained-reads'/('b'*32+'.json');slot.parent.mkdir(parents=True)
        with self.assertRaises(RetainedReadPending):
            fixture.client.read(HISTORY,args,slot,deadline=time.monotonic()+2)
        original=decode(slot.read_bytes())
        self.rid=original['request']['request_id'];self.slot=slot
        self.record=dict(original,retained_slot=str(slot))
        self.state=dict(schema=self.repository.schema,configuration_sha256=self.repository.identity,
            query=query,before=dict(pages=[self.record]),after=None,prepare=None,follow_up=None)
        self.save()
        reads=HistoryReadOperations.__new__(HistoryReadOperations)
        reads.transport=fixture.transport;reads.root=self.root;reads.client=fixture.client
        self.reads=reads
        owner=SourcePreparingMarket.__new__(SourcePreparingMarket)
        owner.owner=threading.get_ident();owner.closed=False;owner.clock=time.monotonic
        owner.c=dict(retained_reads=True,max_bytes=16777216,max_import_attempts=8)
        owner.identity=self.repository.identity;owner.receipt_schema=self.repository.schema
        owner.repository=self.repository;owner._retained_resume_paths=None;owner.reads=reads
        self.owner=owner
        original_exchange=fixture.transport.exchange
        def exchange(method,path,body,deadline):
            if path.endswith('/lookup'):
                fixture.calls.append((method,path))
                return fixture.journal.lookup(self.rid,decode(body),fixture.active['binding']['host_instance_id'])
            return original_exchange(method,path,body,deadline)
        fixture.transport.exchange=exchange
        fixture.calls.clear()

    def save(self):
        (self.directory/'receipt.json').write_bytes(canonical(self.state))

    def complete(self):
        args=self.record['request']['arguments']
        data=dict(schema_version='qmt.history-1m.v1',symbol=args['symbol'],period='1m',
            start_time=args['start_time'],end_time=args['end_time'],max_rows=args['max_rows'],rows=[],coverage='unknown',
            source_options=dict(dividend_type='none',fill_data=False,subscribe=False))
        result=finalize_result(dict(request_id=self.rid,operation_id=HISTORY,ok=True,
            data=data,completed_at='2026-10-30T00:00:00Z'),16384)
        self.fixture.journal.finish_bound(self.rid,result,self.fixture.old['binding'])

    def test_original_terminal_is_consumed_through_owner_without_new_operation(self):
        self.complete()
        result=self.owner.resume_read_responsibility(time.monotonic()+2)
        self.assertEqual(result['state'],'consumed');self.assertEqual(result['request_id'],self.rid)
        saved=decode((self.directory/'receipt.json').read_bytes())['before']['pages'][0]
        self.assertTrue(saved['consumed']);self.assertTrue(decode(self.slot.read_bytes())['consumed'])
        self.assertEqual(self.fixture.executions,1)
        self.assertEqual([path.rsplit('/',1)[-1]for _,path in self.fixture.calls],['lookup','consumed'])

    def test_consumed_result_is_referenced_and_replayed_without_source(self):
        self.complete()
        self.owner.resume_read_responsibility(time.monotonic() + 2)
        saved = decode((self.directory / 'receipt.json').read_bytes())['before']['pages'][0]
        original = self.slot.read_bytes()
        self.assertIsNotNone(saved['result'])
        self.reads.compact_capture({'pages': [saved]})
        self.assertTrue(saved['consumed'])
        self.assertIsNone(saved['result'])
        self.assertEqual(saved['request']['request_id'], self.rid)
        self.assertEqual(saved['retained_result_sha256'], decode(original)['result']['result_body_sha256'])
        self.fixture.calls.clear()
        self.assertTrue(self.reads.saved_reply(saved)['ok'])
        self.assertTrue(self.reads.observe(saved, self.save, time.monotonic() + 2)['ok'])
        self.assertEqual(self.fixture.calls, [])
        self.assertEqual(self.slot.read_bytes(), original)
        saved['retained_result_sha256'] = '0' * 64
        with self.assertRaises(ValueError):
            self.reads.saved_reply(saved)

    def test_window_save_honors_the_configured_budget(self):
        self.owner.c['max_bytes'] = 3 * 1024 * 1024
        self.state['diagnostic_fixture'] = 'x' * (2 * 1024 * 1024)
        self.owner._save(self.directory, self.state)
        self.assertGreater((self.directory / 'receipt.json').stat().st_size, 2 * 1024 * 1024)
        self.owner.c['max_bytes'] = 2 * 1024 * 1024
        with self.assertRaisesRegex(SourcePreparationBudget, 'window receipt exceeds byte budget'):
            self.owner._save(self.directory, self.state)
        self.assertEqual(decode((self.directory / 'receipt.json').read_bytes()), self.state)

    def test_unknown_original_keeps_identity_and_only_looks_up(self):
        before=self.slot.read_bytes()
        result=self.owner.resume_read_responsibility(time.monotonic()+.05)
        self.assertEqual(result['state'],'pending');self.assertEqual(result['request_id'],self.rid)
        self.assertEqual(self.slot.read_bytes(),before);self.assertEqual(self.fixture.executions,1)
        self.assertTrue(all('/bound-operations/'not in path for _,path in self.fixture.calls))

    def test_expired_unretained_minute_page_stops_lookup_and_keeps_original(self):
        fixture = self.fixture
        initial = fixture.transport.exchange

        def exchange(method, path, body, deadline):
            if path.endswith('/lookup'):
                fixture.calls.append((method, path))
                self.assertEqual(path.split('/')[-2], self.rid)
                self.assertEqual(decode(body)['ticket'], self.record['ticket'])
                return 410, {'error_code': 'read_ticket_ended_unretained'}
            return initial(method, path, body, deadline)

        fixture.transport.exchange = exchange
        original = self.slot.read_bytes()
        self.owner.resume_read_responsibility(time.monotonic()+2)
        self.owner.resume_read_responsibility(time.monotonic()+2)
        self.owner.resume_read_responsibility(time.monotonic()+2)
        state = decode((self.directory/'receipt.json').read_bytes())
        page = state['before']['pages'][0]
        self.assertEqual(page['request']['request_id'], self.rid)
        self.assertEqual(page['read_end'], 'read_ticket_ended_unretained')
        self.assertEqual(self.slot.read_bytes(), original)
        self.assertEqual([path.rsplit('/', 1)[-1] for _, path in fixture.calls], ['lookup'])

    def test_unattempted_slot_does_not_submit(self):
        value=decode(self.slot.read_bytes());value['attempted']=False;self.slot.write_bytes(canonical(value))
        result=self.owner.resume_read_responsibility(time.monotonic()+2)
        self.assertEqual(result['state'],'idle');self.assertEqual(self.fixture.calls,[])

    def test_slot_identity_mismatch_fails_before_exchange(self):
        value=decode(self.slot.read_bytes());value['request_body_sha256']='f'*64
        self.slot.write_bytes(canonical(value))
        with self.assertRaises(ValueError):self.owner.resume_read_responsibility(time.monotonic()+2)
        self.assertEqual(self.fixture.calls,[])

    def test_wrong_window_does_not_consume_another_security(self):
        self.state['before']['pages'][0]['request']['arguments']['symbol']='000002.SZ';self.save()
        with self.assertRaises(ValueError):self.owner.resume_read_responsibility(time.monotonic()+2)
        self.assertEqual(self.fixture.calls,[])

    def test_legacy_inline_proof_survives_a_missing_slot(self):
        self.complete()
        self.owner.resume_read_responsibility(time.monotonic() + 2)
        original = self.slot.read_bytes()
        record = dict(decode(original), retained_slot=str(self.slot))
        self.fixture.calls.clear()
        self.slot.unlink()
        reply=self.reads.observe(record,lambda:self.fail('unchanged success must not rewrite'),time.monotonic()+2)
        self.assertTrue(reply['ok']);self.assertEqual(self.fixture.calls,[])
        self.slot.write_bytes(original)

    def test_consumed_unknown_preparation_advances_to_readback_with_original_id(self):
        query = self.state['query'] | {'limit': 30}
        preparation = dict(request=dict(operation_id='market.history_prepare',
            arguments=dict(symbol='000001.SZ', period='1m', start_time='20261022093100', end_time='20261022100000')),
            consumed=False)
        self.state.update(prepare=preparation, published=None, empty=False)
        readbacks = []

        def observe(record, save, deadline):
            self.assertIs(record, preparation)
            raise SourcePending('retained original history observation pending')

        def saved_reply(record):
            self.assertIs(record, preparation)
            return dict(ok=False, error_code='preparation_unknown') if record['consumed'] else None

        def read(state, phase, directory, symbol, start, end, deadline, *, expected_binding=None):
            if phase == 'before':
                return [], None
            readbacks.append((phase, symbol))
            return [(1, 2)], 'original-binding'

        self.owner._state = lambda query: (None, self.directory, self.state)
        self.owner.follow = None
        self.owner._closed_grid = lambda query: []
        self.owner._reads = read
        self.owner._publish = lambda state, directory, symbol, rows, binding, deadline: state.update(
            published=dict(count=len(rows), binding=binding))
        self.reads.observe = observe
        self.reads.saved_reply = saved_reply
        with self.assertRaises(SourcePending):
            self.owner._window(query, time.monotonic()+2)
        self.assertEqual(readbacks, [])

        preparation.update(consumed=True)
        preparation['request']['request_id'] = self.rid
        self.owner._window(query, time.monotonic()+2)
        self.assertEqual(readbacks, [('after', '000001.SZ')])
        self.assertEqual(self.state['published'], dict(count=1, binding='original-binding'))
        self.assertEqual(preparation['request']['request_id'], self.rid)

    def test_partition_count_retains_directory_and_budget_checks(self):
        self.assertEqual(self.repository.count(), 1)
        another = self.root/'SSE.510300'
        another.mkdir()
        (another/('f'*64)).mkdir()
        self.assertEqual(self.repository.count(), 2)
        self.repository.maximum = 1
        with self.assertRaises(ValueError):
            self.repository.count()
        self.repository.maximum = 100
        (another/('e'*64)).write_bytes(b'not a window directory')
        with self.assertRaises(ValueError):
            self.repository.count()

    def maintenance(self,resume):
        worker=MinuteCollectionMaintenance.__new__(MinuteCollectionMaintenance)
        worker.owner=threading.get_ident();worker.closed=False;worker.clock=time.monotonic
        worker.wall_clock=time.time;worker.next_step=0;worker.cursor=0;worker.symbols=[]
        worker._refresh_metadata=lambda:True;worker._days=lambda now:('2026-10-22',)
        worker.dates=('2026-10-22',);worker.c=dict(interval_seconds=1,batch_size=64,retry_seconds=60)
        key=('SZSE.000001','2026-10-22');worker.jobs=deque([key]);worker.queued={key}
        worker.priority_jobs = deque()
        worker.priority_symbols = frozenset()
        worker.retry_at={};worker.prefer_retry=True;worker.prefer_retained_resume=True;worker.rows={key:dict(state='missing')}
        worker.producer=SimpleNamespace(c=dict(timeout_seconds=30),resume_read_responsibility=resume)
        return worker,key

    def test_management_loop_hands_back_before_new_source_work(self):
        worker,key=self.maintenance(lambda deadline:dict(state='consumed',request_id=self.rid,scanned_windows=1))
        worker.step(source_ready=True)
        self.assertEqual(list(worker.jobs),[key]);self.assertEqual(worker.queued,{key})
        self.assertEqual(worker.retained_read_resume['request_id'],self.rid)

    def test_source_unavailable_keeps_work_and_does_not_resume(self):
        worker,key=self.maintenance(lambda deadline:self.fail('disconnected source must not exchange'))
        worker.step(source_ready=False)
        self.assertEqual(list(worker.jobs),[key])

    def test_bad_original_is_visible_and_new_work_remains_queued(self):
        def broken(deadline):raise ValueError('synthetic original identity mismatch')
        worker,key=self.maintenance(broken)
        with self.assertRaises(ValueError):worker.step(source_ready=True)
        self.assertEqual(worker.retained_read_resume['state'],'unavailable')
        self.assertEqual(list(worker.jobs),[key])

    def test_continuous_old_responsibility_preserves_retry_and_new_window_turns(self):
        # 历史连续四步都可续核时，仍应让旧窗口重试和新窗口各实际推进一次。
        calls=[]
        def resume(deadline):
            calls.append('resume');return dict(state='pending',request_id=self.rid,scanned_windows=1)
        worker,new_key=self.maintenance(resume)
        now=[100.];worker.clock=lambda:now[0]
        retry_key=('SSE.510300','2026-10-22');worker.retry_at={retry_key:0}
        worker.rows[retry_key]=dict(state='missing')
        worker.producer.base=SimpleNamespace(expected_minutes=lambda symbol,day:[202610220931])
        def recover(query, grid):
            calls.append(query['exchange']+'.'+query['code'])
            return 0
        worker.producer.recover_source_day = recover
        for unused in range(4):
            worker.step(source_ready=True);now[0]+=2
        self.assertEqual(calls,['resume',retry_key[0],'resume',new_key[0]])
        self.assertNotIn(new_key,worker.queued)

    def test_new_priority_gap_is_dispatched_before_existing_market_backlog(self):
        worker, routine = self.maintenance(lambda deadline: dict(state='idle'))
        now = [100.]
        worker.clock = lambda: now[0]
        worker.wall_clock = lambda: datetime(
            2026, 10, 23, 10, tzinfo=collection_maintenance.ZONE).timestamp()
        priority = [('SSE.510300', routine[1]), ('SZSE.159352', routine[1])]
        worker.symbols = [key[0] for key in priority]
        worker.priority_symbols = frozenset(worker.symbols)
        worker.codes = {symbol: symbol for symbol in worker.symbols}
        worker.profile = {}
        worker.reader = None
        worker.cycle = 0
        minute = 202610220931

        class Reader:
            def __init__(self, *args):
                pass

            def read_day(self, symbol, day, cutoff):
                return dict(expected_minutes=[minute], missing_minutes=[minute], unexpected_minutes=[], bars=[])

            def close(self):
                pass

        with patch.object(collection_maintenance, 'CollectionMinuteReader', Reader):
            worker.step(source_ready=False)
            now[0] += 2.
            worker.step(source_ready=False)  # 重扫同一批缺口，仍只派发一次。
        self.assertEqual(len(worker.queued), 3)
        worker.symbols = []  # 保留真实批次产生的队列，单独核对后续派发。
        worker.producer.base = SimpleNamespace(expected_minutes=lambda symbol, day: [minute])
        calls = []

        def recover(query, grid):
            calls.append((query['exchange'] + '.' + query['code'], query['from']))
            return 0

        worker.producer.recover_source_day = recover
        for _ in range(3):
            now[0] += 2.
            worker.step(source_ready=True)
        self.assertEqual(calls, [(key[0], minute) for key in (*priority, routine)])
        self.assertEqual(set(worker.retry_at), {routine, *priority})
        self.assertFalse(worker.queued)

    def test_same_day_local_work_drains_before_older_retry_and_rescan(self):
        worker, _ = self.maintenance(lambda deadline: dict(state='idle'))
        now = 100.
        day, older = '2026-10-22', '2026-10-21'
        hold = ('SZSE.000001', older)
        symbols = ['SSE.510300', 'SSE.510500']
        worker.symbols = symbols
        worker.codes = {symbol: symbol for symbol in symbols}
        worker.priority_symbols = frozenset(symbols)
        worker.profile = {}
        worker.reader = None
        worker.cycle = 0
        worker.clock = lambda: now
        worker.wall_clock = lambda: datetime(2026, 10, 22, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.dates = (older, day)
        worker._days = lambda unused: (older, day)
        worker.jobs.clear()
        worker.queued.clear()
        worker.retry_at = {hold: 0.}
        worker.rows = {hold: dict(state='recovery_pending')}
        worker.c['local_qmt_dat_root'] = 'fixture'
        minute = 202610220931
        worker.producer.base = SimpleNamespace(expected_minutes=lambda *args: [minute])
        calls = []
        scans = []
        def recovered(query, grid, root):
            calls.append(query['exchange'] + '.' + query['code'])
            return len(grid)
        worker.producer.recover_local_day = recovered

        class Reader:
            def __init__(self, *args):
                scans.append(True)
            def read_day(self, symbol, date, cutoff):
                return dict(expected_minutes=[minute], missing_minutes=[minute] if date == day else [],
                            unexpected_minutes=[], bars=[])
            def close(self):
                pass

        with patch.object(collection_maintenance, 'CollectionMinuteReader', Reader):
            worker.step()
            self.assertEqual(worker.next_step, now)
            worker.step()
        self.assertEqual(scans, [True])
        self.assertEqual(calls, symbols)
        self.assertEqual(worker.retry_at, {hold: 0.})
        self.assertEqual([worker.rows[symbol, day]['state'] for symbol in symbols], ['recovered', 'recovered'])

    def test_query_pending_keeps_same_window_and_allows_collection_to_continue(self):
        worker, key = self.maintenance(lambda deadline: dict(state='empty'))
        now = [100.]
        worker.clock = lambda: now[0]
        worker.producer.base = SimpleNamespace(expected_minutes=lambda symbol, day: [202610220931])
        requests = []

        def recover(query, grid):
            requests.append(query)
            if len(requests) == 1:
                raise SourcePending('retained original history observation pending')
            return len(grid)

        worker.producer.recover_source_day = recover
        worker.step(source_ready=True)
        self.assertEqual(worker.rows[key]['recovery_status'], 'source_query_pending')
        pending_row = worker.rows[key]
        self.assertEqual(worker.retry_at, {key: 160.})
        self.assertFalse(worker.closed)
        now[0] = 161.
        worker.step(source_ready=True)
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(pending_row['recovery_status'], 'source_query_pending')
        self.assertEqual(worker.rows[key]['state'], 'recovered')

    def test_incomplete_window_is_retried_until_published(self):
        worker, key = self.maintenance(lambda deadline: dict(state='idle'))
        now = [100.]
        worker.clock = lambda: now[0]
        minute = 202610220931
        worker.producer.base = SimpleNamespace(expected_minutes=lambda symbol, day: [minute, minute + 1])
        has_receipt = False
        requests = []

        def recover(query, grid):
            requests.append(query)
            return len(grid) if has_receipt else 0

        worker.producer.recover_source_day = recover
        worker.step()
        self.assertEqual(worker.rows[key]['recovery_status'], 'source_window_incomplete')
        self.assertEqual(worker.rows[key]['state'], 'recovery_pending')
        has_receipt = True
        now[0] += 61.
        worker.step()
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(worker.rows[key]['state'], 'recovered')
        self.assertEqual(worker.rows[key]['recovered_count'], 2)

    def test_source_budget_keeps_same_symbol_and_date_for_retry(self):
        worker, key = self.maintenance(lambda deadline: dict(state='empty'))
        worker.clock = lambda: 100.
        worker.producer.base = SimpleNamespace(expected_minutes=lambda symbol, day: [202610220931])

        def recover(query, grid):
            raise SourcePreparationBudget('fixture source preparation capacity')

        worker.producer.recover_source_day = recover
        worker.step(source_ready=True)
        self.assertEqual(worker.rows[key]['recovery_status'], 'Backpressure')
        self.assertEqual(worker.retry_at, {key: 160.})
        self.assertFalse(worker.closed)


if __name__=='__main__':unittest.main()
