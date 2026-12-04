"""服务组通过真实 FastAPI 入口读取隔离收据，PID 来自测试自身及已退出的测试进程。"""
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT/'apps/guanheng'), str(ROOT/'integrations')]
from guanheng_app.app import create_app
from guanheng_app.operations import observe_service_group
from guanheng_app.settings import ConsoleSettings


def write(path, value):
    path.write_text(json.dumps(value), encoding='utf8')


def member(root, role):
    folder = root / str(uuid4())
    folder.mkdir()
    pointer, status = folder/'CURRENT.json', folder/'status.json'
    value = dict(schema='guanheng.wt-runtime-status.v1', control_id=str(uuid4()), instance_id=str(uuid4()),
                 configuration_sha256='a'*64, pid=os.getpid(), ready=True, state='ready',
                 components={role: dict(pid=os.getpid(), ready=True, state='ready', forced=False, pending=False)})
    write(status, value)
    write(pointer, dict(schema='guanheng.wt-current.v1', wt_control_id=value['control_id'],
                        wt_instance_id=value['instance_id'], wt_configuration_sha256=value['configuration_sha256'],
                        wt_status_file=str(status)))
    return dict(label=role, wt_current_file=str(pointer)), status, value


def catalog(root, rows):
    path = root/'private-catalog.json'
    write(path, dict(schema='guanheng.wt-instance-catalog.v1', instances=rows))
    return path


def get(client):
    response = client.get('/v1/ui/operations/status')
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    return response.json()


def test_without_catalog_preserves_healthy_primary(tmp_path):
    row, _, _ = member(tmp_path, 'collection')
    with TestClient(create_app(ConsoleSettings(wt_current_file=row['wt_current_file'], wt_instance_catalog=''))) as client:
        value = get(client)
    assert value['schema_version'] == 'guanheng.operations.v2'
    assert value['collection']['state'] == 'ready' and value['collection']['ready']
    assert 'service_group' not in value


def test_primary_fault_keeps_historical_reason_and_forced_cleanup(tmp_path):
    row, status, raw = member(tmp_path, 'collection')
    raw.update(state='faulted', ready=False, error_code='component_runtime_collection')
    raw['components']['collection'].update(state='faulted', ready=False, error_code='output_limit', forced=True)
    write(status, raw)
    with TestClient(create_app(ConsoleSettings(wt_current_file=row['wt_current_file'], wt_instance_catalog=''))) as client:
        process = get(client)['collection']
    assert process['state'] == 'faulted' and process['forced'] is True
    assert '进程输出超过限额' in process['error'] and '强制回收' in process['error']


def test_seven_live_services_then_collection_failure_and_recovery(tmp_path, monkeypatch):
    # 旧路由仅见主实例。同行 history 的退出及采集首错需各自保留。
    roles = ('account_host', 'collection', 'trade_host', 'host', 'execution', 'analysis_window', 'analysis_host')
    members = [member(tmp_path, role) for role in roles]
    rows = [entry[0] for entry in members]
    rows[-1]['label'] = str(tmp_path/'private-config.token')
    monkeypatch.setenv('GUANHENG_WT_INSTANCE_CATALOG', str(catalog(tmp_path, rows[1:])))
    monkeypatch.setenv('GUANHENG_WT_CURRENT_FILE', rows[0]['wt_current_file'])
    _, status, raw = members[1]
    raw['components']['collection'].update(command=['--token', 'test-credential'], internal_path=str(tmp_path))
    with TestClient(create_app(ConsoleSettings.from_environment())) as client:
        healthy = get(client)
        assert healthy['collection']['state'] == 'disabled'
        assert healthy['service_group']['counts'] == dict(total=7, ready=7, degraded=0, faulted=0)
        raw.update(state='faulted', ready=False, error_code='component_runtime_collection')
        raw['components']['history'] = dict(raw['components']['collection'], state='closed', ready=False, pid=None)
        raw['components']['collection'].update(state='faulted', ready=False, error_code='output_limit')
        write(status, raw)
        receipt = status.read_bytes()
        value = get(client)
        group = value['service_group']
        assert group['state'] == 'faulted' and group['faulted_services'] == ['行情采集']
        assert group['counts'] == dict(total=7, ready=6, degraded=0, faulted=1)
        service = group['services'][1]
        collection, history = service['components']
        assert set(service) == {'name', 'state', 'ready', 'pid_alive', 'issues', 'components'}
        assert set(collection) == set(service) - {'components'}
        assert dict(code='output_limit', label='进程输出超过限额') in collection['issues']
        assert not history['ready'] and not group['services'][1]['ready']
        assert group['services'][1]['pid_alive'] is True
        text = repr(value)
        for private in ('private-config', 'private-catalog', tmp_path.name, 'status.json', 'CURRENT.json',
                        '--token', 'test-credential', raw['control_id']):
            assert private not in text
        assert status.read_bytes() == receipt
        assert client.get('/v1/ui/operations/status', params={'wt_current_file': str(status)}).status_code == 422
        new_row, _, _ = member(tmp_path, 'collection')
        # 原进程仍报故障；只切换 CURRENT 即可恢复到新代。
        write(Path(rows[1]['wt_current_file']), json.loads(Path(new_row['wt_current_file']).read_bytes()))
        assert get(client)['service_group']['counts']['ready'] == 7


