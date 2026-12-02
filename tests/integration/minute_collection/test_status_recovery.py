"""采集管理入口验证状态文件失败后继续采集并按原节拍恢复。"""
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from guanheng_wt_runtime.quote_collection_process import QuoteCollectionProcess, QuoteCollectionProcessConfig
from guanheng_wt_runtime.runtime_diagnostics import ProcessEventLog
from integrations.guanheng import collection_maintenance, quote_collection_service


@pytest.fixture
def running_collector(tmp_path, monkeypatch):
    """以真实私有文件发布验证采集入口，仅替换上游数据和运行节拍。"""
    service = quote_collection_service
    control_id = str(uuid4())
    control = tmp_path / control_id
    collection_status = dict.fromkeys((
        'phase', 'error', 'generation', 'connected', 'receiver_failure', 'receiver_cleanup_failure',
        'latest_source_time_ms', 'observed_wall_time', 'recent_disconnects'))
    collection = Mock(closed_complete=True)
    collection.status.return_value = collection_status
    maintenance = Mock(completion=None, last_error_type=None, c=dict(retry_seconds=60))
    native = json.dumps({'basefiles': {'contract': str(tmp_path / 'contracts.json')}}).encode()
    monkeypatch.setattr(service, '_configuration', lambda *args: (
        dict(archive_session=None, maintenance={'path': str(tmp_path / 'maintenance.json'), 'sha256': '0' * 64},
             status_interval_seconds=5), {'symbols': ['510300.SH']}, native, tmp_path, tmp_path))
    monkeypatch.setattr(service, '_read', Mock(return_value=b'{}'))
    monkeypatch.setattr(service, '_WriterOwnership', Mock())
    monkeypatch.setattr(service, 'QuoteCollection', Mock(return_value=collection))
    monkeypatch.setattr(collection_maintenance, 'MinuteCollectionMaintenance', Mock(return_value=maintenance))
    stop = Mock()
    monkeypatch.setattr(service, '_stop', stop)
    ticks = iter(range(0, 50, 5))
    monkeypatch.setattr(service, 'time', SimpleNamespace(monotonic=lambda: next(ticks), time=lambda: 1, sleep=Mock()))
    return SimpleNamespace(service=service, control_id=control_id, control=control,
                           collection=collection, maintenance=maintenance, stop=stop)


@pytest.mark.parametrize('failed_projection', ('status.json', 'coverage.json', 'minute-maintenance.json'))
def test_projection_write_failure_preserves_collection_and_retries(tmp_path, monkeypatch, capsys, failed_projection,
                                                                  running_collector):
    service = running_collector.service
    control = running_collector.control
    collection = running_collector.collection
    maintenance = running_collector.maintenance
    maintenance.snapshot.side_effect = lambda: dict(completed=maintenance.step.call_count)
    running_collector.stop.side_effect = [None, None, None, 100]
    publish = service.publish_projection
    attempts = []
    sibling_files = []
    names = ('status.json', 'coverage.json', 'minute-maintenance.json')

    def write(directory, name, value, replace=False):
        if name == failed_projection:
            attempts.append(name)
            if len(attempts) == 2:
                sibling_files.extend(sibling for sibling in names if (directory / sibling).exists())
            if len(attempts) <= 2:
                raise PermissionError('status destination unavailable')
        return publish(directory, name, value, replace)

    monkeypatch.setattr(service, 'publish_projection', write)
    assert service.serve(tmp_path, '0' * 64, control, running_collector.control_id) == 0
    assert attempts == [failed_projection] * 3
    assert sibling_files == [name for name in names if name != failed_projection]
    assert collection.check_health.call_count == maintenance.step.call_count == 3
    collection.close.assert_called_once_with(100)
    assert (control / 'closed.json').exists()
    assert all((control / name).exists() for name in names)
    assert json.loads((control / 'minute-maintenance.json').read_bytes()) == {'completed': 2}
    log = capsys.readouterr().err
    assert log.count(f'GH_COLLECTION_PROJECTION {failed_projection} failed PermissionError - -') == 1
    assert log.count(f'GH_COLLECTION_PROJECTION {failed_projection} recovered') == 1
    diagnostic = ProcessEventLog(tmp_path, 'test', 'qmt-quote-collector-process')
    frames = [line.encode('ascii') for line in log.splitlines(keepends=True)
              if line.startswith('GH_COLLECTION_PROJECTION ')]
    assert all(len(frame) <= 160 and diagnostic.feed(1, frame) == 0 for frame in frames)
    assert diagnostic._structured_bytes == sum(map(len, frames))
    assert diagnostic.drain(5)
    events = [json.loads(line) for line in (tmp_path / 'process-events.jsonl').read_bytes().splitlines()]
    assert [(event['event'], event['file']) for event in events] == [
        ('collection_projection_failed', failed_projection), ('collection_projection_recovered', failed_projection)]


