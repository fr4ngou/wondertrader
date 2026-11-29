"""闭合日恢复与逐段来源回归；原生/真实来源另由实际模块主链验收。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / 'integrations'), str(ROOT / 'connectors/qmt_shm/agent'),
               str(ROOT / 'connectors/qmt_shm/host'), str(ROOT / 'apps/wt_runtime')]

from integrations.guanheng.source_history_selection import select_sources, SourceSelectionConflict
from integrations.guanheng.recovered_history import RecoveredSourceMarket
from integrations.guanheng.source_history_repository import PreparedHistoryBudget, PreparedHistoryRepository
from integrations.guanheng.collection_coverage import CollectionCoverage
from guanheng_market_client import API_VERSION
from guanheng_market_client.exchange_calendar import official_calendar, CalendarFailure


def data(version, quantities):
    metadata = dict(source=dict(provider='Qmt', instance_id='fixture', session_id='fixture', generation=1),
        qualification='DevelopmentVerified', dataset_version=version, source_license='synthetic-fixture',
        adjustment='none', factor_version='', minute_boundary='right', timezone='Asia/Shanghai',
        content_id=hashlib.sha256(version.encode()).hexdigest(), value_semantics='source',
        timestamp_semantics='source_label', price_unit='unknown', volume_unit='unknown', amount_unit='unknown')
    bars = [dict(symbol='SSE.510300', minute=minute, open=1., high=1., low=1., close=1.,
                 volume=float(volume), amount=float(volume)) for minute, volume in quantities]
    return dict(metadata=metadata, bars=bars, coverage='Unknown', missing_minutes=[],
                selection=dict(period_minutes=1, limit=10))


class RecoverySelectionTests(unittest.TestCase):
    def setUp(self):
        self.query = dict(exchange='SSE', code='510300', **{'from':202611030931, 'to':202611040932}, limit=10)
        self.raw = data('writer', [(202611030932, 30), (202611040931, 4)])
        self.recovered = data('source-day', [(202611030931, 10), (202611030932, 20)])
        self.preferences = [dict(**{'from':202611030931, 'to':202611031500}, dataset_version='source-day')]

    def test_gap_only_conflicts_with_cumulative_boundary(self):
        with self.assertRaises(SourceSelectionConflict):
            select_sources([self.recovered, self.raw], self.query)

    def test_sparse_local_source_only_fills_missing_minutes(self):
        value = select_sources([self.raw], self.query, fallback=[self.recovered])
        self.assertEqual([row['volume'] for row in value['bars']], [10., 30., 4.])
        self.assertEqual([part['metadata']['dataset_version'] for part in value['provenance']],
                         ['source-day', 'writer'])

    def test_complete_day_selection_removes_accumulated_boundary_without_double_count(self):
        value = select_sources([self.recovered, self.raw], self.query, preferred_ranges=self.preferences)
        self.assertEqual([r['volume'] for r in value['bars']], [10., 20., 4.])
        self.assertEqual([p['metadata']['dataset_version'] for p in value['provenance']], ['source-day', 'writer'])
        self.assertEqual(sum(r['volume'] for r in value['bars'][:2]), 30.)
        self.assertEqual(self.raw['bars'][0]['volume'], 30.)

    def test_reselect_mixed_data_preserves_leaf_metadata(self):
        mixed = select_sources([self.recovered, self.raw], self.query, preferred_ranges=self.preferences)
        selected = select_sources([mixed], self.query, preferred_ranges=self.preferences)
        self.assertEqual(selected, mixed)

    def test_two_complete_versions_remain_explicit_conflict(self):
        preferences = self.preferences + [dict(self.preferences[0], dataset_version='other-day')]
        with self.assertRaises(SourceSelectionConflict):
            select_sources([self.recovered], self.query, preferred_ranges=preferences)

    def test_known_sparse_window_survives_older_receipt_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = PreparedHistoryRepository(directory, 'fixture', 'fixture', 20, partitioned=True)
            day = dict(self.query, **{'from': 202611030931, 'to': 202611031500})
            old = dict(day, **{'from': 202611020931, 'to': 202611021500})
            key, current = repository.directory(day)
            _, older = repository.directory(old)
            for path in (older, current):
                path.mkdir(parents=True)
                (path / 'receipt.json').write_bytes(b'1234')
            state = dict(query=day, published=None, local_partials=[{'count': 239}])
            for request in (day, dict(day, **{'from': 202611031458})):
                def read(path, unused_query, deadline, budget, clock):
                    if path == older:
                        raise PreparedHistoryBudget('unrelated older receipt')
                    return state if path == current else None

                with patch.object(repository, 'directories', return_value=iter((older, current))), \
                        patch.object(repository, '_read_receipt', side_effect=read):
                    exhausted = Mock()
                    candidates, unused = repository.find(request, None, deadline=1, byte_budget=[8],
                        clock=lambda: 0, covering_window=lambda query: day, on_unavailable=exhausted)
                    self.assertEqual(candidates, [(key, state)])
                    exhausted.assert_called_once()

    def test_bad_published_day_leaves_other_days_and_original_rows_readable(self):
        market = RecoveredSourceMarket.__new__(RecoveredSourceMarket)
        market.owner, market.closed = threading.get_ident(), False
        market.clock, market.maximum = lambda: 0, 65536
        market.producer = {'preparation': {'timeout_seconds': 2, 'max_bytes': 1024}}
        market.base, market.repository, market.reader = Mock(), Mock(), Mock()
        market.repository.root.exists.return_value = False
        other = data('other-recovery', [(202611040932, 5)])
        bad = ('older', dict(query={'from': 202611030931, 'to': 202611031500},
            published={'reconciled_day': self.preferences[0]}))
        healthy = ('newer', dict(query={'from': 202611040931, 'to': 202611041500}, published={}))
        market.repository.find.return_value = [bad, healthy], {}
        market.reader.batches.side_effect = [FileNotFoundError('older archive disappeared'), [other]]
        original = dict(api_version=API_VERSION, status=dict(code='Unavailable', reason='fixture'), data={})
        market.base.source_batches.return_value = original, [self.raw]
        request = dict(api_version=API_VERSION, action='history.source-query', request=self.query)
        reply = market.call(request)
        self.assertEqual(reply['status']['code'], 'Ok')
        self.assertEqual([item['minute'] for item in reply['data']['bars']],
                         [202611030932, 202611040931, 202611040932])
        self.assertEqual(reply['data']['observation']['state'], 'Partial')
        self.assertIn('20261103', reply['data']['observation']['reason'])

    def test_recovery_receipt_budget_preserves_only_verified_native_rows(self):
        market = RecoveredSourceMarket.__new__(RecoveredSourceMarket)
        market.owner = threading.get_ident()
        market.closed = False
        market.clock = lambda: 0
        market.maximum = 65536
        market.producer = {'preparation': {'timeout_seconds': 2, 'max_bytes': 1024}}
        market.base = Mock()
        market.reader = Mock()
        market.repository = Mock()
        market.repository.root.exists.return_value = False
        market.repository.find.side_effect = PreparedHistoryBudget('source registry bytes')
        request = dict(api_version=API_VERSION, action='history.source-query', request=self.query)
        original = dict(api_version=API_VERSION, status=dict(code='Unavailable', reason='fixture'), data={})
        market.base.source_batches.return_value = original, [self.raw]

        response = market.call(request)
        self.assertEqual(response['status']['code'], 'Ok')
        selected = response['data']
        self.assertEqual(selected['bars'], self.raw['bars'])
        self.assertEqual(selected['metadata'], self.raw['metadata'])
        self.assertEqual(selected['coverage'], 'Unknown')
        self.assertEqual(selected['observation']['state'], 'Partial')
        self.assertEqual(selected['observation']['preparation_state'], 'Budget')
        self.assertEqual(selected['observation']['selected_rows'], 2)
        market.reader.batches.assert_not_called()

        market.base.source_batches.return_value = original, []
        self.assertEqual(market.call(request)['status']['code'], 'Unavailable')
        market.base.source_batches.return_value = original, [self.raw, self.recovered]
        self.assertEqual(market.call(request)['status']['code'], 'Conflict')
        market.repository.find.side_effect = ValueError('invalid receipt identity')
        market.base.source_batches.return_value = original, [self.raw]
        self.assertEqual(market.call(request)['data']['bars'], self.raw['bars'])


class SharedCalendarTests(unittest.TestCase):
    def test_original_digest_and_closure_rules_remain_identical(self):
        days = ['2026-11-02', '2026-11-03', '2026-11-04', '2026-11-05', '2026-11-06']
        encode = lambda v: json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        configuration = dict(id='fixture', coverage_start='2026-11-01', coverage_end='2026-11-08',
            verified_through='2026-11-08', closed_dates=[], method='synthetic-fixture', evidence=[],
            verified_open_dates_sha256=hashlib.sha256(encode(days)).hexdigest())
        rows, metadata = official_calendar(configuration)
        self.assertEqual([r['date'] for r in rows if r['is_open']], days)
        self.assertEqual(metadata['version'], hashlib.sha256(encode(configuration)).hexdigest())
        broken = deepcopy(configuration); broken['closed_dates'] = ['2026-11-03']
        with self.assertRaises(CalendarFailure):
            official_calendar(broken)


class QuoteCoverageTests(unittest.TestCase):
    def test_original_integral_float_timestamp_remains_accepted(self):
        coverage = CollectionCoverage(['510300.SH'])
        coverage.accept({'510300.SH': {'time': 1793775600000.0}}, 1793775601.)
        value = coverage.snapshot(1793775602.)['symbols'][0]
        self.assertEqual(value['source_time_ms'], 1793775600000)
        self.assertEqual(value['delivered_ticks'], 1)
        self.assertEqual(value['quote_state'], 'observed_today')

    def test_invalid_batch_does_not_partially_advance_time_projection(self):
        coverage = CollectionCoverage(['510300.SH', '510500.SH'])
        with self.assertRaises(ValueError):
            coverage.accept({'510300.SH': {'time': 1793775600000}, '510500.SH': {'time': float('nan')}}, 1793775601.)
        self.assertTrue(all(row['source_time_ms'] is None for row in coverage.snapshot(1793775602.)['symbols']))


class ControlPublicationTests(unittest.TestCase):
    def test_stop_final_name_stays_absent_until_complete_file_is_closed(self):
        from integrations.guanheng import collection_role
        # 重现创建文件已可见、正文只写一半且句柄仍打开的窗口，最终STOP不能提前可见。
        parent = Path('E:/workspace/wondertrader-qa/minute-collection-regressions')
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=parent) as root:
            target = Path(root) / 'STOP.json'
            entered, release = threading.Event(), threading.Event()
            failures = []
            def partial(path, raw):
                with Path(path).open('xb') as stream:
                    stream.write(raw[:5]); stream.flush(); entered.set()
                    if not release.wait(5):
                        raise TimeoutError('fixture publication gate')
                    stream.write(raw[5:])
            def publish():
                try:
                    collection_role._publish_control(target, dict(schema='fixture', control_id='fixture'))
                except BaseException as error:
                    failures.append(error)
            with patch.object(collection_role, 'write_private_new', partial):
                thread = threading.Thread(target=publish); thread.start()
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertFalse(target.exists())
                finally:
                    release.set(); thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(collection_role.load_stop(target), dict(schema='fixture', control_id='fixture'))


if __name__ == '__main__':
    unittest.main()