@pytest.mark.parametrize('which', ['runtime', 'component'])
def test_stale_ready_with_exited_pid_is_faulted(tmp_path, which):
    row, status, raw = member(tmp_path, 'collection')
    with subprocess.Popen([sys.executable, '-c', 'pass']) as child:
        assert child.wait(timeout=10) == 0
    (raw if which == 'runtime' else raw['components']['collection'])['pid'] = child.pid
    write(status, raw)
    with TestClient(create_app(ConsoleSettings(wt_instance_catalog=str(catalog(tmp_path, [row]))))) as client:
        group = get(client)['service_group']
    service = group['services'][0]
    dead = service if which == 'runtime' else service['components'][0]
    assert group['faulted_services'] == ['行情采集'] and not service['ready']
    assert dead['pid_alive'] is False and dict(code='pid_inactive', label='进程已退出') in dead['issues']


def test_degradation_faults_and_private_values_stay_separate(tmp_path):
    rows = []
    for role in ('collection', 'history', 'execution', 'host', 'analysis_window'):
        row, status, raw = member(tmp_path, role)
        rows.append(row)
        component = raw['components'][role]
        if role == 'collection':
            component['warning_codes'] = ['output_truncated', 'pipe_read_degraded', 'unrecognized_structured_line',
                                          'test-credential']
        elif role == 'history':
            component.update(state='faulted', ready=False, error_code='pipe_read')
        elif role == 'execution':
            component.pop('pid')
        elif role == 'host':
            component.update(ready=False, error_code='test-credential')
        else:
            # 分析窗口在宿主内运行，其公开协议没有独立子进程。
            component.update(schema='guanheng.analysis-window-process-status.v1')
            component.pop('pid')
        write(status, raw)
    settings = ConsoleSettings(wt_instance_catalog=str(catalog(tmp_path, rows)))
    group = observe_service_group(settings.wt_instance_catalog, monotonic()+2)
    assert group['counts'] == dict(total=5, ready=1, degraded=1, faulted=3)
    assert group['degraded_services'] == ['行情采集']
    service = group['services'][0]
    assert service['ready'] and service['state'] == 'degraded'
    assert [i['label'] for i in service['components'][0]['issues']] == [
        '进程输出已截断', '进程输出读取已降级', '发现未识别的结构化诊断行']
    assert '进程输出读取失败' in repr(group['services'][1])
    assert group['services'][2]['components'][0]['pid_alive'] is None
    assert 'test-credential' not in repr(group)


def test_changed_catalog_and_unreadable_member_are_local(tmp_path):
    first, second = tmp_path/'one', tmp_path/'two'
    first.mkdir()
    second.mkdir()
    row, _, _ = member(first, 'history')
    rows = [member(second, role)[0] for role in ('host', 'execution')]
    Path(rows[1]['wt_current_file']).unlink()
    for path, faults, ready in [(catalog(first, [row]), [], 1), (catalog(second, rows), ['策略执行'], 1)]:
        with TestClient(create_app(ConsoleSettings(wt_instance_catalog=str(path)))) as client:
            group = get(client)['service_group']
            assert group['faulted_services'] == faults and group['counts']['ready'] == ready
    with TestClient(create_app(ConsoleSettings(wt_instance_catalog=str(tmp_path/'missing')))) as client:
        assert get(client)['service_group']['state'] == 'unavailable'


def test_missing_runtime_pid_and_bad_member_leave_other_service_visible(tmp_path):
    row, status, raw = member(tmp_path, 'host')
    del raw['pid']
    write(status, raw)
    other, _, _ = member(tmp_path, 'collection')
    path = catalog(tmp_path, [row, {'label': 'history', 'wt_current_file': 'relative.json'}, other])
    group = observe_service_group(str(path), monotonic()+2)
    assert group['faulted_services'] == ['QMT通信', '历史查询']
    assert group['services'][0]['pid_alive'] is None
    assert group['services'][2]['ready']
    assert group['counts'] == dict(total=3, ready=1, degraded=0, faulted=2)