@pytest.mark.parametrize('phase', ('startup', 'reader'))
def test_maintenance_failure_keeps_realtime_collection_running(tmp_path, monkeypatch, capsys, phase, running_collector):
    service = running_collector.service
    collection = running_collector.collection
    maintenance = running_collector.maintenance
    maintenance.snapshot.return_value = {}
    running_collector.stop.side_effect = [None, None, None, 100]
    if phase == 'startup':
        monkeypatch.setattr(collection_maintenance, 'MinuteCollectionMaintenance',
                            Mock(side_effect=[ValueError('missing optional setup'), maintenance]))
    else:
        maintenance.step.side_effect = [RuntimeError('collection standard reader initialization failed'), True, True]
    assert service.serve(tmp_path, '0' * 64, running_collector.control, running_collector.control_id) == 0
    assert collection.check_health.call_count == 3
    collection.close.assert_called_once_with(100)
    stage = 'start' if phase == 'startup' else 'step'
    stderr = capsys.readouterr().err
    assert f'GH_MINUTE_MAINTENANCE {stage}_failed' in stderr
    assert f'GH_MINUTE_MAINTENANCE {stage}_recovered' in stderr


def test_maintenance_publishes_changed_content_and_recovers_missing_file(tmp_path, monkeypatch, running_collector):
    service = running_collector.service
    control = running_collector.control
    name = 'minute-maintenance.json'
    publish = service.publish_projection
    attempts = []
    heartbeats = []
    states = iter(((100, 90), (101, 90), (102, 92), (103, 90), (104, 90), (105, 90)))
    running_collector.stop.side_effect = [None] * 6 + [100]

    def snapshot():
        observed_at, row_observed_at = next(states)
        if observed_at == 105:
            (control / name).unlink()
        return dict(observed_at=observed_at, rows=[dict(observed_at=row_observed_at)])

    def write(directory, file, value, replace=False):
        if file == 'status.json':
            heartbeats.append(file)
        if file == name:
            attempts.append(value['observed_at'])
            if value['observed_at'] == 102:
                raise PermissionError('status destination unavailable')
        return publish(directory, file, value, replace)

    running_collector.maintenance.snapshot.side_effect = snapshot
    monkeypatch.setattr(service, 'publish_projection', write)
    assert service.serve(tmp_path, '0' * 64, control, running_collector.control_id) == 0
    assert attempts == [100, 102, 103, 105]
    assert len(heartbeats) == 6
    assert json.loads((control / name).read_bytes())['observed_at'] == 105


