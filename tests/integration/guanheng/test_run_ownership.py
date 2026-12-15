"""Read-only process evidence tests. No native channel or real signal is used."""
from hashlib import sha256
import json
import os
from time import monotonic, time
from uuid import uuid4

import pytest

from guanheng_app import native_wt_monitor, process_evidence, strategy_control
from guanheng_app.job_publication import atomic, read
from guanheng_app.native_wt_monitor import NativeWtMonitor
from guanheng_app.run_admission import Admission
from guanheng_app.settings import ConsoleSettings
from guanheng_app.strategy_control import StrategyControl


def setup_run(tmp_path):
    run = uuid4().hex
    snapshot = dict(run_id=run, settings={'strategy': 'hft_if'}, digest='a' * 64)
    status = tmp_path/'runs'/run/'status.json'
    status.parent.mkdir(parents=True)
    monitor = NativeWtMonitor(tmp_path/'mock.json')
    monitor.bound_group = lambda: 'mock'
    registration = dict(group_id='mock', registered=True, running=True, snapshot=snapshot)
    monitor.registration = lambda _: registration
    control = StrategyControl(ConsoleSettings(), monitor, Admission(tmp_path/'ops'), None, runs_root=tmp_path/'runs')
    control._record(dict(action='start', group_id='mock', run_id=run, operation_id=uuid4().hex,
                         registration_digest=snapshot['digest'], state='succeeded', submitted=True))
    operation = dict(action='stop', group_id='mock', run_id=run, operation_id=uuid4().hex, state='running')
    return control, registration, operation, status


def test_bad_heartbeat_allows_cooperative_stop_but_no_automatic_kill(tmp_path, monkeypatch):
    control, registration, operation, status = setup_run(tmp_path)
    process = {'pid': 123, 'created': 'old'}
    monkeypatch.setattr(strategy_control, 'identity', lambda _, **kwargs: process or None)
    atomic(status, dict(run_id=operation['run_id'], pid=123, process_created='old', sequence=1, heartbeat_at=time()))
    assert control.current_run(monotonic()+1)['state'] == 'running'
    status.write_text('{')
    current = control.current_run(monotonic()+1)
    assert current['state'] == 'unknown' and not current.get('target_conflict')

    control.monitor.control = lambda *a, **k: pytest.fail('must not kill without a stop acknowledgement')
    control._stop(operation, monotonic()+1)
    assert read(status.with_name('stop-request.json'))['operation_id'] == operation['operation_id']
    assert control.pending()[0]['stop_timeout']
    process.clear()
    registration.update(running=False)
    assert control.current_run(monotonic()+1)['state'] == 'stopped'
    assert not control.pending()


def test_lost_monitor_orphan_receives_only_run_scoped_request(tmp_path, monkeypatch):
    control, registration, operation, status = setup_run(tmp_path)
    monkeypatch.setattr(strategy_control, 'identity', lambda _, **kwargs: dict(pid=123, created='original'))
    registration.update(running=False)
    atomic(status.with_name('expected.json'), {'run_id': operation['run_id']})
    atomic(status, dict(run_id=operation['run_id'], pid=123, process_created='original',
                        sequence=1, heartbeat_at=time()))
    assert control.current_run(monotonic()+1)['state'] == 'unknown'
    control.monitor.control = lambda *args, **kwargs: None
    control._stop(operation, monotonic()+1)
    assert read(status.with_name('stop-request.json')) == {k: operation[k] for k in ('run_id','operation_id')}
    assert control.current_run(monotonic()+1)['state'] == 'unknown'
    monkeypatch.setattr(strategy_control, 'identity', lambda _, **kwargs: None)
    assert control.current_run(monotonic()+1)['state'] == 'stopped'
    assert not control.pending()