def test_formal_seven_service_names_preserved_and_private_labels_redacted(tmp_path):
    formal = ('历史补齐', '证券资料', '行情采集', '报价查询', '日更批读', '日线与资料', '交易与策略')
    rows = []
    for name in formal:
        row, _, _ = member(tmp_path, 'host')
        row['label'] = name
        rows.append(row)
    with TestClient(create_app(ConsoleSettings(wt_instance_catalog=str(catalog(tmp_path, rows))))) as client:
        group = get(client)['service_group']
    assert [svc['name'] for svc in group['services']] == list(formal)
    assert group['counts'] == dict(total=7, ready=7, degraded=0, faulted=0)

    bad_row, _, _ = member(tmp_path, 'host')
    bad_row['label'] = str(tmp_path / 'secret-token')
    group2 = observe_service_group(str(catalog(tmp_path, [bad_row])), monotonic() + 2)
    assert [svc['name'] for svc in group2['services']] == ['WT 服务 1']
    assert 'secret-token' not in repr(group2)


def test_transient_pending_retries_within_budget_and_isolated_timeout(tmp_path, monkeypatch):
    from guanheng_app import wt_runtime_observation as obs
    from guanheng_market_client.runtime_status import CollectionStatusPending

    row1, _, _ = member(tmp_path, 'collection')
    row1['label'] = '行情采集'
    row2, _, _ = member(tmp_path, 'host')
    row2['label'] = '报价查询'
    real_read = obs.read_status_snapshot
    calls = {'transient': 0}

    def flaky_read(path, max_bytes=65536):
        if Path(path) == Path(row1['wt_current_file']) and calls['transient'] == 0:
            calls['transient'] += 1
            raise CollectionStatusPending()
        return real_read(path, max_bytes)

    monkeypatch.setattr(obs, 'read_status_snapshot', flaky_read)
    group = observe_service_group(str(catalog(tmp_path, [row1, row2])), monotonic() + 2)
    assert calls['transient'] == 1
    assert group['counts'] == dict(total=2, ready=2, degraded=0, faulted=0)

    def stuck_first(path, max_bytes=65536):
        if Path(path) == Path(row1['wt_current_file']):
            raise CollectionStatusPending()
        return real_read(path, max_bytes)

    monkeypatch.setattr(obs, 'read_status_snapshot', stuck_first)
    started = monotonic()
    degraded_group = observe_service_group(str(catalog(tmp_path, [row1, row2])), started + 2)
    assert monotonic() - started < 0.8
    assert degraded_group['faulted_services'] == ['行情采集']
    assert degraded_group['counts'] == dict(total=2, ready=1, degraded=0, faulted=1)


def test_wt_supervisor_warning_flows_to_observer_service_group(tmp_path, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace
    monkeypatch.syspath_prepend(str(ROOT / 'apps/wt_runtime'))
    from guanheng_wt_runtime.managed_local_process import ManagedLocalProcess

    wt_ctrl = tmp_path / 'wt-ctrl'
    wt_ctrl.mkdir()
    owner = ManagedLocalProcess(SimpleNamespace(control_root=wt_ctrl, startup_seconds=5, stop_seconds=5,
                                                max_output_bytes=32, pythonw=sys._base_executable))
    try:
        owner._state, owner._host_pid = 'ready', os.getpid()
        owner._reader(1, BytesIO(b'GH_MINUTE_TIMING bad PRIVATE\n' + b'x' * 64))
        comp_status = owner.status()
        assert comp_status['warning_codes'] == ['output_truncated', 'unrecognized_structured_line']
        comp_status.update(pending=False, forced=False)

        row, status_path, raw = member(tmp_path, 'collection')
        row['label'] = '行情采集'
        raw['components']['collection'] = comp_status
        write(status_path, raw)

        with TestClient(create_app(ConsoleSettings(wt_instance_catalog=str(catalog(tmp_path, [row]))))) as client:
            group = get(client)['service_group']
        assert group['state'] == 'degraded'
        assert group['degraded_services'] == ['行情采集']
        assert group['faulted_services'] == []
        svc = group['services'][0]
        assert svc['ready'] is True
        labels = [issue['label'] for issue in svc['components'][0]['issues']]
        assert labels == ['进程输出已截断', '发现未识别的结构化诊断行']
    finally:
        assert owner._diagnostic.drain(5)


def test_qmt_public_status_is_current_and_separate_from_order_authority(tmp_path):
    from time import time_ns
    member_row, path, value = member(tmp_path, 'wtpy_channel')
    settings = ConsoleSettings(wt_instance_catalog=str(catalog(tmp_path, [member_row])))
    with TestClient(create_app(settings)) as client:
        # 文件当前有新 mtime，但业务状态的产生时刻已过期。
        value['published_at_ms'] = time_ns() // 1_000_000 - 31000
        write(path, value)
        assert get(client)['service_group']['faulted_services'] == ['wtpy 只读交易通道']
        value['published_at_ms'] = time_ns() // 1_000_000
        write(path, value)
        group = get(client)['service_group']
        assert group['state'] == 'ready'
        assert group['services'][0]['components'][0]['name'] == 'wtpy 只读交易通道'
        assert str(tmp_path) not in json.dumps(group)
