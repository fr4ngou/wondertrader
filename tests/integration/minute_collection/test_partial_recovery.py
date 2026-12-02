"""部分/空来源经原窗口继续恢复；可选固定原生制品跑Importer与标准Reader。

MCC_NATIVE_FIXTURE显式指向已验证producer.json；测试只读该配置，工作区始终另建E盘。
来源传输由可控替身承担，持久窗口、导入、原生读取和最终来源选择使用正式实现。
"""
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys
import struct
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / 'integrations'), str(ROOT / 'connectors/qmt_shm/agent'),
               str(ROOT / 'connectors/qmt_shm/host'), str(ROOT / 'apps/wt_runtime')]
from integrations.guanheng import source_history_preparation as preparation
from guanheng_market_client import API_VERSION


class LocalMinuteFragmentTests(unittest.TestCase):
    def test_local_fragment_keeps_valid_minutes_around_an_invalid_row_and_a_gap(self):
        from integrations.guanheng import qmt_local_dat as dat

        grid = [202611260931, 202611260932, 202611260933, 202611260934]
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            path = cache / 'SH' / '60' / '510300.DAT'
            path.parent.mkdir(parents=True)
            with path.open('wb') as stream:
                stream.write(dat.MAGIC)
                for minute, volume in ((grid[0], 42), (grid[1], -1), (grid[3], 45)):
                    record = bytearray(dat.RECORD_BYTES)
                    struct.pack_into('<I4I', record, 0, int(preparation.stamp(minute).timestamp()), 4000, 4010, 3980, 3990)
                    struct.pack_into('<i4xq', record, 24, volume, 167)
                    stream.write(record)
            rows, digest = dat.read_minute_grid(cache, '510300.SH', grid, check=lambda: None)
            self.assertEqual([row[0] for row in rows],
                             [int(preparation.stamp(minute).timestamp()) * 1000 for minute in (grid[0], grid[3])])
            self.assertEqual(digest, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_appending_a_later_trading_day_keeps_selected_bytes_valid(self):
        from integrations.guanheng import qmt_local_dat as dat

        def bar(label):
            raw = bytearray(dat.RECORD_BYTES)
            struct.pack_into('<I4I', raw, 0, int(preparation.stamp(label).timestamp()), 4000, 4010, 3980, 3990)
            struct.pack_into('<i4xq', raw, 24, 42, 167)
            return bytes(raw)

        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            file = cache / 'SH' / '60' / '510300.DAT'
            file.parent.mkdir(parents=True)
            grid = [202611260931, 202611260932]
            file.write_bytes(dat.MAGIC + b''.join(bar(label) for label in grid))
            expected = dat.read_minute_grid(cache, '510300.SH', grid, check=lambda: None)
            decode = dat._record_values

            def append_once(raw, offset):
                if offset == 0:
                    with file.open('ab') as stream:
                        stream.write(bar(202611270931))
                return decode(raw, offset)

            with patch.object(dat, '_record_values', side_effect=append_once):
                actual = dat.read_minute_grid(cache, '510300.SH', grid, check=lambda: None)
            self.assertEqual(actual, expected)


class SourceFixture:
    """同一来源逐步补齐；时间可推进，模拟未知读仍持有原请求身份。"""
    def __init__(self):
        self.now = 1000.  # 本机启动秒；重建业务对象继续使用同一时钟。
        self.uptime = self
        self.rows = []  # 当前来源可读原值，按Source毫秒时间排序。
        self.download_rows = None  # 配置时模拟下载把完整分钟写入来源缓存。
        self.pending_once = False  # 下一次新读取在保存身份后返回未知。
        self.expired_read_id = None  # Host 明确回复已到期且无可领取结果的原分页。
        self.hold_pending = True  # 故障窗口持续至业务对象重建，期间只核原请求。
        self.pending_ids = []  # 已发生未知结果的原读取UUID，供恢复核验。
        self.observed_ids = []  # 每次观察使用的原读取UUID。
        self.prepares = 0  # 实际准备调用计数，后继只读须保持一次。
        limits = dict(max_rows=2000, max_calendar_days=3)
        self.metadata = dict(binding=dict(host_instance_id='synthetic-recovery'),
            profile=dict(operation_profiles={'market.history_1m':dict(limits=limits)}),
            limits=dict(max_request_bytes=65536, max_result_bytes=524288))

    def seconds(self):
        return self.now

    def binding(self, deadline):
        return deepcopy(self.metadata)

    def rpc_budget(self, seconds):
        return nullcontext()

    def prepare_arguments(self, symbol, start, end, metadata, deadline):
        return dict(symbol=symbol, period='1m', start_time=start, end_time=end)


class ReadFixture:
    """观察结果存回正式窗口收据；重建后仍核同一UUID及已完成结果。"""
    def __init__(self, source, root, *, retained):
        self.source = source

    def plan(self, operation, arguments, metadata, deadline, directory):
        return dict(request=dict(operation_id=operation, arguments=arguments, request_id=str(uuid4())),
            binding=deepcopy(metadata['binding']), profile=deepcopy(metadata['profile']),
            limits=deepcopy(metadata['limits']), result=None, attempted=False)

    def saved_reply(self, record):
        return record['result']

    def compact_capture(self, capture):
        # 替身只投影结果，没有独立原保留文件。
        pass

    def can_replace_local_plan(self, record):
        return not record['attempted'] and record['request']['request_id'] is None

    def observe(self, record, save, deadline):
        source = self.source
        rid = record['request']['request_id']; source.observed_ids.append(rid)
        if rid is not None and rid == source.expired_read_id:
            record['read_end'] = preparation.READ_TICKET_ENDED
            save()
            raise preparation.SourcePending(preparation.READ_TICKET_ENDED)
        if record['result'] is not None:
            return record['result']
        if rid in source.pending_ids and source.hold_pending:
            raise preparation.SourcePending('fixture original read remains unknown')
        if not record['attempted']:
            record['attempted'] = True; save()
            if source.pending_once:
                source.pending_once = False; source.pending_ids.append(rid)
                raise preparation.SourcePending('fixture original read outcome unknown')
        request = record['request']
        if rid is None:
            request['request_id'] = str(uuid4())
        if request['operation_id'] == 'market.history_prepare':
            source.prepares += 1
            if source.download_rows is not None:
                source.rows = source.download_rows
            result = dict(ok=True, data={})
        else:
            args = request['arguments']
            result = dict(ok=True, data=dict(schema_version='qmt.history-1m.v1', symbol=args['symbol'],
                period='1m', start_time=args['start_time'], end_time=args['end_time'], max_rows=args['max_rows'],
                rows=deepcopy(source.rows), coverage='unknown',
                source_options=dict(dividend_type='none', fill_data=False, subscribe=False)))
        record['result'] = result; save()
        return result


class FollowupClockTests(unittest.TestCase):
    def test_uptime_reversal_after_recording_attempt_sends_no_source_read(self):
        source = SourceFixture()
        settings = dict(interval_seconds=60, total_seconds=86400, max_attempts=15, rpc_timeout_seconds=10)
        tracking = preparation.followup.initial(settings, source.now, 1700001000)
        original_deadline = tracking['deadline_ms']
        preparation.followup.admit(tracking, settings, source.now + 61)
        tracking['reads'].append(dict(capture=None, verified=False, empty=False))
        source.now = 10  # 原额度落盘后重启，新的运行计时还没有到原水位。
        market = preparation.SourcePreparingMarket.__new__(preparation.SourcePreparingMarket)
        market.source = source
        market.closed_day_recovery = True
        market.follow = settings
        market.clock = source.seconds
        state = dict(follow_up=tracking, before=dict(binding=source.metadata['binding']), after=None)
        first = preparation.stamp(202611030931)
        last = preparation.stamp(202611031500)

        with patch.object(market, '_reads', side_effect=AssertionError('source read attempted')) as reads, \
                patch.object(market, '_save') as save:
            for _ in range(2):
                with self.assertRaisesRegex(preparation.SourcePreparationBudget, 'uptime moved backward'):
                    market._continue_readback(state, Path('unused'), '510300.SH', first, last, source.now + 10)
            reads.assert_not_called()
            save.assert_called_once()
        self.assertEqual(tracking['runs'], 1)
        self.assertEqual(tracking['deadline_ms'], original_deadline)


@unittest.skipUnless(os.environ.get('MCC_NATIVE_FIXTURE'), 'requires explicit fixed native fixture')
class NativePartialRecoveryTests(unittest.TestCase):
    def test_closed_day_advances_even_when_old_receipts_exhaust_selection_budget(self):
        from integrations.guanheng.recovered_history import RecoveredSourceMarket

        parent = Path('E:/workspace/wondertrader-qa/minute-collection-regressions')
        parent.mkdir(parents=True, exist_ok=True)
        configuration = json.loads(Path(os.environ['MCC_NATIVE_FIXTURE']).read_bytes())
        source = SourceFixture()
        wall_offset = 0
        with tempfile.TemporaryDirectory(dir=parent) as root:
            root = Path(root)
            configuration['preparation'].update(workspace=str(root / 'recovery'), max_bytes=180000)
            declaration = root / 'producer.json'
            declaration.write_bytes(preparation.canonical(configuration))
            with patch.object(preparation, 'BoundHistorySource', return_value=source), \
                    patch.object(preparation, 'HistoryReadOperations', ReadFixture):
                market = preparation.SourcePreparingMarket(configuration, wall_clock=lambda: 1700000000 + source.now + wall_offset)
            try:
                grid = market.base.expected_minutes('SSE.510300', '2026-11-03')
                self.assertEqual(len(grid), 240)
                query = dict(exchange='SSE', code='510300', **{'from': grid[0], 'to': grid[-1]}, limit=len(grid))
                for shift in (10000, 20000):
                    old_query = dict(query, **{'from': query['from'] - shift, 'to': query['to'] - shift})
                    _, directory, state = market._state(old_query)
                    state['fixture_padding'] = 'x' * 100000
                    market._save(directory, state)
                complete = [dict(time=int(preparation.stamp(label).timestamp() * 1000),
                    open=4., high=4.01, low=3.99, close=4., volume=100., amount=400.) for label in grid]
                source.rows = complete[:-1]
                request = dict(api_version=API_VERSION, action='history.source-query', request=query)
                # 通用读口组装多个范围时会触及额度，维护推进只需要目标日自己的收据。
                with self.assertRaises(preparation.SourcePreparationBudget):
                    market._registered_windows(request, market.repository.directory(query)[0],
                        market.clock() + market.c['timeout_seconds'], [market.c['max_bytes']])
                self.assertEqual(market.recover_source_day(query, grid), 0)
                _, directory, partial = market._state(query)
                self.assertEqual(partial['published']['count'], len(grid) - 1)
                # 生产旧收据已经把挂钟偏移固化为停止原因。保留窗口与原下载身份。
                partial['follow_up']['stopped_reason'] = 'follow-up clock continuity is unavailable'
                market._save(directory, partial)
                wall_offset = 13
                source.now += market.follow['interval_seconds'] + 1
                source.rows = complete
                # 完整回报已保存，但原导入未完成。之后来源离线、原续查截止也已过。
                with patch.object(market, '_publish', side_effect=preparation.SourcePending('fixture import interrupted')):
                    with self.assertRaisesRegex(preparation.SourcePending, 'import interrupted'):
                        market.recover_source_day(query, grid)
                _, _, frozen = market._state(query)
                self.assertTrue(frozen['follow_up']['reads'][-1]['complete'])
                source.now = frozen['follow_up']['deadline_ms']/1000 + 1
                observed_before_publish = list(source.observed_ids)
                with patch.object(source, 'binding', side_effect=AssertionError('source binding requested')):
                    self.assertEqual(market.recover_source_day(query, grid), len(grid))
                self.assertEqual(source.observed_ids, observed_before_publish)
                _, _, restored = market._state(query)
                self.assertEqual(restored['window_id'], partial['window_id'])
                self.assertEqual(restored['prepare'], partial['prepare'])
                self.assertEqual(restored['follow_up']['deadline_ms'], partial['follow_up']['deadline_ms'])
                self.assertEqual(restored['follow_up']['runs'], 1)
                self.assertIsNone(restored['follow_up']['stopped_reason'])
                observed_ids = list(source.observed_ids)
                self.assertTrue(observed_ids)
                self.assertEqual(market.recover_source_day(query, grid), len(grid))
                self.assertEqual(source.observed_ids, observed_ids)
                self.assertEqual(source.prepares, 1)
                with patch.object(market, '_selected_query', return_value=dict(status=dict(code='Unavailable'))):
                    self.assertEqual(market.recover_source_day(query, grid), 0)
                reader = RecoveredSourceMarket(dict(mode='source-recovered', base=configuration['base'],
                    producer=dict(path=str(declaration), sha256=hashlib.sha256(declaration.read_bytes()).hexdigest())))
                try:
                    response = reader.call(request)
                    self.assertEqual(response['status']['code'], 'Ok', response['status'])
                    self.assertEqual([row['minute'] for row in response['data']['bars']], grid)
                finally:
                    reader.close()
            finally:
                market.close()

    def test_same_day_local_cache_becomes_authoritative_without_waiting_for_midnight(self):
        import struct
        from integrations.guanheng.qmt_dat_layout import MAGIC, RECORD_BYTES
        from integrations.guanheng.recovered_history import RecoveredSourceMarket

        parent = Path('E:/workspace/wondertrader-qa/minute-collection-regressions')
        parent.mkdir(parents=True, exist_ok=True)
        configuration = json.loads(Path(os.environ['MCC_NATIVE_FIXTURE']).read_bytes())
        with tempfile.TemporaryDirectory(dir=parent) as root:
            root = Path(root)
            configuration['preparation']['workspace'] = str(root / 'store')
            # WT 忽略不相干的时段旧条目。本证券直接查回执的路径仍应可用。
            references = configuration['base']['minute_native']['basefiles']
            for name, legacy in (('session', {}), ('commodity', [])):
                table = json.loads(Path(references[name]['path']).read_bytes())
                table['TEST_UNUSED_LEGACY'] = legacy
                raw = preparation.canonical(table)
                target = root / (name + '.json')
                target.write_bytes(raw)
                references[name] = dict(path=str(target), sha256=hashlib.sha256(raw).hexdigest())
            declaration = root / 'producer.json'
            declaration.write_bytes(preparation.canonical(configuration))
            cache = root / 'cache'
            path = cache / 'SH' / '60' / '510300.DAT'
            path.parent.mkdir(parents=True)
            day = '2026-11-26'
            same_day = preparation.stamp(202611261601)
            elapsed = [100.]
            with patch.object(preparation, 'BoundHistorySource', return_value=SourceFixture()), \
                    patch.object(preparation, 'HistoryReadOperations', ReadFixture):
                market = preparation.SourcePreparingMarket(configuration, wall_clock=same_day.timestamp,
                                                           clock=lambda: elapsed[0])
            try:
                grid = market.base.expected_minutes('SSE.510300', day)
                self.assertEqual(len(grid), 240)
                query = dict(exchange='SSE', code='510300', **{'from': grid[0], 'to': grid[-1]}, limit=240)
                request = dict(api_version=API_VERSION, action='history.source-query', request=query)

                def bar(label):
                    raw = bytearray(RECORD_BYTES)
                    struct.pack_into('<I4I', raw, 0, int(preparation.stamp(label).timestamp()), 4000, 4010, 3980, 3990)
                    struct.pack_into('<i4xq', raw, 24, 42, 167)
                    return bytes(raw)

                # 缺一根也先发布已收到的分钟，并继续保留当天缺口。
                captured = MAGIC + bar(202611260930) + b''.join(bar(m) for m in grid[:-1])
                path.write_bytes(captured)
                self.assertEqual(market.recover_local_day(query, grid, str(cache)), 239)
                _, where, partial = market._state(query)
                self.assertIsNone(partial['published'])
                digest = hashlib.sha256(declaration.read_bytes()).hexdigest()
                partial_reader = RecoveredSourceMarket(dict(mode='source-recovered', base=configuration['base'],
                    producer=dict(path=str(declaration), sha256=digest)))
                try:
                    reply = partial_reader.call(request)
                    self.assertEqual(reply['status']['code'], 'Ok')
                    self.assertEqual([row['minute'] for row in reply['data']['bars']], grid[:-1])
                finally:
                    partial_reader.close()
                fingerprint = (where / 'receipt.json').read_bytes()
                self.assertEqual(market.recover_local_day(query, grid, str(cache)), 239)
                self.assertEqual((where / 'receipt.json').read_bytes(), fingerprint)
                # 新片段只增加上次未归档的标签，已收到的分钟仍然可读。
                path.write_bytes(MAGIC + b''.join(bar(m) for m in grid[1:]))
                self.assertEqual(market.recover_local_day(query, grid, str(cache)), 239)
                _, _, partial = market._state(query)
                self.assertIsNone(partial['published'])
                self.assertEqual([item['count'] for item in partial['local_partials']], [239, 1])
                partial_reader = RecoveredSourceMarket(dict(mode='source-recovered', base=configuration['base'],
                    producer=dict(path=str(declaration), sha256=digest)))
                try:
                    reply = partial_reader.call(request)
                    self.assertEqual(reply['status']['code'], 'Ok')
                    self.assertEqual([row['minute'] for row in reply['data']['bars']], grid)
                finally:
                    partial_reader.close()
                # QMT已有完整整日原件时，不调用历史RPC，仍由原生读回证明发布。
                path.write_bytes(captured + bar(grid[-1]))
                original_save = market._save

                def slow_success(directory, state):
                    original_save(directory, state)
                    if state['published'] is not None:
                        elapsed[0] += market.c['timeout_seconds'] + 1

                with patch.object(market, '_save', side_effect=slow_success):
                    self.assertEqual(market.recover_local_day(query, grid, str(cache)), 240)
                self.assertGreater(elapsed[0], 100 + market.c['timeout_seconds'])
                # 往日回执可以耗尽共享扫描预算，本次已发布完整日仍能独立原生读回。
                older = dict(query, **{'from': 202611250931, 'to': 202611251500})
                _, older_path = market.repository.directory(older)
                older_path.mkdir()
                with (older_path / 'receipt.json').open('wb') as receipt:
                    receipt.truncate(configuration['preparation']['max_bytes'] + 1)
                digest = hashlib.sha256(declaration.read_bytes()).hexdigest()
                reader = RecoveredSourceMarket(dict(mode='source-recovered', base=configuration['base'],
                    producer=dict(path=str(declaration), sha256=digest)))
                try:
                    reply = reader.call(request)
                    self.assertEqual(reply['status']['code'], 'Ok')
                    self.assertEqual([row['minute'] for row in reply['data']['bars']], grid)
                    self.assertEqual(reply['data']['metadata']['source']['instance_id'], 'local-dat')
                    self.assertTrue(all(row['volume'] == 42 for row in reply['data']['bars']))
                    saved = market.repository.read_window(query, deadline=market.clock() + 2,
                        byte_budget=[configuration['preparation']['max_bytes']], clock=market.clock)
                    lost_root = Path(saved['published']['root'])
                    lost_bar = lost_root / 'his' / 'min1' / 'SSE' / '510300.dsb'
                    lost_bar.unlink()
                    # 旧缓存无法掩盖丢档。冻结的输入在，QMT DAT 已移除也能重建。
                    unavailable = reader.call(request)
                    if unavailable['status']['code'] == 'Ok':
                        self.assertEqual(unavailable['data']['observation']['state'], 'Partial')
                        self.assertNotEqual(unavailable['data']['metadata']['source']['instance_id'], 'local-dat')
                    else:
                        self.assertEqual(unavailable['status']['code'], 'Unavailable')
                    path.unlink()
                    self.assertEqual(market.recover_local_day(query, grid, str(cache)), 240)
                    repaired = market.repository.read_window(query, deadline=market.clock() + 2,
                        byte_budget=[configuration['preparation']['max_bytes']], clock=market.clock)
                    self.assertNotEqual(repaired['published']['root'], str(lost_root))
                    self.assertEqual([row['minute'] for row in reader.call(request)['data']['bars']], grid)
                    # 裁切、早一分钟的区间和跨日最近五根均由同一整日原件证明。
                    for first, last, limit, expected in (
                            (grid[-5], grid[-1], 240, grid[-5:]),
                            (grid[10], grid[29], 240, grid[10:30]),
                            (202611260930, grid[-1], 240, grid),
                            (202611250931, grid[-1], 5, grid[-5:])):
                        partial = dict(query, **{'from': first, 'to': last}, limit=limit)
                        with patch.object(reader.base, 'expected_minutes',
                                          side_effect=AssertionError('查回执不应额外读取原生行情')):
                            response = reader.call(dict(request, request=partial))
                        self.assertEqual(response['status']['code'], 'Ok', partial)
                        self.assertEqual([row['minute'] for row in response['data']['bars']], expected)
                        self.assertEqual(response['data']['bars'],
                                         [row for row in reply['data']['bars'] if row['minute'] in expected])
                    # 原件不涵盖的区间仍沿原重叠逻辑，不能以整日证明掩盖相邻日期。
                    outside = dict(query, **{'from': 202611250931, 'to': grid[-1]}, limit=241)
                    response = reader.call(dict(request, request=outside))
                    self.assertEqual(response['status']['code'], 'Ok')
                    self.assertEqual(response['data']['observation']['state'], 'Partial')
                    self.assertEqual([row['minute'] for row in response['data']['bars']][-240:], grid)
                    _, where, prior = market._state(query)
                    thumbprint = (where / 'receipt.json').read_bytes()
                    self.assertEqual(market.recover_local_day(query, grid, str(cache)), 240)
                    self.assertEqual((where / 'receipt.json').read_bytes(), thumbprint)
                    self.assertEqual(len(prior['imports']), 4)
                    # 连原冻结材料也不存在时，仍能用可验证的本地DAT生成新版本。
                    prior_root = Path(prior['published']['root'])
                    (prior_root.parent / 'input' / 'bars.csv').unlink()
                    (prior_root / 'his' / 'min1' / 'SSE' / '510300.dsb').unlink()
                    path.write_bytes(captured + bar(grid[-1]))
                    self.assertEqual(market.recover_local_day(query, grid, str(cache)), 240)
                    self.assertEqual([row['minute'] for row in reader.call(request)['data']['bars']], grid)

                finally:
                    reader.close()
            finally:
                market.close()

    def test_historical_sparse_fragments_survive_restart_and_keep_original_read(self):
        import struct
        from contextlib import ExitStack
        from integrations.guanheng.native_history import NativeHistory
        from integrations.guanheng.qmt_dat_layout import MAGIC, RECORD_BYTES
        from integrations.guanheng.recovered_history import RecoveredSourceMarket

        fixture = Path(os.environ['MCC_NATIVE_FIXTURE'])
        configuration = json.loads(fixture.read_bytes())
        prep = configuration['preparation']
        nr = configuration['base']['native_reader']
        self.assertIs(type(prep['max_bytes']), int)
        wall = preparation.stamp(202611271601).timestamp
        source = SourceFixture()
        with tempfile.TemporaryDirectory(dir=fixture.parent) as temporary, ExitStack() as stack:
            root = Path(temporary)
            prep.update(workspace=str(root / 'store'), retained_reads=True)
            declaration = root / 'producer.json'
            declaration.write_bytes(preparation.canonical(configuration))
            descriptor = dict(path=str(declaration), sha256=hashlib.sha256(declaration.read_bytes()).hexdigest())
            cache = root / 'cache'
            path = cache / 'SH' / '60' / '510300.DAT'
            path.parent.mkdir(parents=True)
            stack.enter_context(patch.object(preparation, 'BoundHistorySource', return_value=source))
            stack.enter_context(patch.object(preparation, 'HistoryReadOperations', ReadFixture))
            native = NativeHistory(Path(nr['library']), nr['sha256'],
                                   max_bars=prep['max_rows'], max_file_bytes=prep['max_bytes'])
            stack.callback(native.close)
            fields = ('open', 'high', 'low', 'close', 'volume', 'amount')

            def start():
                return preparation.SourcePreparingMarket(configuration, clock=lambda: 100., wall_clock=wall)

            market = start()
            stack.callback(lambda: market.close() if not market.closed else None)

            def day_window(day):
                grid = market.base.expected_minutes('SSE.510300', day)
                self.assertEqual(len(grid), 240)
                query = dict(exchange='SSE', code='510300', **{'from': grid[0], 'to': grid[-1]}, limit=240)
                return grid, query

            grid, query = day_window('2026-11-26')
            earlier, earlier_query = day_window('2026-11-25')
            missing = {1103, 1118, 1320, 1458, 1459}
            sparse = [m for m in grid if m % 10000 != 1459]
            sparse_earlier = [m for m in earlier if m % 10000 not in missing]
            self.assertEqual((len(sparse), len(sparse_earlier)), (239, 235))
            self.assertEqual((sparse[-1] % 10000, sparse_earlier[-1] % 10000), (1500, 1500))

            market.track_maintenance_day(query, pending=True)
            # 先由原准备流程建立读取记录，模拟已得到回报、尚未发布及交接的读取。
            source.rows = [dict(time=int(preparation.stamp(grid[0]).timestamp() * 1000),
                                open=4., high=4.01, low=3.98, close=3.99, volume=42., amount=167.)]
            with patch.object(market, '_publish', side_effect=preparation.SourcePending('fixture pause')):
                with self.assertRaises(preparation.SourcePending):
                    market.recover_source_day(query, grid)
            _, directory, state = market._state(query)
            record = next(iter(market._retained_records(state)))
            rid = '00000000-0000-4000-8000-000000000001'
            record.update(retained_slot=1, consumed=False, request=dict(
                operation_id='market.history_1m', request_id=rid,
                arguments=dict(symbol='510300.SH', start_time=str(grid[0]) + '00', end_time=str(grid[-1]) + '00')))
            market._save(directory, state)

            expected = {}
            encoded = {}
            for index, minute in enumerate([*earlier, *grid]):
                price = 4000 + index
                prices = (price, price + 10, price - 20, price - 10)
                volume, amount = 42 + index, 167 + index
                expected[minute] = (*(value / 1000 for value in prices), volume, amount)
                raw = bytearray(RECORD_BYTES)
                struct.pack_into('<I4I', raw, 0, int(preparation.stamp(minute).timestamp()), *prices)
                struct.pack_into('<i4xq', raw, 24, volume, amount)
                encoded[minute] = bytes(raw)

            def install(current):
                replacement = path.with_suffix('.new')
                replacement.write_bytes(MAGIC + b''.join(encoded[m] for m in (*sparse_earlier, *current)))
                replacement.replace(path)

            def check_archives(day_grid, day_query, fragments):
                _, _, saved = market._state(day_query)
                self.assertIsNone(saved['published'])
                parts = saved['local_partials']
                self.assertEqual([part['count'] for part in parts], [len(minutes) for minutes in fragments])
                for part, minutes in zip(parts, fragments):
                    store = Path(part['root'])
                    history = native.read_source_store(store, 'SSE', '510300',
                                                       expected_import_sha256=part['import_receipt_sha256'])
                    receipt = json.loads((store / 'qmt-import.json').read_bytes())
                    dsb = store / receipt['securities'][0]['path']
                    direct = native.read_source_file(dsb, '510300.SH', history.metadata)
                    for result in (history, direct):
                        self.assertEqual(result.coverage, 'unknown')
                        self.assertEqual(
                            [(bar.occurred_at, *(getattr(bar, f) for f in fields)) for bar in result.bars],
                            [(preparation.stamp(m), *expected[m]) for m in minutes])
                reader = RecoveredSourceMarket(dict(mode='source-recovered', base=configuration['base'],
                                                    producer=descriptor))
                available = sorted(m for fragment in fragments for m in fragment)
                try:
                    for first, last, limit in ((day_grid[0], day_grid[-1], 240),
                                               (day_grid[-4], day_grid[-1], 240),
                                               (day_grid[90], day_grid[110], 240),
                                               (day_grid[0], day_grid[-1], 5)):
                        selection = dict(day_query, **{'from': first, 'to': last}, limit=limit)
                        reply = reader.call(dict(api_version=API_VERSION, action='history.source-query',
                                                 request=selection))
                        self.assertEqual(reply['status']['code'], 'Ok', reply['status'])
                        self.assertEqual(reply['data']['coverage'], 'Unknown')
                        minutes = [m for m in available if first <= m <= last][-limit:]
                        self.assertEqual(
                            [(bar['minute'], *(bar[f] for f in fields)) for bar in reply['data']['bars']],
                            [(m, *expected[m]) for m in minutes])
                finally:
                    reader.close()

            install(sparse)
            self.assertEqual(market.recover_local_day(query, grid, str(cache)), 239)
            self.assertEqual(market.recover_local_day(earlier_query, earlier, str(cache)), 235)
            check_archives(grid, query, [sparse])
            check_archives(earlier, earlier_query, [sparse_earlier])
            _, directory, state = market._state(query)
            del state['local_partial_observation']
            imports = list(state['imports'])
            market._save(directory, state)
            self.assertIsNone(market.observe_local_partial_day(query, grid, str(cache)))
            self.assertEqual(market.recover_local_day(query, grid, str(cache)), 239)
            self.assertEqual(market._state(query)[2]['imports'], imports)
            market.close()
            market = start()
            proof = market.observe_local_partial_day(query, grid, str(cache))
            self.assertEqual(proof['count'], 239)
            self.assertFalse(market._state(query)[2]['maintenance_open'])
            self.assertIn(directory, market._retained_revisit)
            check_archives(earlier, earlier_query, [sparse_earlier])

            def acknowledge(record, save, deadline):
                self.assertEqual(record['request']['request_id'], rid)
                record['consumed'] = True
                save()
                return dict(state='consumed', request_id=rid)

            with patch.object(market.reads, 'resume_existing', create=True, side_effect=acknowledge) as resume:
                self.assertEqual(market.resume_read_responsibility(102.)['request_id'], rid)
                self.assertEqual(market.resume_read_responsibility(102.)['state'], 'idle')
                resume.assert_called_once()
            with patch.object(market.repository, 'read_window', side_effect=AssertionError('热扫描重复读取收据')):
                self.assertEqual(market.observe_local_partial_day(query, grid, str(cache), proof), proof)
                for endpoint, value in (('from', grid[1]), ('to', grid[-2])):
                    self.assertIsNone(market.observe_local_partial_day(dict(query, **{endpoint: value}),
                                                                       grid, str(cache), proof))
            self.assertIsNone(market.observe_local_partial_day(query, [grid[0], *grid[2:]], str(cache), proof))

            # 等长替换补入14:59，同时缺少14:58。两份片段合计240根，最新DAT仍只有239根。
            install([m for m in grid if m % 10000 != 1458])
            self.assertIsNone(market.observe_local_partial_day(query, grid, str(cache), proof))
            market.track_maintenance_day(query, pending=True)
            self.assertEqual(market.recover_local_day(query, grid, str(cache)), 239)
            second = market.observe_local_partial_day(query, grid, str(cache))
            self.assertEqual(second['count'], 239)
            self.assertNotEqual(second['dat_stamp'], proof['dat_stamp'])
            check_archives(grid, query, [sparse, [m for m in grid if m % 10000 == 1459]])
            path.unlink()
            self.assertIsNone(market.observe_local_partial_day(query, grid, str(cache), second))
            install(grid)
            self.assertEqual(market.recover_local_day(query, grid, str(cache)), 240)
            saved = market._state(query)[2]
            self.assertIn('reconciled_day', saved['published'])
            self.assertNotIn('local_partials', saved)
            self.assertNotIn('local_partial_observation', saved)

    def test_reconnect_with_unsubmitted_download_fills_remaining_gap_once(self):
        parent = Path('E:/workspace/wondertrader-qa/minute-collection-regressions')
        parent.mkdir(parents=True, exist_ok=True)
        configuration = json.loads(Path(os.environ['MCC_NATIVE_FIXTURE']).read_bytes())
        source = SourceFixture()
        with tempfile.TemporaryDirectory(dir=parent) as root:
            c = configuration['preparation']
            c.update(workspace=str(Path(root) / 'recovery'), retained_reads=True,
                     follow_up=dict(enabled=True, max_attempts=15, interval_seconds=60, total_seconds=86400,
                                    rpc_timeout_seconds=10, journal_records=1024, journal_bytes=1073741824))
            with patch.object(preparation, 'BoundHistorySource', lambda *a, **k: source), \
                    patch.object(preparation, 'HistoryReadOperations', ReadFixture):
                market = preparation.SourcePreparingMarket(configuration,
                    wall_clock=lambda: 1700000000 + source.now)
                try:
                    grid = market.base.expected_minutes('SSE.510300', '2026-11-03')
                    complete = [dict(time=int(preparation.stamp(m).timestamp() * 1000),
                                     open=4., high=4., low=4., close=4., volume=100., amount=400.) for m in grid]
                    query = dict(exchange='SSE', code='510300', **{'from': grid[0], 'to': grid[-1]}, limit=len(grid))
                    request = dict(api_version=API_VERSION, action='history.source-query', request=query)
                    source.rows = complete[:-2] + complete[-1:]
                    original_observe = market.reads.observe

                    def interrupted_before_submission(record, save, deadline):
                        if record['request']['operation_id'] == 'market.history_prepare':
                            record['request']['request_id'] = None
                            save()
                            raise preparation.SourcePending('fixture disconnect before download admission')
                        return original_observe(record, save, deadline)

                    with patch.object(market.reads, 'observe', side_effect=interrupted_before_submission):
                        market.call(request)
                    _, _, waiting = market._state(query)
                    self.assertFalse(waiting['prepare']['attempted'])
                    source.now += 61
                    source.metadata['binding']['host_instance_id'] = 'replacement'
                    market.call(request)
                    _, _, partial = market._state(query)
                    self.assertEqual(partial['published']['count'], 239)
                    self.assertEqual(source.prepares, 0)
                    source.download_rows = complete
                    # 两个同证券旧窗口占据首读预算，发布后只需重新核本次变化的窗口。
                    for shift in (10000, 20000):
                        historic = dict(query, **{'from': query['from'] - shift, 'to': query['to'] - shift})
                        _, old_directory, old_state = market._state(historic)
                        old_state['fixture_padding'] = 'x' * 100000
                        market._save(old_directory, old_state)
                    _, current_directory, _ = market._state(query)
                    current_size = (current_directory / 'receipt.json').stat().st_size
                    market.c['max_bytes'] = 250000 + 2 * current_size
                    result = market.call(request)
                    self.assertEqual(result['status']['code'], 'Ok', result['status'])
                    _, _, final = market._state(query)
                    self.assertEqual([row['minute'] for row in result['data']['bars']], grid)
                    self.assertEqual(final['follow_up']['deadline_ms'], waiting['follow_up']['deadline_ms'])
                    self.assertEqual(final['before'], waiting['before'])
                    self.assertEqual(final['prepare']['binding'], source.metadata['binding'])
                    market.call(request)
                    self.assertEqual(source.prepares, 1)
                finally:
                    market.close()

    def test_new_authenticated_generation_reads_complete_day_without_downloading_again(self):
        parent = Path('E:/workspace/wondertrader-qa/minute-collection-regressions')
        parent.mkdir(parents=True, exist_ok=True)
        configuration = json.loads(Path(os.environ['MCC_NATIVE_FIXTURE']).read_bytes())
        source = SourceFixture()
        with tempfile.TemporaryDirectory(dir=parent) as root:
            c = configuration['preparation']
            c['workspace'] = str(Path(root) / 'recovery')
            c['follow_up'] = dict(enabled=True, max_attempts=15, interval_seconds=60, total_seconds=86400,
                                  rpc_timeout_seconds=10, journal_records=1024, journal_bytes=1073741824)
            with patch.object(preparation, 'BoundHistorySource', lambda *a, **k: source), \
                    patch.object(preparation, 'HistoryReadOperations', ReadFixture):
                market = preparation.SourcePreparingMarket(configuration,
                    wall_clock=lambda: 1700000000 + source.now)
                try:
                    grid = market.base.expected_minutes('SSE.510300', '2026-11-03')
                    complete = [dict(time=int(preparation.stamp(m).timestamp() * 1000),
                                     open=4., high=4., low=4., close=4., volume=100., amount=400.) for m in grid]
                    query = dict(exchange='SSE', code='510300', **{'from': grid[0], 'to': grid[-1]}, limit=len(grid))
                    request = dict(api_version=API_VERSION, action='history.source-query', request=query)
                    source.rows = complete[:-1]
                    # 初次读取和HPR已返回，首轮after断连留原读取身份。
                    original_observe = market.reads.observe

                    def interrupted_after(record, save, deadline):
                        if source.prepares and record['request']['operation_id'] == 'market.history_1m':
                            record['attempted'] = True
                            save()
                            raise preparation.SourcePending('fixture disconnect during first readback')
                        return original_observe(record, save, deadline)

                    with patch.object(market.reads, 'observe', side_effect=interrupted_after):
                        market.call(request)
                    _, _, prior = market._state(query)
                    self.assertIsNone(prior['published'])
                    self.assertTrue(prior['after']['pages'][0]['attempted'])
                    prior_preparation = prior['prepare']['request']['request_id']
                    source.now += 61
                    source.metadata['binding'] = dict(host_instance_id='replacement', capability_sha256='changed')
                    source.rows = complete
                    with self.assertRaises(ValueError):
                        market._window(query, preparation.time.monotonic() + 10)
                    self.assertEqual(market._state(query)[2], prior)
                    source.metadata['binding'] = dict(host_instance_id='replacement')
                    response = market.call(request)
                    _, _, resumed = market._state(query)
                    self.assertEqual([row['minute'] for row in response['data']['bars']], grid)
                    self.assertEqual(resumed['prepare']['request']['request_id'], prior_preparation)
                    self.assertEqual(resumed['after'], prior['after'])
                    capture = resumed['follow_up']['reads'][-1]['capture']
                    self.assertEqual(capture['binding'], source.metadata['binding'])
                    self.assertEqual(source.prepares, 1)
                finally:
                    market.close()

    def test_partial_and_empty_recover_after_unknown_read_and_restart(self):
        parent = Path('E:/workspace/wondertrader-qa/minute-collection-regressions')
        parent.mkdir(parents=True, exist_ok=True)
        original = json.loads(Path(os.environ['MCC_NATIVE_FIXTURE']).read_bytes())
        for initial_count in (200, 0, 'wrong-labels'):
            with self.subTest(initial_count=initial_count), tempfile.TemporaryDirectory(dir=parent) as root:
                source = SourceFixture(); configuration = deepcopy(original)
                c = configuration['preparation']; c['workspace'] = str(Path(root) / 'recovery')
                c['max_import_attempts'] = 16
                c['follow_up'] = dict(enabled=True, max_attempts=15, interval_seconds=60, total_seconds=86400,
                    rpc_timeout_seconds=10, journal_records=1024, journal_bytes=1073741824)
                patches = [patch.object(preparation, 'BoundHistorySource', lambda *a, **k:source),
                           patch.object(preparation, 'HistoryReadOperations', ReadFixture)]
                with patches[0], patches[1]:
                    def open_market():
                        return preparation.SourcePreparingMarket(configuration,
                            wall_clock=lambda:1700000000 + source.now)
                    market = open_market()
                    try:
                        grid = market.base.expected_minutes('SSE.510300', '2026-11-03')
                        self.assertEqual(len(grid), 240)
                        complete = [dict(time=int(preparation.stamp(m).timestamp()*1000),
                            open=4.01, high=4.05, low=4., close=4.03, volume=100.+i, amount=403.+i)
                            for i, m in enumerate(grid)]
                        source.rows = complete[:initial_count] if isinstance(initial_count, int) else deepcopy(complete)
                        if initial_count == 'wrong-labels':
                            source.rows[1]['time'] = int(preparation.stamp(202611031131).timestamp()*1000)
                            source.rows.sort(key=lambda r:r['time'])
                        query = dict(exchange='SSE', code='510300', **{'from':grid[0], 'to':grid[-1]}, limit=len(grid))
                        request = dict(api_version=API_VERSION, action='history.source-query', request=query)
                        # 首次部分值可能与真实Writer边界冲突；后续仍须推进恢复。
                        if initial_count == 'wrong-labels':
                            # 240条且尾为15:00，但用11:31替代09:32，不能据条数认定该日完整。
                            original = market.base.call(request)
                            native = deepcopy(original)
                            native['data']['bars'] = [dict(symbol='SSE.510300',
                                minute=preparation.label(datetime.fromtimestamp(r['time']/1000, preparation.SHANGHAI)),
                                **{k:r[k] for k in ('open','high','low','close','volume','amount')}) for r in source.rows]
                            with patch.object(market.base, 'call', return_value=native):
                                market.call(request)
                        else:
                            market.call(request)
                        _, _, state = market._state(query)
                        self.assertEqual(source.prepares, 1)
                        self.assertEqual(state['published']['count'] if state['published'] else 0,
                            initial_count if isinstance(initial_count, int) else 240)
                        self.assertIsNone((state['published'] or {}).get('reconciled_day'))
                        original_prepare = state['prepare']['request']['request_id']
                        source.now += 61; source.rows = complete; source.pending_once = True
                        market.call(request)
                        _, _, waiting = market._state(query)
                        pending_id = source.pending_ids[-1]
                        self.assertEqual(waiting['follow_up']['runs'], 1)
                        self.assertFalse(waiting['follow_up']['reads'][-1]['verified'])
                        # 对同一未决页先查原ID；只有已知不可领取，下一轮才可独立观测。
                        if initial_count == 200:
                            source.expired_read_id = pending_id
                            market.call(request)
                            _, _, ended = market._state(query)
                            ended_page = ended['follow_up']['reads'][-1]['capture']['pages'][0]
                            self.assertEqual(ended_page['read_end'], preparation.READ_TICKET_ENDED)
                            self.assertEqual(ended_page['request']['request_id'], pending_id)
                            source.now += 61
                        market.close(); source.hold_pending = False; market = open_market()
                        result = market.call(request)
                        _, _, final = market._state(query)
                        self.assertEqual(result['status']['code'], 'Ok')
                        self.assertEqual(len(result['data']['bars']), 240)
                        self.assertEqual([r['minute'] for r in result['data']['bars']], grid)
                        self.assertEqual(result['data']['bars'][-1]['volume'], 339.)
                        self.assertEqual(final['published']['count'], 240)
                        self.assertIn('reconciled_day', final['published'])
                        self.assertEqual(final['prepare']['request']['request_id'], original_prepare)
                        self.assertEqual(source.prepares, 1)
                        self.assertEqual(final['follow_up']['runs'], 2 if initial_count == 200 else 1)
                        self.assertGreaterEqual(source.observed_ids.count(pending_id), 2)
                        recovered_id = final['follow_up']['reads'][-1]['capture']['pages'][0]['request']['request_id']
                        if initial_count == 200:
                            self.assertNotEqual(recovered_id, pending_id)
                            self.assertEqual(final['follow_up']['reads'][0]['capture']['pages'][0], ended_page)
                        else:
                            self.assertEqual(recovered_id, pending_id)
                    finally:
                        market.close()


if __name__ == '__main__':
    unittest.main()
