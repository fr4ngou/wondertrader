"""采集端的实际协议字段和宿主日志准入保持一致。"""
import ast
import json
import threading
from itertools import cycle
from pathlib import Path
from types import SimpleNamespace

import pytest

from guanheng_wt_runtime.runtime_diagnostics import ProcessEventLog
from integrations.guanheng import collection_maintenance, qmt_local_dat, quote_collection_service, source_history_preparation


def _tree(module):
    return ast.parse(Path(module.__file__).read_text(encoding='utf8'))


def _strings(value):
    if isinstance(value, ast.IfExp):
        return _strings(value.body) | _strings(value.orelse)
    text = ast.literal_eval(value)
    assert isinstance(text, str)
    return {text}


def _timing_contract():
    phases, outcomes, reasons = set(), set(), set()
    for module in (collection_maintenance, quote_collection_service, source_history_preparation):
        for node in ast.walk(_tree(module)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                receiver = ast.unparse(node.func.value)
                if ((receiver, node.func.attr) in {('timing', 'phase'), ('MinuteRecoveryTiming', 'detail'),
                                                 ('MinuteRecoveryTiming', 'operation')}
                        and not (module is quote_collection_service and ast.unparse(node.args[0]) == 'phase')):
                    phases.update(_strings(node.args[0]))
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                name = ast.unparse(target)
                if name == '_RETAINED_TIMING_OUTCOMES':
                    outcomes.update(ast.literal_eval(node.value).values())
                elif name in ('timing.outcome', 'self.outcome'):
                    if ast.unparse(node.value) not in (
                            'recovery_status', '_RETAINED_TIMING_OUTCOMES.get(resume_state, timing.outcome)'):
                        outcomes.update(_strings(node.value))
                elif name == 'recovery_status':
                    outcomes.update(_strings(node.value))
                elif isinstance(target, ast.Tuple) and ast.unparse(target) == '(count, recovery_status)':
                    outcomes.update(_strings(node.value.elts[1]))
                elif name == 'self.reason':
                    reasons.update(_strings(node.value))
    return sorted(phases), sorted(outcomes), sorted(reasons)


def _read_log(log, directory):
    assert log.drain(5)
    lines = (directory / 'process-events.jsonl').read_bytes().splitlines(keepends=True)
    assert all(len(line) < 4096 for line in lines)
    assert log.snapshot()['records_dropped'] == log.snapshot()['write_failures'] == 0
    return [json.loads(line) for line in lines]


def test_all_timing_fields_emitted_by_collection_are_admitted(tmp_path, capsys):
    phases, outcomes, reasons = _timing_contract()
    log = ProcessEventLog(tmp_path, 'test', 'qmt-quote-collector-process')
    expected = []
    total = 0
    for outcome, reason in zip(outcomes, cycle(reasons)):
        timing = quote_collection_service.MinuteRecoveryTiming(lambda: 1., lambda: 1795708859.)
        timing.symbol, timing.day = 'BSE.830001', '2026-11-26'
        timing.outcome, timing.reason = outcome, reason
        for phase in phases:
            with timing.phase(phase):
                pass
        timing.emit(always=True)
        raw = capsys.readouterr().err.encode('ascii')
        assert 0 < len(raw) <= 1024
        assert log.feed(1, raw[:9]) == log.feed(1, raw[9:]) == 0
        expected.append((outcome, None if reason == '-' else reason, phases))
        total += len(raw)
    assert log._structured_bytes == total
    assert log.snapshot()['unrecognized_structured_count'] == 0
    events = _read_log(log, tmp_path)
    assert {event['event'] for event in events} == {'minute_recovery_timing'}
    assert [(e['outcome'], e['reason'], [s['phase'] for s in e['stages']]) for e in events] == expected


@pytest.mark.parametrize(('error', 'reason'), [
    (collection_maintenance.SourcePending('source deadline'), 'deadline'),
    (collection_maintenance.SourcePending('native import returned after deadline'), 'deadline'),
    (collection_maintenance.SourcePending('retained original history observation pending'), 'reply_pending'),
    (collection_maintenance.SourcePending('original source request pending'), 'reply_pending'),
    (collection_maintenance.SourcePending('test pending'), 'source_pending'),
    (collection_maintenance.SourcePreparationBudget('test capacity'), 'source_budget'),
    (ValueError('test failure'), 'operation_failed'),
])
def test_actual_timing_reason_classification(tmp_path, capsys, error, reason):
    log = ProcessEventLog(tmp_path, 'test', 'qmt-quote-collector-process')
    with pytest.raises(type(error)):
        with quote_collection_service.MinuteRecoveryTiming.operation('publish_status'):
            raise error
    raw = capsys.readouterr().err.encode('ascii')
    assert log.feed(1, raw) == 0
    event, = _read_log(log, tmp_path)
    assert event['event'] == 'minute_recovery_timing'
    assert event['outcome'] == ('pending' if isinstance(error, collection_maintenance.SourcePending) else 'failed')
    assert event['reason'] == reason


def test_maintenance_stages_and_error_kinds_use_fixed_wire_fields(tmp_path, capsys):
    stages = set()
    for module in (collection_maintenance, quote_collection_service):
        for node in ast.walk(_tree(module)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == '_maintenance_diagnostic':
                stages.update(_strings(node.args[0]))
    log = ProcessEventLog(tmp_path, 'test', 'qmt-quote-collector-process')
    custom = type('PRIVATE_CLASS_测试' * 16, (PermissionError,), {})
    error = custom(99999, 'PRIVATE_MESSAGE', 'PRIVATE_PATH')
    error.winerror = 32
    for stage in sorted(stages):
        quote_collection_service._maintenance_diagnostic(stage, error if stage.endswith('_failed') else None)
    raw = capsys.readouterr().err.encode('ascii')
    assert b'PRIVATE' not in raw
    assert all(len(line) <= 160 for line in raw.splitlines(keepends=True))
    assert log.feed(1, raw) == 0
    assert log._structured_bytes == len(raw)
    events = _read_log(log, tmp_path)
    assert [f"{e['phase']}_{e['event'].removeprefix('minute_maintenance_')}" for e in events] == sorted(stages)
    assert {(e['exception_type'], e['errno'], e['winerror']) for e in events} == {
        ('PermissionError', 99999, 32), (None, None, None)}


def test_process_degradation_events_are_bounded_and_redacted(tmp_path):
    log = ProcessEventLog(tmp_path, 'test', 'qmt-quote-collector-process')
    custom = type('PRIVATE_ERROR', (OSError,), {})
    error = custom(13, 'PRIVATE_MESSAGE' * 1000, 'PRIVATE_PATH')
    error.winerror = 'PRIVATE_WINERROR'
    for _ in range(50):
        log.output_truncated(stream='stderr', ordinary_bytes=4097, max_output_bytes=4096)
    log.output_truncated(stream='stdout', ordinary_bytes='PRIVATE_PARAM', max_output_bytes=2**1000)
    log.output_truncated(stream='PRIVATE_STREAM', ordinary_bytes=5, max_output_bytes=0)
    log.pipe_read_degraded(stream='PRIVATE_STREAM', error=error)
    log.pipe_read_degraded(stream='stderr', error=error)
    log.pipe_read_degraded(stream='stdout', error=RuntimeError('PRIVATE_MESSAGE'))
    log.event('process_failure', code='output_limit')
    log.event('process_failure', code='pipe_read')
    events = _read_log(log, tmp_path)
    assert 'PRIVATE' not in json.dumps([events, log.snapshot()])
    assert [e['event'] for e in events] == ['output_truncated'] * 2 + ['pipe_read_degraded'] * 2 + ['process_failure'] * 2
    assert [(e['stream'], e['ordinary_bytes'], e['max_output_bytes']) for e in events[:2]] == [
        ('stderr', 4097, 4096), ('stdout', None, None)]
    assert [(e['stream'], e['exception']) for e in events[2:4]] == [
        ('stderr', dict(phase='unknown', exception_type='OSError', errno=13, winerror=None)),
        ('stdout', dict(phase='unknown', exception_type='RuntimeError', errno=None, winerror=None))]
    assert [(e['level'], e['action']) for e in events[:4]] == (
        [('WARNING', 'truncate_and_drain')] * 2 + [('WARNING', 'continue_process')] * 2)
    assert [e['code'] for e in events[-2:]] == ['output_limit', 'pipe_read']
    status = log.snapshot()
    assert status['schema'] == 'guanheng.process-log-status.v1'
    assert status['output_truncated_count'] == status['pipe_read_degraded_count'] == 2


def test_unrecognized_stderr_frames_count_but_only_log_first_eight(tmp_path):
    log = ProcessEventLog(tmp_path, 'test', 'qmt-quote-collector-process')
    bad = b'GH_MINUTE_TIMING invalid C:/PRIVATE_PATH --secret=PRIVATE_TOKEN\r\n'
    oversized = b'GH_MINUTE_MAINTENANCE ' + b'PRIVATE_TEXT' * 800 + b'\n'
    unknown = b'GH_PRIVATE_TOKEN ' + b'PRIVATE_PATH' + b'\n'
    malformed = b'GH_' + b'PRIVATE' * 7 + b'/PRIVATE_PATH\n'
    assert log.feed(0, bad) == len(bad)
    assert log.feed(1, bad[:9]) == 0
    assert log.feed(1, bad[9:]) == len(bad)
    assert log.feed(1, oversized[:9000]) == len(bad) + 9000
    frames = [bad, oversized, unknown, malformed, *([bad] * 20)]
    assert log.feed(1, oversized[9000:] + b''.join(frames[2:])) == sum(map(len, frames))
    valid = b'GH_MINUTE_MAINTENANCE scan_recovered\n'
    assert log.feed(1, valid) == sum(map(len, frames))
    assert log._structured_bytes == len(valid)
    assert log.snapshot()['unrecognized_structured_count'] == len(frames)
    events = _read_log(log, tmp_path)
    assert 'PRIVATE' not in json.dumps([events, log.snapshot()])
    assert [e['event'] for e in events] == ['unrecognized_structured_line'] * 8 + ['minute_maintenance_recovered']
    assert [(e['prefix'], e['line_bytes'], e['level']) for e in events[:8]] == [
        (prefix, len(frame), 'WARNING') for prefix, frame in zip(
            ['GH_MINUTE_TIMING', 'GH_MINUTE_MAINTENANCE', 'unknown', 'unknown'] + ['GH_MINUTE_TIMING'] * 4, frames)]


def test_unterminated_oversized_frame_keeps_its_full_byte_count(tmp_path):
    log = ProcessEventLog(tmp_path, 'test', 'qmt-quote-collector-process')
    tail = b'GH_MINUTE_TIMING ' + b'PRIVATE' * 1300
    assert log.feed(1, tail) == log.finish(1) == len(tail)
    event, summary = _read_log(log, tmp_path)
    assert event['event'] == 'unrecognized_structured_line'
    assert event['prefix'] == 'GH_MINUTE_TIMING'
    assert event['line_bytes'] == summary['bytes'] == len(tail)
    assert 'PRIVATE' not in json.dumps([event, summary])


def test_local_dat_miss_does_not_mask_subsequent_timing_reason(tmp_path, capsys, monkeypatch):
    stub = SimpleNamespace(
        owner=threading.get_ident(),
        closed=False,
        clock=lambda: 1.,
        c=dict(timeout_seconds=5, max_bytes=1024),
        closed_day_recovery=True,
        repository=SimpleNamespace(read_window=lambda *args, **kwargs: None),
    )
    stub._check = lambda: source_history_preparation.SourcePreparingMarket._check(stub)
    query = dict(exchange='SSE', code='560434', **{'from': 202612020931, 'to': 202612020932}, limit=2)
    grid = [202612020931, 202612020932]
    empty_cache = tmp_path / 'empty_cache'
    empty_cache.mkdir()

    # 1. Missing local .DAT (OSError) followed by source_history reply_pending
    log = ProcessEventLog(tmp_path / 'log1', 'test', 'qmt-quote-collector-process')
    (tmp_path / 'log1').mkdir()
    timing = quote_collection_service.MinuteRecoveryTiming(lambda: 1., lambda: 1796260655.)
    timing.symbol, timing.day = 'SSE.560434', '2026-12-02'
    with timing.active():
        assert source_history_preparation.SourcePreparingMarket.recover_local_day(
            stub, query, grid, empty_cache) == 0
        assert timing.reason == '-'
        assert any(stage.startswith('read_local_dat:') for stage in timing.stages)
        with pytest.raises(collection_maintenance.SourcePending):
            with timing.phase('source_history'):
                raise collection_maintenance.SourcePending('retained original history observation pending')
        assert timing.reason == 'reply_pending'
    timing.outcome = 'source_query_pending'
    timing.emit(always=True)
    raw = capsys.readouterr().err.encode('ascii')
    assert log.feed(1, raw) == 0
    event, = _read_log(log, tmp_path / 'log1')
    assert event['reason'] == 'reply_pending'

    # 2. CacheExportError fallback keeps timing.reason clear
    def raise_cache_error(*args, **kwargs):
        raise qmt_local_dat.CacheExportError('layout')

    monkeypatch.setattr(qmt_local_dat, 'read_stamped_minute_grid', raise_cache_error)
    timing_cache_err = quote_collection_service.MinuteRecoveryTiming(lambda: 1., lambda: 1796260655.)
    with timing_cache_err.active():
        assert source_history_preparation.SourcePreparingMarket.recover_local_day(
            stub, query, grid, empty_cache) == 0
        assert timing_cache_err.reason == '-'
        assert any(stage.startswith('read_local_dat:') for stage in timing_cache_err.stages)
    capsys.readouterr()

    # 3. SourcePending('local source deadline') still propagates and classifies as 'deadline'
    def raise_deadline(*args, **kwargs):
        raise collection_maintenance.SourcePending('local source deadline')

    monkeypatch.setattr(qmt_local_dat, 'read_stamped_minute_grid', raise_deadline)
    timing_deadline = quote_collection_service.MinuteRecoveryTiming(lambda: 1., lambda: 1796260655.)
    with timing_deadline.active():
        with pytest.raises(collection_maintenance.SourcePending, match='local source deadline'):
            source_history_preparation.SourcePreparingMarket.recover_local_day(
                stub, query, grid, empty_cache)
        assert timing_deadline.reason == 'deadline'
    capsys.readouterr()