def test_projection_recovery_logs_do_not_stop_the_managed_collector(tmp_path):
    owner = QuoteCollectionProcess(QuoteCollectionProcessConfig(
        pythonw=str(tmp_path / 'pythonw.exe'), pythonw_sha256='0' * 64,
        entry=str(tmp_path / 'collector.py'), entry_sha256='0' * 64,
        configuration=str(tmp_path / 'configuration.json'), configuration_sha256='0' * 64,
        control_root=str(tmp_path), startup_seconds=10, stop_seconds=10, max_output_bytes=1024))
    # 反复失败和恢复的诊断输出超过普通输出限额，仍应各自保存而且继续采集。
    failed = b'GH_COLLECTION_PROJECTION coverage.json failed PermissionError 5 13\r\n'
    recovered = b'GH_COLLECTION_PROJECTION coverage.json recovered\r\n'
    bad = b'GH_COLLECTION_PROJECTION coverage.json recovered PRIVATE\n'
    log = owner._diagnostic
    assert log.feed(1, failed[:13]) == 0
    owner._reader(1, BytesIO(failed[13:] + recovered + (failed + recovered) * 15 + bad))
    assert owner.status()['error_code'] is None
    assert log.drain(5)
    body = (tmp_path / 'process-events.jsonl').read_text(encoding='utf8')
    assert 'PRIVATE' not in body
    events = [json.loads(line) for line in body.splitlines()]
    errors = [entry for entry in events if entry['event'] == 'collection_projection_failed']
    assert len(errors) == 16
    assert (errors[0]['file'], errors[0]['exception_type'], errors[0]['winerror'], errors[0]['errno']) == (
        'coverage.json', 'PermissionError', 5, 13)
    assert sum(entry['event'] == 'collection_projection_recovered' for entry in events) == 16


def test_minute_timing_survives_split_pipe_reads_and_output_budget(tmp_path, capsys):
    owner = QuoteCollectionProcess(QuoteCollectionProcessConfig(
        pythonw=str(tmp_path / 'pythonw.exe'), pythonw_sha256='0' * 64,
        entry=str(tmp_path / 'collector.py'), entry_sha256='0' * 64,
        configuration=str(tmp_path / 'configuration.json'), configuration_sha256='0' * 64,
        control_root=str(tmp_path), startup_seconds=10, stop_seconds=10, max_output_bytes=1024))
    now = [10.]
    timing = quote_collection_service.MinuteRecoveryTiming(lambda: now[0], lambda: 1795708859.)
    timing.symbol, timing.day = 'SSE.510300', '2026-11-26'
    timing.outcome, timing.retry_ms, timing.ready_delay_ms = 'source_query_pending', 60000, 49000
    for stage in ('reference', 'scan_archive', 'schedule', 'resume_requests', 'expected_minutes', 'read_local_dat'):
        with timing.phase(stage):
            now[0] += 18.
    timing.emit(queued=10, retries=2, always=True)
    raw = capsys.readouterr().err.encode()
    assert len(raw) > 160
    assert owner._diagnostic.feed(1, raw[:170]) == 0
    malformed = raw.replace(b'scan_archive', b'secret_value')
    warnings = (b'GH_MINUTE_MAINTENANCE scan_failed PermissionError 13 32\n'
                b'GH_MINUTE_MAINTENANCE scan_recovered\n')
    owner._reader(1, BytesIO(raw[170:] + raw * 8 + malformed + warnings))
    assert owner.status()['error_code'] is None
    assert owner._diagnostic.drain(5)
    events = [json.loads(line) for line in (tmp_path / 'process-events.jsonl').read_text(encoding='utf8').splitlines()]
    timings = [event for event in events if event['event'] == 'minute_recovery_timing']
    assert len(timings) == 9
    assert timings[0]['symbol'] == 'SSE.510300'
    assert timings[0]['trading_day'] == '2026-11-26'
    assert timings[0]['elapsed_ms'] == 108000
    assert timings[0]['ready_delay_ms'] == 49000
    assert timings[0]['stages'][-1] == dict(phase='read_local_dat', offset_ms=90000, elapsed_ms=18000)
    failures = [event for event in events if event['event'] == 'minute_maintenance_failed']
    assert [(event['phase'], event['errno'], event['winerror']) for event in failures] == [('scan', 13, 32)]
    assert any(event['event'] == 'minute_maintenance_recovered' for event in events)
