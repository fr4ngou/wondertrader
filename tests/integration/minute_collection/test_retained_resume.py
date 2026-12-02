"""旧分钟窗口退出lookback后，原请求先交接完整终态，禁止新派发。"""
from pathlib import Path
from contextlib import nullcontext, redirect_stderr
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import StringIO
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
from fastapi.testclient import TestClient

from guanheng_qmt_shm_agent.protocol import canonical,decode
from guanheng_qmt_shm_agent.results import finalize_result
from guanheng_qmt_shm_agent.control_messages import host_binding
from guanheng_qmt_shm_agent.history_preparation import OPERATION as PREPARATION, MARKET_LIMITS_SCHEMA
from guanheng_qmt_shm_agent.read_capabilities import build_read_profile,HISTORY
from guanheng_qmt_shm.read_retention_journal import RetainedPreparationJournal
from guanheng_qmt_shm import bound
from types import SimpleNamespace
from integrations.guanheng.source_history_reads import HistoryCompletion, HistoryReadOperations
from integrations.guanheng.source_history_preparation import SourcePreparingMarket,SourcePending,SourcePreparationBudget
from integrations.guanheng.source_history_repository import PreparedHistoryRepository
from tests.integration.qmt_shm_trading.test_trade_capabilities import CONTROL,read_entries
from guanheng_qmt_shm.read_retention_client import RetainedReadClient,RetainedReadPending
from guanheng_qmt_shm.read_service import ReconnectingReadService
from guanheng_qmt_shm.app import create_app
from guanheng_qmt_shm.auth import sign_request
from guanheng_qmt_shm.read_retention_runtime import RetainedReadRuntime
from integrations.guanheng.source_history_transport import BoundHistorySource
from integrations.guanheng import collection_maintenance, quote_collection_service
from integrations.guanheng.collection_maintenance import MinuteCollectionMaintenance
from guanheng_wt_runtime.runtime_diagnostics import ProcessEventLog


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
        entries = read_entries([HISTORY])
        entries[PREPARATION] = dict(policy_id='qmt.history-preparation.v1', policy_version='1.0',
            execution_timeout_ms=1000, limits=dict(schema_version=MARKET_LIMITS_SCHEMA, periods=['1m'],
                max_calendar_days={'1m': 5, '1d': 5}, max_tasks=2, max_queued=2, total_timeout_ms=3000))
        profile=build_read_profile([HISTORY, PREPARATION],1000,CONTROL,entries,max_result_bytes=16384,
            read_retention=dict(schema='qmt.read-retention.v1',max_lifetime_ms=5000))
        route=dict(route_id='minute-resume',executor_id='synthetic',route_epoch=1)
        binding=host_binding(route=route,generation='c'*32,host_instance_id='a'*32,journal_generation=None,
            observation_identity=None,capability_sha256=bound.digest(canonical(profile)))
        metadata=dict(schema_version=bound.SCHEMA,binding=binding,binding_sha256=bound.digest(canonical(binding)),
            read_profile_body_b64=bound.b64(canonical(profile)),read_profile_body_sha256=bound.digest(canonical(profile)),
            profile=profile,limits=dict(max_request_bytes=4096,max_result_bytes=16384,
            max_http_request_bytes=65536,max_http_response_bytes=65536),order_ready=False)
        journal=RetainedPreparationJournal(parent/'retained.sqlite',route,max_records=8,max_result_bytes=16384,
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
        owner._retained_scan_complete, owner._retained_revisit = False, {}
        owner.on_pending_day = None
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
        with self.assertLogs('integrations.guanheng.source_history_preparation', level='WARNING') as logged:
            self.owner.resume_read_responsibility(time.monotonic() + 2)
        self.assertIn('minute receipt resume failed', logged.output[0])
        self.assertEqual(self.fixture.calls,[])

    def test_wrong_window_does_not_consume_another_security(self):
        self.state['before']['pages'][0]['request']['arguments']['symbol']='000002.SZ';self.save()
        with self.assertLogs('integrations.guanheng.source_history_preparation', level='WARNING') as logged:
            self.owner.resume_read_responsibility(time.monotonic() + 2)
        self.assertIn('minute receipt resume failed', logged.output[0])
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

    def test_recovery_reuses_unpublished_attempt_after_many_interruptions(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[3]) as temporary:
            directory = Path(temporary)
            owner = SourcePreparingMarket.__new__(SourcePreparingMarket)
            owner.c = dict(max_import_attempts=16, max_bytes=4096)
            owner._save = lambda *args: None
            attempts = ['import-%04d' % number for number in range(1, 17)]
            state = {'imports': attempts}
            for name in attempts:
                (directory / name / 'store').mkdir(parents=True)
            manifest, store = owner._import_target(state, directory, b'known bars', b'known manifest')
            self.assertEqual(manifest.read_bytes(), b'known manifest')
            self.assertFalse(store.exists())
            self.assertEqual(store.parent.name, attempts[-1])
            self.assertEqual(len(state['imports']), 16)

    def test_restores_persisted_gap_without_a_qmt_request(self):
        owner = self.owner
        self.state['maintenance_open'] = True
        self.state['before'] = None
        owner._save(self.directory, self.state)
        restored = []
        owner.on_pending_day = lambda *key: restored.append(key)
        owner.resume_read_responsibility(time.monotonic() + 2)
        owner.resume_read_responsibility(time.monotonic() + 2)
        self.assertEqual(restored, [('SZSE.000001', '2026-10-22')])
        self.assertFalse(self.fixture.calls)

    def test_local_completion_retains_a_later_original_qmt_result(self):
        self.owner._retained_scan_complete = True
        self.owner._retained_revisit = {}
        self.owner._remember_unfinished_reads(self.directory, self.state)
        self.complete()
        result = self.owner.resume_read_responsibility(time.monotonic() + 2)
        self.assertEqual(result['state'], 'consumed')
        self.assertEqual(result['request_id'], self.rid)
        self.assertEqual(self.fixture.executions, 1)

    def maintenance(self,resume):
        worker=MinuteCollectionMaintenance.__new__(MinuteCollectionMaintenance)
        worker.owner=threading.get_ident();worker.closed=False;worker.clock=time.monotonic
        worker.completion = None
        worker.recovery_proofs = {}
        worker.restored_days = set()
        worker.reader_retry_at, worker.reader_error = 0., None
        worker.notified_key = None
        worker.wall_clock=time.time;worker.next_step=0;worker.cursor=0;worker.symbols=[]
        worker._refresh_metadata=lambda:True;worker._days=lambda now:('2026-10-22',)
        worker.dates=('2026-10-22',);worker.c=dict(interval_seconds=1,batch_size=64,retry_seconds=60)
        key=('SZSE.000001','2026-10-22');worker.jobs=deque([key]);worker.queued={key}
        worker.priority_jobs = deque()
        worker.priority_symbols = frozenset()
        worker.retry_at={};worker.prefer_retry=True;worker.prefer_retained_resume=True;worker.rows={key:dict(state='missing')}
        worker.producer=SimpleNamespace(c=dict(timeout_seconds=30),resume_read_responsibility=resume,
            track_maintenance_day=lambda *args, **kwargs: None,
            observe_local_partial_day=lambda *args: None,
            observe_published_day=lambda *args: None, base=SimpleNamespace(expected_minutes=lambda *args: []))
        return worker,key

    def test_management_loop_hands_back_before_new_source_work(self):
        worker,key=self.maintenance(lambda deadline:dict(state='consumed',request_id=self.rid,scanned_windows=1))
        worker.step(source_ready=True)
        self.assertEqual(list(worker.jobs),[key]);self.assertEqual(worker.queued,{key})
        self.assertEqual(worker.retained_read_resume['request_id'],self.rid)

    def test_timing_separates_scan_resume_busy_retry_and_source_wait(self):
        now = [100.]

        def resume(deadline):
            now[0] += 21.
            return dict(state='pending')

        worker, key = self.maintenance(resume)
        worker.clock = lambda: now[0]
        worker.wall_clock = lambda: 1795708859.
        worker.symbols = [key[0]]
        worker.codes = {key[0]: key[0]}
        worker.reader = None
        worker.profile = {}
        worker.cycle = 0
        worker.retry_at[key] = 0.
        worker.jobs.clear()
        worker.queued.clear()
        worker.producer.base = SimpleNamespace(expected_minutes=lambda symbol, day: [202610220931])

        def read_day(*args):
            now[0] += 18.
            return dict(expected_minutes=[202610220931], missing_minutes=[202610220931],
                        unexpected_minutes=[], bars=[])

        def recover(query, grid):
            with collection_maintenance.MinuteRecoveryTiming.detail('read_qmt_pages'):
                now[0] += 28.
                raise collection_maintenance.SourcePending('retained original history observation pending')

        worker.producer.recover_source_day = recover
        with patch.object(collection_maintenance, 'CollectionMinuteReader') as reader, \
             patch.object(collection_maintenance.MinuteRecoveryTiming, 'emit', autospec=True) as log:
            reader.return_value.read_day.side_effect = read_day
            worker.step()
            now[0] += 1.
            worker.step()
        first, second = [call.args[0] for call in log.call_args_list]
        self.assertIn('scan_archive:0:18000', first.stages)
        self.assertIn('resume_requests:18000:21000', first.stages)
        self.assertEqual(first.outcome, 'retained_pending')
        self.assertIn('source_history:18000:28000', second.stages)
        self.assertIn('read_qmt_pages:18000:28000', second.stages)
        self.assertEqual((second.symbol, second.day), key)
        self.assertEqual(second.outcome, 'source_query_pending')
        self.assertEqual(second.reason, 'reply_pending')
        self.assertEqual((second.retry_ms, second.ready_delay_ms), (60000, 158000))
        self.assertEqual(worker.retry_at[key], now[0] + 60.)

    def test_source_unavailable_keeps_work_and_does_not_resume(self):
        worker,key=self.maintenance(lambda deadline:self.fail('disconnected source must not exchange'))
        worker.step(source_ready=False)
        self.assertEqual(list(worker.jobs),[key])

    def test_bad_original_is_visible_and_new_work_remains_queued(self):
        def broken(deadline):raise ValueError('synthetic original identity mismatch')
        worker,key=self.maintenance(broken)
        worker.producer.base.expected_minutes = lambda *args: [202610220931]
        worker.producer.recover_source_day = lambda *args: 1
        worker.step(source_ready=True)
        self.assertEqual(worker.retained_read_resume['state'],'unavailable')
        self.assertEqual(worker.rows[key]['state'], 'recovered')

    def test_retained_resume_without_window_work_publishes_its_actual_outcome(self):
        log = ProcessEventLog(self.root, 'test', 'qmt-quote-collector-process')
        for state in ('unavailable', 'scanning'):
            with self.subTest(state=state):
                worker, _ = self.maintenance(lambda deadline: dict(state=state))
                worker.jobs.clear()
                worker.queued.clear()
                with redirect_stderr(StringIO()) as stderr:
                    self.assertTrue(worker.step())
                wire = stderr.getvalue().encode('ascii')
                self.assertTrue(wire)
                self.assertEqual(log.feed(1, wire), 0)
                self.assertEqual(worker.retained_read_resume['state'], state)
        self.assertTrue(log.drain(5))
        events = [json.loads(line) for line in (self.root / 'process-events.jsonl').read_bytes().splitlines()]
        self.assertEqual([(event['event'], event['outcome']) for event in events], [
            ('minute_recovery_timing', 'retained_unavailable'), ('minute_recovery_timing', 'retained_scanning')])

    def test_known_window_recovers_while_host_and_windows_date_are_unavailable(self):
        worker, key = self.maintenance(lambda deadline: self.fail('QMT must not be contacted'))
        worker.wall_clock = lambda: datetime(2027, 10, 22, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker._days = MinuteCollectionMaintenance._days.__get__(worker)
        worker.calendar = dict(coverage_start='2026-10-01', coverage_end='2026-10-31')
        worker.open_dates = ('2026-10-21', '2026-10-22')
        worker.c.update(lookback_trading_days=1, local_qmt_dat_root='fixture')
        worker.producer.base.expected_minutes = lambda symbol, day: [202610220931]
        worker.producer.recover_local_day = lambda *args: 1
        worker.step(source_ready=False)
        self.assertEqual(worker.discovery_error, 'calendar_unavailable')
        self.assertEqual(worker.rows[key]['state'], 'recovered')

    def test_window_still_runs_with_eighty_history_replies_pending(self):
        worker, key = self.maintenance(lambda deadline: self.fail('local data must run first'))
        worker.wall_clock = lambda: datetime(2026, 10, 22, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.clock = lambda: 30
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.priority_jobs = worker.jobs
        worker.jobs = deque()
        worker.retry_at.update({('SZSE.%06d' % n, '2026-10-21'): 31 for n in range(80)})
        worker.rows.update({item: dict(state='recovery_pending') for item in worker.retry_at})
        worker.producer.base.expected_minutes = lambda symbol, day: [202610220931]
        worker.producer.recover_local_day = lambda *args: 1
        worker.step()
        self.assertEqual(worker.rows[key]['state'], 'recovered')
        self.assertEqual(len(worker.retry_at), 80)

    def test_completed_qmt_reply_is_not_blocked_by_unready_local_retries(self):
        worker, key = self.maintenance(lambda deadline: self.fail('notification already identifies the window'))
        now = datetime(2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE)
        worker.wall_clock = lambda: now.timestamp()
        worker.clock = lambda: 30
        worker.jobs.clear()
        worker.queued.clear()
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.retry_at = {key: 90}
        worker.completion = SimpleNamespace(completed_key=lambda: key, future=None, key=key)
        for n in range(81):
            local = ('SSE.%06d' % n, '2026-10-23')
            worker.retry_at[local] = 2
            worker.rows[local] = dict(state='recovery_pending', recovery_status='source_local_incomplete')
        worker.producer.base.expected_minutes = lambda *args: [202610220931]
        worker.producer.recover_local_day = lambda *args: 0
        worker.producer.recover_source_day = lambda *args: 1
        worker.step()
        self.assertEqual(worker.rows[key]['state'], 'recovered')
        self.assertEqual(len(worker.retry_at), 81)

    def test_restart_closes_naturally_filled_window_without_qmt_request(self):
        worker, key = self.maintenance(lambda deadline: dict(state='idle'))
        worker.rows[key] = dict(state='observed_complete')
        worker.codes = {key[0]: key[0]}
        worker.jobs.clear()
        worker.queued.clear()
        worker._restore_pending_day(*key)
        worker.producer.base.expected_minutes = lambda *args: [202610220931]
        closed = []
        worker.producer.track_maintenance_day = lambda query, *, pending: closed.append(pending)
        worker.step()
        self.assertEqual(closed, [False])
        self.assertEqual(worker.rows[key]['state'], 'observed_complete')
        self.assertFalse(worker.queued)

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

    def test_qmt_completion_wakes_original_window_after_other_local_etf(self):
        worker, key = self.maintenance(lambda deadline: dict(state='idle'))
        now = [100.]
        worker.clock = lambda: now[0]
        worker.wall_clock = lambda: datetime(2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.producer.base = SimpleNamespace(expected_minutes=lambda symbol, day: [202610220931])
        entered = threading.Event()
        waited = []
        secret = b'fixture-authentication-only-12345'
        host = RetainedReadRuntime.__new__(RetainedReadRuntime)
        host._shutdown_state = {}
        host.max_frame, host.max_http_inflight = 65536, 4
        host.budget = SimpleNamespace(io_seconds=3)
        host.journal = self.fixture.journal
        host.host_instance_id = self.fixture.old['binding']['host_instance_id']
        host.require_http_credentials = lambda credentials: None
        app = TestClient(create_app(host, http_keys={'fixture': secret}))

        def wait_exchange(method, path, body, deadline):
            self.assertTrue(path.endswith('/' + self.rid + '/wait'))
            waited.append(path)
            stamp, nonce, digest = str(time.time()), str(uuid4()), bound.digest(body)
            headers = {'X-QMT-Key-Id': 'fixture', 'X-QMT-Timestamp': stamp, 'X-QMT-Nonce': nonce,
                       'X-QMT-Content-SHA256': digest, 'X-QMT-Signature':
                           sign_request(secret, method, path, stamp, nonce, digest)}
            entered.set()
            reply = app.post(path, content=body, headers=headers)
            return reply.status_code, reply.json()

        worker.completion = HistoryCompletion(SimpleNamespace(exchange=wait_exchange,
                                                               clock=time.monotonic, timeout=4))
        self.fixture.client.completion = worker.completion
        other = ('SSE.510300', key[1])
        worker.producer.recover_local_day = lambda query, grid, root: int(query['code'] == other[0].split('.')[1])
        worker.producer.recover_source_day = lambda query, grid: (
            self.reads.observe(self.record, self.save, time.monotonic() + 2) is not None)
        try:
            worker.jobs.append(other)
            worker.queued.add(other)
            worker.rows[other] = dict(state='missing')
            worker.step()
            self.assertTrue(entered.wait(2))
            self.assertEqual(worker.retry_at[key], 160.)
            now[0] += .05
            worker.step()
            self.assertEqual(worker.rows[other]['state'], 'recovered')
            self.assertEqual(worker.rows[key]['state'], 'recovery_pending')
            self.complete()
            self.assertTrue(worker.completion.event.wait(2))
            worker.step()  # 通知绕过未到期的60秒，也无需等待下一个维护节拍。
            self.assertEqual(worker.rows[key]['state'], 'recovered')
            self.assertTrue(decode(self.slot.read_bytes())['consumed'])
            self.assertEqual(len(waited), 1)
            self.assertEqual([path.rsplit('/', 1)[-1] for _, path in self.fixture.calls], ['lookup', 'consumed'])
        finally:
            self.fixture.journal.wake_closed()
            app.close()

    def test_local_priority_cache_rechecks_before_history_retry_delay(self):
        worker, key = self.maintenance(lambda deadline: dict(state='idle'))
        now = [100.]
        worker.clock = lambda: now[0]
        worker.wall_clock = lambda: datetime(2026, 10, 22, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.priority_symbols = {key[0]}
        worker.producer.base = SimpleNamespace(expected_minutes=lambda symbol, day: [202610220931])
        worker.producer.recover_local_day = lambda *args: int(now[0] >= 101)
        worker.step()
        self.assertEqual(worker.retry_at[key], 101.)
        now[0] = 101.
        worker.step()
        self.assertEqual(worker.rows[key]['state'], 'recovered')

    def test_local_priority_cache_backs_off_until_dat_grows(self):
        worker, key = self.maintenance(lambda deadline: dict(state='idle'))
        now = 100.
        worker.clock = lambda: now
        worker.wall_clock = lambda: datetime(
            2026, 10, 22, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.symbols = []
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.priority_symbols = {key[0]}
        minute = 202610220931
        worker.producer.base = SimpleNamespace(expected_minutes=lambda *args: list(range(minute, minute + 6)))
        counts = iter((0, 0, 5, 6))
        worker.producer.recover_local_day = lambda *args: next(counts)

        for now, count, delay in ((100., 0, 1.), (101., 0, 60.), (161., 5, 1.)):
            self.assertTrue(worker.step())
            self.assertEqual(worker.rows[key]['local_source_count'], count)
            self.assertEqual(worker.retry_at[key], now + delay)
        now = 162.
        self.assertTrue(worker.step())
        self.assertEqual(worker.rows[key]['state'], 'recovered')
        self.assertNotIn(key, worker.local_incomplete_counts)

    def test_historical_partial_scan_reuses_receipt_until_observation_changes(self):
        worker, key = self.maintenance(lambda deadline: dict(state='idle'))
        now = datetime(2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE)
        worker.wall_clock = now.timestamp
        worker.clock = lambda: 100.
        worker.c['local_qmt_dat_root'] = 'fixture'
        grid = [202610220931, 202610220932]
        worker.producer.base.expected_minutes = lambda *args: grid
        worker.producer.recover_local_day = lambda *args: 1
        worker.producer.recover_source_day = lambda *args: self.fail('稀疏历史日重复派发RPC')
        tracked = []
        worker.producer.track_maintenance_day = lambda query, *, pending: tracked.append(pending)
        worker.rows[key]['invalid_counter_count'] = 0
        worker.local_incomplete_counts[key] = 1
        next_key = ('SSE.510300', '2026-10-22')
        worker.jobs.append(next_key)
        worker.queued.add(next_key)
        worker.rows[next_key] = dict(state='missing', invalid_counter_count=0)
        self.assertTrue(worker.step())
        self.assertEqual(worker.next_step, 100.)
        self.assertEqual(tracked, [False])
        self.assertEqual(worker.rows[key]['state'], 'local_partial')
        self.assertEqual(worker.rows[key]['recovery_status'], 'source_local_incomplete')
        self.assertIsNone(worker.rows[key]['recovered_count'])
        self.assertNotIn(key, worker.retry_at)
        self.assertNotIn(key, worker.local_incomplete_counts)
        self.assertTrue(worker.step())
        self.assertEqual(worker.next_step, 101.)
        self.assertFalse(worker.queued)

        worker.symbols = [key[0]]
        worker.codes = {key[0]: 'SZSE.STK.000001'}
        worker.reader, worker.profile, worker.cycle = None, {}, 0
        worker.rows.clear()
        proof = dict(count=1, dat_stamp='fixture', grid_sha256='fixture')
        with patch.object(collection_maintenance, 'CollectionMinuteReader') as factory, \
                patch.object(worker.producer, 'observe_local_partial_day', side_effect=[proof, proof, None]) as observe:
            factory.return_value.read_day.return_value = dict(
                expected_minutes=grid, missing_minutes=grid, unexpected_minutes=[], bars=[])
            for previous in (None, proof, proof):
                worker._scan_coverage(worker.symbols, [key[1]], now, 'fixture')
                self.assertIs(observe.call_args.args[-1], previous)
                if observe.call_count <= 2:
                    self.assertFalse(worker.queued)
                    self.assertEqual(worker.rows[key]['state'], 'local_partial')
                    self.assertEqual(worker.rows[key]['missing_count'], len(grid))
                    self.assertEqual(worker.rows[key]['local_source_count'], 1)
        self.assertEqual(worker.queued, {key})
        self.assertEqual(tracked, [False, False, True])
        self.assertNotIn(key, worker.local_partial_proofs)

    def test_restored_sparse_window_checks_native_counters_before_closing(self):
        grid = [202610220931, 202610220932]
        for count, bars, error, configured, expected in (
                (1, [], None, True, 0), (1, [dict(minute=grid[0], volume=1, amount=-1)], None, True, 1),
                (1, [], OSError('reader unavailable'), True, None),
                (0, [], None, True, None), (1, [], None, False, None)):
            with self.subTest(count=count, configured=configured, expected=expected):
                worker, key = self.maintenance(lambda deadline: dict(state='idle'))
                worker.wall_clock = datetime(2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE).timestamp
                worker.c['local_qmt_dat_root'] = 'fixture'
                worker.__dict__.pop('reader', None)
                if configured:
                    worker.profile = {}
                    worker.codes = {key[0]: 'SZSE.STK.000001'}
                else:
                    worker.__dict__.pop('profile', None)
                    worker.__dict__.pop('codes', None)
                worker.restored_days.add(key)
                worker.producer.native_day_complete = lambda *args: False
                worker.producer.base.expected_minutes = lambda *args: grid
                worker.producer.recover_local_day = lambda *args: count
                with patch.object(collection_maintenance, 'CollectionMinuteReader') as factory, \
                        patch.object(worker.producer, 'track_maintenance_day') as track, \
                        patch.object(worker.producer, 'recover_source_day', create=True, return_value=2) as source:
                    read = factory.return_value.read_day
                    read.return_value, read.side_effect = dict(bars=bars), error
                    self.assertTrue(worker.step())
                    self.assertEqual(worker.rows[key].get('invalid_counter_count'), expected)
                    self.assertEqual(read.call_count, int(configured and count > 0))
                    if expected == 0:
                        track.assert_called_once_with(worker._day_query(key[0], grid), pending=False)
                        source.assert_not_called()
                    else:
                        source.assert_called_once_with(worker._day_query(key[0], grid), grid)
                        self.assertEqual(worker.rows[key]['state'], 'recovered')

    def test_missing_today_priority_window_allows_other_maintenance_work(self):
        calls = []

        def resume(deadline):
            calls.append('resume')
            return dict(state='pending')

        worker, routine = self.maintenance(resume)
        now = 100.
        worker.clock = lambda: now
        worker.wall_clock = lambda: datetime(
            2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        today = '2026-10-23'
        stalled, other = ('SZSE.159780', today), ('SSE.510300', today)
        worker.dates = (routine[1], today)
        worker._days = lambda unused: worker.dates
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.c['batch_size'] = 1
        worker.symbols = [stalled[0], other[0]]
        worker.codes = {symbol: symbol for symbol in worker.symbols}
        worker.priority_symbols = frozenset(worker.symbols)
        worker.profile = {}
        worker.reader = None
        worker.cycle = 0
        worker.priority_jobs.extend((stalled, other))
        worker.queued.update((stalled, other))
        worker.rows.update({key: dict(state='missing') for key in (stalled, other)})

        def expected_minutes(symbol, day):
            return [int(day.replace('-', '')) * 10000 + 931]

        worker.producer.base = SimpleNamespace(expected_minutes=expected_minutes)
        worker.producer.recover_local_day = lambda query, grid, root: int(
            query['from'] == 202610230931 and query['exchange'] + '.' + query['code'] == other[0])

        def recover_source(query, grid):
            calls.append(query['from'])
            return len(grid)

        worker.producer.recover_source_day = recover_source
        scans = []

        class Reader:
            def __init__(self, profile, selected):
                scans.extend(selected.values())

            def read_day(self, symbol, day, cutoff):
                grid = expected_minutes(symbol, day)
                return dict(expected_minutes=grid, missing_minutes=grid if (symbol, day) == stalled else [],
                            unexpected_minutes=[], bars=[])

            def close(self):
                pass

        with patch.object(collection_maintenance, 'CollectionMinuteReader', Reader):
            for now in (100., 101., 102., 103., 104.):
                self.assertTrue(worker.step())
            self.assertEqual(worker.retry_at, {stalled: 161.})
            now = 161.
            self.assertTrue(worker.step(source_ready=False))
        self.assertEqual(worker.retry_at, {stalled: 221.})
        self.assertFalse(worker.queued)
        self.assertEqual(worker.rows[other]['state'], 'recovered')
        self.assertEqual(worker.rows[routine]['state'], 'recovered')
        self.assertEqual(calls, ['resume', expected_minutes(*routine)[0]])
        self.assertEqual(scans, [*worker.symbols, stalled[0]])

    def test_due_local_retry_alternates_with_queued_windows(self):
        worker, stalled = self.maintenance(lambda deadline: dict(state='idle'))
        now = 100.
        worker.clock = lambda: now
        worker.wall_clock = lambda: datetime(
            2026, 10, 22, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.symbols = []
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.priority_symbols = {stalled[0]}
        minute = 202610220931
        worker.producer.base = SimpleNamespace(expected_minutes=lambda *args: list(range(minute, minute + 6)))
        calls = []

        def recover_local(query, grid, root):
            symbol = query['exchange'] + '.' + query['code']
            calls.append(symbol)
            return calls.count(symbol) - 1 if symbol == stalled[0] else len(grid)

        worker.producer.recover_local_day = recover_local
        self.assertTrue(worker.step(source_ready=False))
        queued = [('SSE.510300', stalled[1]), ('SSE.510500', stalled[1])]
        worker.jobs.extend(queued)
        worker.queued.update(queued)
        worker.rows.update({key: dict(state='missing') for key in queued})
        for now in (101., 102., 103., 104.):
            self.assertTrue(worker.step(source_ready=False))
        self.assertEqual(calls, [stalled[0], stalled[0], queued[0][0], stalled[0], queued[1][0]])
        self.assertFalse(worker.queued)

    def test_lost_completion_reply_is_recovered_on_first_original_retry(self):
        def interrupted(*args):
            raise SourcePending('notification connection ended')

        completion = HistoryCompletion(SimpleNamespace(exchange=interrupted, clock=time.monotonic, timeout=1))
        self.fixture.client.completion = completion
        with self.assertRaises(SourcePending):
            self.reads.observe(self.record, self.save, time.monotonic() + 2)
        self.assertTrue(completion.event.wait(2))
        self.assertEqual(completion.completed_key(), ('SZSE.000001', '2026-10-22'))
        completion.event.set()
        self.assertIsNone(completion.completed_key())
        self.complete()
        reply = self.reads.observe(self.record, self.save, time.monotonic() + 2)
        self.assertTrue(reply['ok'])
        self.assertEqual([path.rsplit('/', 1)[-1] for _, path in self.fixture.calls],
                         ['lookup', 'lookup', 'consumed'])

    def test_proxy_retirement_cancels_pending_notification_before_waiting_for_calls(self):
        entered, cancelled = threading.Event(), threading.Event()

        def request(message):
            entered.set()
            self.assertTrue(cancelled.wait(2))
            return message

        runtime = SimpleNamespace(connection_ended=False, request=request,
            cancel_read_waits=cancelled.set, request_close=lambda: None, close=lambda deadline: None,
            closed_complete=True, io_resources_closed=True)
        service = ReconnectingReadService.__new__(ReconnectingReadService)
        service._condition = threading.Condition()
        service._configuration = b'{}'
        service._close_deadline = None
        service._shutdown_state = {}
        service._failure = None
        service._active = 0
        service.poll_seconds = .05
        service._admitting = True
        service._runtime = runtime
        service._wake = threading.Event()
        service.connected = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as executor:
            result = executor.submit(service.request, 'original')
            self.assertTrue(entered.wait(2))
            self.assertTrue(service._retire(runtime, time.monotonic() + 1))
            self.assertEqual(result.result(1), 'original')
        self.assertIsNone(service._runtime)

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

    def test_notified_rpc_alternates_with_queued_local_windows(self):
        worker, notified_key = self.maintenance(lambda deadline: dict(state='idle'))
        now = 100.
        worker.clock = lambda: now
        worker.wall_clock = lambda: datetime(
            2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.symbols = []
        worker.c['local_qmt_dat_root'] = 'fixture'
        queued = [('SSE.510300', '2026-10-22'), ('SSE.510500', '2026-10-22')]
        worker.jobs.clear()
        worker.queued.clear()
        worker.jobs.extend(queued)
        worker.queued.update(queued)
        worker.rows.update({key: dict(state='missing') for key in (notified_key, *queued)})
        worker.retry_at = {notified_key: 200.}
        ready_queue = [notified_key]
        worker.completion = SimpleNamespace(
            completed_key=lambda: ready_queue.pop(0) if ready_queue else None,
            future=None,
            key=notified_key,
        )
        worker.producer.base = SimpleNamespace(expected_minutes=lambda *args: [202610220931])
        calls = []

        def recover_local(query, grid, root):
            symbol = query['exchange'] + '.' + query['code']
            calls.append(('local', symbol))
            return len(grid) if symbol != notified_key[0] else 0

        def recover_source(query, grid):
            symbol = query['exchange'] + '.' + query['code']
            calls.append(('source', symbol))
            raise SourcePending('next page pending')

        worker.producer.recover_local_day = recover_local
        worker.producer.recover_source_day = recover_source
        worker.prefer_retry = False
        worker.step(source_ready=True)
        self.assertEqual(worker.notified_key, notified_key)
        self.assertEqual(calls, [('local', queued[0][0])])
        worker.step(source_ready=True)
        self.assertIsNone(worker.notified_key)
        self.assertEqual(calls[-1], ('source', notified_key[0]))
        ready_queue.append(notified_key)
        worker.step(source_ready=True)
        self.assertEqual(worker.notified_key, notified_key)
        self.assertEqual(calls[-1], ('local', queued[1][0]))
        worker.step(source_ready=True)
        self.assertEqual(calls[-1], ('source', notified_key[0]))
        self.assertFalse(worker.queued)

    def test_cycle_one_local_backlog_throttles_redundant_scan_and_resume(self):
        resume_calls = []
        worker, first = self.maintenance(
            lambda deadline: resume_calls.append(deadline) or dict(state='scanning', scanned_windows=1))
        now = 100.
        worker.clock = lambda: now
        worker.wall_clock = lambda: datetime(
            2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.c['batch_size'] = 2
        worker.c['retry_seconds'] = 60.
        worker.symbols = ['SSE.510300', 'SSE.510500']
        worker.codes = {symbol: symbol for symbol in worker.symbols}
        worker.priority_symbols = frozenset()
        worker.profile = {}
        worker.reader = None
        worker.cycle = 1
        queued = [first, ('SSE.510300', first[1]), ('SSE.510500', first[1])]
        worker.jobs.clear()
        worker.queued.clear()
        worker.jobs.extend(queued)
        worker.queued.update(queued)
        worker.rows.update({key: dict(state='missing') for key in queued})
        minute = 202610220931
        worker.producer.base = SimpleNamespace(expected_minutes=lambda *args: [minute])
        worker.producer.recover_local_day = lambda query, grid, root: len(grid)
        scans = []

        class Reader:
            def __init__(self, profile, selected):
                scans.extend(selected.values())

            def read_day(self, symbol, day, cutoff):
                return dict(expected_minutes=[minute], missing_minutes=[], unexpected_minutes=[],
                            bars=[dict(minute=minute, volume=1, amount=1)])

            def close(self):
                pass

        with patch.object(collection_maintenance, 'CollectionMinuteReader', Reader):
            for _ in range(3):
                self.assertTrue(worker.step(source_ready=True))
                now = worker.next_step
            self.assertEqual(len(scans), 2)
            self.assertEqual(len(resume_calls), 1)
            self.assertFalse(worker.queued)
            self.assertTrue(worker.step(source_ready=True))
            self.assertEqual(len(scans), 4)
            self.assertEqual(len(resume_calls), 2)

    def test_scan_reuses_closed_day_expected_minutes_without_reopening_reader(self):
        worker, first = self.maintenance(lambda deadline: dict(state='none'))
        now = 100.
        worker.cycle = 0
        worker.clock = lambda: now
        worker.wall_clock = lambda: datetime(
            2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.jobs.clear()
        worker.queued.clear()
        worker.rows.clear()
        worker.dates = ('2026-10-22', '2026-10-23')
        worker.symbols = ['SSE.510300']
        worker.codes = {'SSE.510300': 'SSE.ETF.510300'}
        worker.priority_symbols = frozenset()
        worker.profile = {}
        worker.reader = None
        expected_calls = []
        closed_grid = [202610220931, 202610220932]
        today_grid = [202610230931]
        worker.producer.base = SimpleNamespace(
            expected_minutes=lambda sym, day: expected_calls.append((sym, day)) or (
                today_grid if day == '2026-10-23' else closed_grid))
        worker.producer.observe_local_partial_day = lambda *args, **kwargs: None
        worker.producer.track_maintenance_day = lambda *args, **kwargs: None
        worker.producer.recover_local_day = lambda query, grid, root: len(grid)

        class Reader:
            def __init__(self, profile, selected):
                pass

            def read_day(self, code, day, cutoff):
                grid = closed_grid if day == '2026-10-22' else today_grid
                return dict(expected_minutes=grid, missing_minutes=grid, unexpected_minutes=[], bars=[])

            def close(self):
                pass

        with patch.object(collection_maintenance, 'CollectionMinuteReader', Reader):
            scan_now = datetime(2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE)
            worker._scan_coverage(['SSE.510300'], worker.dates, scan_now, 'fixture')
        self.assertEqual(worker.expected_day_grids[('SSE.510300', '2026-10-22')], closed_grid)
        self.assertNotIn(('SSE.510300', '2026-10-23'), worker.expected_day_grids)
        self.assertEqual(expected_calls, [('SSE.510300', '2026-10-23')])
        expected_calls.clear()
        worker.next_scan_at = now + 60.
        worker.next_resume_at = now + 60.
        self.assertTrue(worker.step(source_ready=True))
        self.assertEqual(expected_calls, [])
        now = worker.next_step
        self.assertTrue(worker.step(source_ready=True))
        self.assertEqual(expected_calls, [('SSE.510300', '2026-10-23')])

    def test_backpressure_with_local_backlog_does_not_sleep_interval(self):
        worker, first = self.maintenance(lambda deadline: dict(state='none'))
        now = 100.
        worker.clock = lambda: now
        worker.wall_clock = lambda: datetime(
            2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.symbols = ['SSE.510300', 'SZSE.000001']
        worker.codes = {s: s for s in worker.symbols}
        worker.priority_symbols = frozenset()
        worker.profile = {}
        worker.reader = None
        second = ('SSE.510300', first[1])
        worker.jobs.clear()
        worker.queued.clear()
        worker.jobs.append(second)
        worker.queued.add(second)
        worker.retry_at = {first: now}
        worker.prefer_retry = True
        worker.rows[first] = dict(state='missing')
        worker.rows[second] = dict(state='missing')
        worker.expected_day_grids[first] = [202610220931]
        worker.next_scan_at = now + 60.
        worker.next_resume_at = now + 60.
        worker.producer.base = SimpleNamespace(expected_minutes=lambda *args: [202610220931])
        worker.producer.recover_local_day = lambda query, grid, root: 0

        def raise_budget(query, grid):
            raise SourcePreparationBudget('busy')

        worker.producer.recover_source_day = raise_budget
        self.assertTrue(worker.step(source_ready=True))
        self.assertEqual(worker.rows[first]['recovery_status'], 'Backpressure')
        self.assertEqual(worker.next_step, now)

    def test_read_limits_allocation_to_observed_file_size(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[3]) as temporary:
            target = Path(temporary) / 'receipt.json'
            payload = b'{"ok":true}'
            target.write_bytes(payload)
            read_sizes = []
            real_open = Path.open

            class TrackedStream:
                def __init__(self, inner):
                    self._inner = inner

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, *args):
                    return self._inner.__exit__(*args)

                def fileno(self):
                    return self._inner.fileno()

                def read(self, size=-1):
                    read_sizes.append(size)
                    return self._inner.read(size)

            with patch.object(Path, 'open', lambda p, *a, **kw: TrackedStream(real_open(p, *a, **kw))):
                raw = quote_collection_service._read(target, 8388608)
            self.assertEqual(raw, payload)
            self.assertEqual(read_sizes, [len(payload) + 1])
            with self.assertRaises(ValueError):
                quote_collection_service._read(target, len(payload) - 1)

    def test_cold_retries_are_throttled_while_local_backlog_drains(self):
        worker, first = self.maintenance(lambda deadline: dict(state='none'))
        now = 100.
        worker.cycle = 1
        worker.clock = lambda: now
        worker.wall_clock = lambda: datetime(
            2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.c['retry_seconds'] = 60.
        worker.priority_symbols = frozenset()
        worker.profile = {}
        worker.reader = None
        worker.next_scan_at = now + 300.
        worker.next_resume_at = now + 300.
        worker.notified_key = None
        worker.prefer_retry = True
        cold_keys = [('SSE.000815', first[1]), ('SSE.000820', first[1]), ('SSE.000908', first[1])]
        local_keys = [('SSE.510300', first[1]), ('SSE.510500', first[1]), ('SSE.588000', first[1])]
        worker.jobs.clear()
        worker.queued.clear()
        worker.jobs.extend(local_keys)
        worker.queued.update(local_keys)
        worker.retry_at = {k: now for k in cold_keys}
        for k in cold_keys + local_keys:
            worker.rows[k] = dict(state='missing')
        worker.producer.base = SimpleNamespace(expected_minutes=lambda *args: [202610220931])
        calls = []

        def recover_local(query, grid, root):
            symbol = query['exchange'] + '.' + query['code']
            calls.append(('local', symbol))
            return len(grid) if (symbol, first[1]) in local_keys else 0

        def recover_source(query, grid):
            symbol = query['exchange'] + '.' + query['code']
            calls.append(('source', symbol))
            raise SourcePending('pending')

        worker.producer.recover_local_day = recover_local
        worker.producer.recover_source_day = recover_source

        # Step 1: 1 cold retry runs, then sets next_cold_retry_at = now + 60
        for _ in range(4):
            self.assertTrue(worker.step(source_ready=True))
            now = worker.next_step
        # Expect: 1 cold retry + 3 consecutive local windows, with 0 extra cold retries in between
        self.assertEqual([c for c in calls if c[0] == 'source'], [('source', 'SSE.000815')])
        self.assertEqual(worker.queued, set())
        self.assertEqual(worker.next_cold_retry_at, 0.)
        # Step 5: once queue is empty, remaining cold retries resume immediately
        self.assertTrue(worker.step(source_ready=True))
        self.assertEqual(calls[-1], ('source', 'SSE.000820'))

    def test_throttled_scan_at_cursor_zero_skips_redundant_metadata_refresh(self):
        worker, first = self.maintenance(lambda deadline: dict(state='none'))
        now = 100.
        worker.cursor = 0
        worker.cycle = 1
        worker.clock = lambda: now
        worker.wall_clock = lambda: datetime(
            2026, 10, 23, 16, tzinfo=collection_maintenance.ZONE).timestamp()
        worker.c['local_qmt_dat_root'] = 'fixture'
        worker.c['retry_seconds'] = 60.
        worker.symbols = ['SSE.510300']
        worker.codes = {'SSE.510300': 'SSE.ETF.510300'}
        worker.priority_symbols = frozenset()
        worker.profile = {}
        worker.reader = None
        worker.next_scan_at = now + 300.
        worker.next_resume_at = now + 300.
        queued = [first, ('SSE.510300', first[1])]
        worker.jobs.clear()
        worker.queued.clear()
        worker.jobs.extend(queued)
        worker.queued.update(queued)
        worker.rows.update({key: dict(state='missing') for key in queued})
        refresh_calls = []
        worker._refresh_metadata = lambda: refresh_calls.append(now) or True
        worker.producer.base = SimpleNamespace(expected_minutes=lambda *args: [202610220931])
        worker.producer.recover_local_day = lambda query, grid, root: len(grid)
        for _ in range(2):
            self.assertTrue(worker.step(source_ready=True))
            now = worker.next_step
        self.assertEqual(refresh_calls, [])
        self.assertFalse(worker.queued)
        with patch.object(collection_maintenance, 'CollectionMinuteReader', lambda *args: SimpleNamespace(
                read_day=lambda *a: dict(expected_minutes=[202610220931], missing_minutes=[], unexpected_minutes=[],
                                         bars=[dict(minute=202610220931, volume=1, amount=1)]),
                close=lambda: None)):
            self.assertTrue(worker.step(source_ready=True))
        self.assertEqual(len(refresh_calls), 1)


if __name__=='__main__':unittest.main()
