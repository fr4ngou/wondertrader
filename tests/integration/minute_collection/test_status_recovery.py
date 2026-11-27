"""采集管理入口验证状态文件失败后继续采集并按原节拍恢复。"""
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from guanheng_wt_runtime.quote_collection_process import QuoteCollectionProcess, QuoteCollectionProcessConfig
from integrations.guanheng import collection_maintenance, quote_collection_service


@pytest.mark.parametrize('failed_projection', ('status.json', 'coverage.json', 'minute-maintenance.json'))
def test_projection_write_failure_preserves_collection_and_retries(tmp_path, monkeypatch, capsys, failed_projection):
    service = quote_collection_service
    control_id = str(uuid4())
    control = tmp_path / control_id
    collection_status = dict.fromkeys((
        'phase', 'error', 'generation', 'connected', 'receiver_failure', 'receiver_cleanup_failure',
        'latest_source_time_ms', 'observed_wall_time', 'recent_disconnects'))
    collection = Mock(closed_complete=True)
    collection.status.return_value = collection_status
    maintenance = Mock()
    maintenance.snapshot.side_effect = lambda: dict(completed=maintenance.step.call_count)
    native = json.dumps({'basefiles': {'contract': str(tmp_path / 'contracts.json')}}).encode()
    monkeypatch.setattr(service, '_configuration', lambda *args: (
        dict(archive_session=None, maintenance={'path': str(tmp_path / 'maintenance.json'), 'sha256': '0' * 64},
             status_interval_seconds=5), {'symbols': ['510300.SH']}, native, tmp_path, tmp_path))
    # 使用运行入口的真实私有文件发布。仅替换外部采集、历史请求和行情合约读取。
    monkeypatch.setattr(service, '_read', Mock(return_value=b'{}'))
    monkeypatch.setattr(service, '_WriterOwnership', Mock())
    monkeypatch.setattr(service, 'QuoteCollection', Mock(return_value=collection))
    monkeypatch.setattr(collection_maintenance, 'MinuteCollectionMaintenance', Mock(return_value=maintenance))
    stop = Mock(side_effect=[None, None, None, 100])
    monkeypatch.setattr(service, '_stop', stop)
    ticks = iter(range(0, 50, 5))
    monkeypatch.setattr(service, 'time', SimpleNamespace(monotonic=lambda: next(ticks), time=lambda: 1, sleep=Mock()))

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
    assert service.serve(tmp_path, '0' * 64, control, control_id) == 0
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