def test_stop_rejects_different_process_and_releases_unsent_operation(tmp_path, monkeypatch):
    control, registration, operation, status = setup_run(tmp_path)
    def reused(pid, *, expected_created, raise_on_mismatch):
        assert pid == 123 and expected_created == 'original' and raise_on_mismatch
        raise process_evidence.ProcessIdentityChanged('Process creation time changed')

    monkeypatch.setattr(strategy_control, 'identity', reused)
    atomic(status, dict(run_id=operation['run_id'], pid=123, process_created='original',
                        sequence=1, heartbeat_at=time()))
    assert control.current_run(monotonic()+1)['target_conflict']
    with pytest.raises(LookupError):
        control._stop(operation, monotonic()+1)
    control._record(operation, state='unknown', submitted=False)
    registration.update(snapshot=None)
    assert control.current_run(monotonic()+1)['state'] == 'awaiting_report'
    assert not control.pending()


def test_stopped_strategy_is_recognized_when_reused_windows_pid_cannot_be_waited_on(tmp_path, monkeypatch):
    import ctypes
    from ctypes import wintypes
    from types import SimpleNamespace

    control, registration, operation, status = setup_run(tmp_path)
    atomic(status, dict(run_id=operation['run_id'], pid=123, process_created='100', sequence=1, heartbeat_at=time()))
    accesses = []

    def open_process(access, _, pid):
        assert pid == 123
        accesses.append(access)
        if access != 0x1000:
            raise PermissionError('wait access denied')
        return 42

    def process_times(handle, creation, *other):
        assert handle == 42
        ctypes.cast(creation, ctypes.POINTER(wintypes.FILETIME)).contents.dwLowDateTime = 200
        return True

    winapi = SimpleNamespace(OpenProcess=open_process, GetExitCodeProcess=lambda _: 259, CloseHandle=lambda _: None)
    monkeypatch.setattr(process_evidence, 'os', SimpleNamespace(name='nt'))
    for name, value in dict(_winapi=winapi, _get_times=process_times, ctypes=ctypes, w=wintypes).items():
        monkeypatch.setattr(process_evidence, name, value, raising=False)
    assert control.current_run(monotonic() + 1)['target_conflict']
    registration['running'] = False
    assert control.current_run(monotonic() + 1)['state'] == 'stopped'
    assert accesses == [0x1000, 0x1000]


def test_switch_does_not_consume_previous_groups_cached_trades(tmp_path, monkeypatch):
    monitor = NativeWtMonitor(tmp_path/'mock.json')
    monitor.config = dict(group_id='mock')
    monitor.auth = {}
    folder = tmp_path/'src'
    (folder/'.guanheng-runs').mkdir(parents=True)
    group = dict(id='mock', info='guanheng.manifest.v1', running=True)
    watch = {'folder':str(folder)}
    monitor._group = lambda _: group
    calls = []
    def post(route, *args):
        calls.append(route)
        return dict(config=watch, strategies=['demo'], channels=['mock'])
    monitor._post = post
    clock = [100]
    monkeypatch.setattr(native_wt_monitor, 'monotonic', lambda: clock[0])
    for key in ['a','b']:
        group['path'] = str(tmp_path/key)
        raw = json.dumps(dict(entry='run.py', instruments=[], benchmarks=[], parameters={},
                              strategy='demo', runtime_dir=group['path'])).encode()
        relative = '.guanheng-runs/' + sha256(b'mock/'+raw).hexdigest()+'.json'
        (folder/relative).write_bytes(raw)
        watch['param'] = 'run.py --settings '+relative
        calls.clear()
        assert monitor._read_group(1000,None)['results_pending']
        with pytest.raises(RuntimeError):
            monitor._read_group(1000,'demo')
        assert set(calls) == {'qrymon'}
        clock[0] += 62
        assert monitor._read_group(1000,None)['strategies'] == ['demo']
    group['path'] = str(folder)
    assert monitor._registered_snapshot(group, watch) is None


@pytest.mark.skipif(os.name != 'posix', reason='POSIX group ownership')
def test_no_signal_to_unverified_group(monkeypatch):
    monkeypatch.setattr(process_evidence, 'identity', lambda _: None)
    monkeypatch.setattr(process_evidence, '_process_rows', lambda _: [dict(pid=99, group=11)])
    monkeypatch.setattr(os, 'killpg', lambda *_: pytest.fail('must not signal an unverified group'))
    monkeypatch.setattr(process_evidence, '_linux_boot', lambda: 'boot')
    with pytest.raises(ValueError):
        process_evidence.signal_engine(dict(pid=11, created='boot:1'), force=True)


@pytest.mark.skipif(os.name != 'posix', reason='POSIX group ownership')
def test_force_recovery_keeps_evidence_if_the_leader_exits_between_group_signals(monkeypatch):
    processes = {
        11: dict(pid=11, group=11, created='boot:1'),
        12: dict(pid=12, group=11, created='boot:2'),
        99: dict(pid=99, group=99, created='boot:3'),
        100: dict(pid=100, group=100, created='boot:4'),
    }
    monkeypatch.setattr(process_evidence, '_linux_boot', lambda: 'boot')
    monkeypatch.setattr(process_evidence, '_process_rows', lambda _: iter(processes.values()))
    monkeypatch.setattr(process_evidence, 'identity', lambda pid: (
        dict(pid=pid, created=processes[pid]['created']) if pid in processes else None))
    signals = []

    def signal_group(group, reason):
        signals.append(group)
        # A concurrent native exit can withdraw the leader's authority while the Web is recovering the job.
        if len(signals) == 1:
            del processes[11]

    monkeypatch.setattr(os, 'killpg', signal_group)
    process_evidence.signal_engine(dict(pid=11, created='boot:1'), force=True)
    assert signals == [99, 100, 11]


def test_watchdog_restart_during_initialization_needs_process_evidence(tmp_path, monkeypatch):
    c, reg, op, status = setup_run(tmp_path)
    reg.update(running=False, pid=123)
    monkeypatch.setattr(strategy_control, 'identity', lambda _, **kwargs: dict(pid=123, created='original'))
    assert c.current_run(monotonic()+1)['state'] == 'unknown'
    reg.pop('pid')
    assert c.current_run(monotonic()+1)['state'] == 'unknown'
    atomic(status.with_name('process.json'), dict(run_id=op['run_id'], pid=123, process_created='original'))
    assert c.current_run(monotonic()+1)['state'] == 'unknown'
    reg.update(running=True)
    assert c.current_run(monotonic()+1)['state'] == 'awaiting_report'
    reg.update(running=False)
    monkeypatch.setattr(strategy_control, 'identity', lambda _, **kwargs: None)
    assert c.current_run(monotonic()+1)['state'] == 'stopped'


def test_force_requires_separate_confirmation_of_same_stop(tmp_path, monkeypatch):
    from fastapi import HTTPException
    c, reg, op, status = setup_run(tmp_path)
    c.authorized = lambda _: True
    calls = []
    c.monitor.control = lambda *a, **kw: calls.append(kw['expected_run'])
    monkeypatch.setattr(strategy_control, 'identity', lambda _, **kwargs: dict(pid=123, created='old'))
    atomic(status, dict(run_id=op['run_id'], pid=123, process_created='old', sequence=2,
                        heartbeat_at=time(), stop_ready=True, stop_operation_id=uuid4().hex))
    request = strategy_control.OperationRequest(action='stop', group_id='mock', run_id=op['run_id'],
                                               force_after=op['operation_id'], operation_id=uuid4())
    with pytest.raises(HTTPException, match='stop_not_timed_out'):
        c.submit(request, 'session')
    c._stop(op, monotonic()+1)
    assert not calls and c.pending()[0]['stop_timeout']
    monkeypatch.setattr(strategy_control, 'Thread', lambda target, args, **_: type('Sync', (), {'start':lambda self:target(*args)})())
    c.submit(request, 'session')
    assert calls == [op['run_id']]
    reg['running'] = False
    monkeypatch.setattr(strategy_control, 'identity', lambda _, **kwargs: None)
    assert c.current_run(monotonic()+1)['state'] == 'stopped'
    assert not c.pending()
