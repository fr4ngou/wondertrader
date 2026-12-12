"""End-to-end state and recovery checks using only mock WatchDog and local fixture scripts."""
from pathlib import Path
import sys
from time import monotonic, sleep, time
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from guanheng_app.job_publication import OWNER, atomic
from guanheng_app.settings import ConsoleSettings
from guanheng_app.wt_run_control import router
from guanheng_app.wtpy_native_results import locations


UI = '/v1/ui'
CONTROL = UI + '/strategy-control'
ORIGIN = {'origin': 'http://localhost'}
AUTH = {'authorization': 'Bearer test-direction-token'}
GROUP = 'test_in_memory'
BODY = dict(strategy='dual_thrust_etf', strategy_version='v1', start='2019-01-02', end='2019-01-08')
FUNDS = 'date,closeprofit,positionprofit,dynbalance,fee\n20190108,100,0,100,0\n'
TRADES = 'code,time,direct,action,price,qty,tag,fee,barno\n'


def eventually(client, url, expected, seconds=8):
    limit = monotonic() + seconds
    while monotonic() < limit:
        row = client.get(url).json()
        if row['state'] in expected:
            return row
        sleep(.05)
    raise AssertionError(row)


def workspace(tmp_path, script='pass'):
    source = Path(ConsoleSettings().strategy_root)
    tree = tmp_path/'strategies'
    demo = tree/'wtpy_demos/cta'
    demo.mkdir(parents=True)
    (tree/'wtpy_demos/common').mkdir()
    (tree/'wtpy_demos/storage').mkdir()
    (tree/'backtest_paths.py').write_bytes((source/'backtest_paths.py').read_bytes())
    (demo/'strategy.json').write_bytes((source/'wtpy_demos/cta/strategy.json').read_bytes())
    for filename in ('DualThrust.py', 'strategy.py', 'configbt.yaml', 'run.py'):
        (demo/filename).touch()
    (demo/'online.local.json').write_text('{}')
    (demo/'runBT.py').write_text(script)
    return ConsoleSettings(backtest_archive_root=str(tmp_path/'reports'), strategy_root=str(tree),
                           backtest_python=sys.executable)


def browser(settings, tmp_path, monitor=None, preflight=None):
    def authorize(request):
        if request.headers.get('authorization') != AUTH['authorization'] or 'origin' in request.headers:
            raise HTTPException(403, 'manager identity required')

    application = FastAPI()
    application.include_router(router(settings, monitor, preflight=preflight, internal_authorize=authorize,
                                      runs_root=tmp_path/'runs', config_version=2))
    return TestClient(application, base_url='http://localhost', client=('127.0.0.1', 50123))


class WatchDog:
    def __init__(self):
        self.snapshot = None
        self.running = False
        self.commands = []

    def bound_group(self):
        return GROUP

    def control_enabled(self):
        return True

    def registration(self, _deadline):
        return dict(group_id=GROUP, registered=self.snapshot is not None, running=self.running, snapshot=self.snapshot)

    def start_selected(self, _deadline, group, _manifest, descriptor, _python):
        assert group == GROUP
        self.commands.append(('start', descriptor['run_id']))
        self.snapshot = dict(run_id=descriptor['run_id'], strategy_version=descriptor['strategy_version'],
                             settings={key: descriptor[key] for key in ('strategy', 'entry', 'instruments',
                                                                        'benchmarks', 'parameters')})
        self.running = True

    def control(self, _deadline, group, action, *, expected_run):
        assert group == GROUP and action == 'stop' and expected_run == self.snapshot['run_id']
        self.commands.append(('stop', expected_run))
        self.running = False


def test_previews_bind_session_tab_and_fresh_manager_identity(tmp_path):
    settings = workspace(tmp_path)
    monitor = WatchDog()
    manager_calls = []
    route = ['verified']

    def preflight(payload, _deadline):
        manager_calls.append(payload)
        if 'run_id' not in payload:
            return dict(preflight_id='initial', expires_at=int(time())+30, target={'role': 'strategy'},
                        execution_mode='read_only', blocking_reasons=[])
        if route[0] == 'changed':
            raise HTTPException(409, '交易路由已变化')
        return dict(run_id=payload['run_id'], descriptor_ref=payload['run_id']+'/expected.json',
                    descriptor_digest='a'*64)

    with browser(settings, tmp_path, monitor, preflight) as client, browser(
            settings, tmp_path, monitor, preflight) as other:
        assert client.get(CONTROL).json()['current_run']['state'] == 'unregistered'
        other.get(CONTROL)
        preview_body = dict(group_id=GROUP, tab_id=uuid4().hex, strategy='dual_thrust_etf', version='v1')

        def preview():
            result = client.post(CONTROL+'/preview', json=preview_body, headers=ORIGIN)
            assert result.status_code == 200
            record = result.json()
            assert record['blockers'] == [] and record['preflight']['target'] == {'role': 'strategy'}
            return dict(action='start', group_id=GROUP, operation_id=uuid4().hex,
                        preview_id=record['preview_id'], tab_id=preview_body['tab_id'])

        first = preview()
        assert monitor.commands == []
        assert other.post(CONTROL, json=first, headers=ORIGIN).status_code == 409
        assert client.post(CONTROL, json=first | {'tab_id': uuid4().hex}, headers=ORIGIN).status_code == 409
        assert client.post(CONTROL, json=first, headers=ORIGIN).status_code == 200
        result = eventually(client, CONTROL+'/operations/'+first['operation_id'], {'succeeded'})
        assert manager_calls[-1]['config_version'] == 2
        assert client.post(CONTROL, json=first, headers=ORIGIN).json() == result
        assert monitor.commands == [('start', result['run_id'])]
        stop = dict(action='stop', group_id=GROUP, operation_id=uuid4().hex, run_id=result['run_id'])
        assert client.post(CONTROL, json=stop, headers=ORIGIN).status_code == 200
        eventually(client, CONTROL+'/operations/'+stop['operation_id'], {'succeeded'})
        second = preview()
        route[0] = 'changed'
        assert client.post(CONTROL, json=second, headers=ORIGIN).status_code == 200
        refused = eventually(client, CONTROL+'/operations/'+second['operation_id'], {'failed'})
        assert refused['message'] == '交易路由已变化'
        assert monitor.commands == [('start', result['run_id']), ('stop', result['run_id'])]
        route[0] = 'verified'
        third = preview()
        assert client.post(CONTROL, json=third, headers=ORIGIN).status_code == 200
        latest = eventually(client, CONTROL+'/operations/'+third['operation_id'], {'succeeded'})
        assert latest['run_id'] != result['run_id']
        stale = stop | {'operation_id': uuid4().hex}
        assert client.post(CONTROL, json=stale, headers=ORIGIN).status_code == 200
        eventually(client, CONTROL+'/operations/'+stale['operation_id'], {'failed'})
        assert monitor.commands[-1] == ('start', latest['run_id'])


def test_start_failures_and_lost_reply_are_distinct(tmp_path):
    from guanheng_app.native_wt_monitor import NativeWtMonitor

    settings = workspace(tmp_path)
    config = tmp_path/'monitor.json'
    atomic(config, dict(endpoint='http://localhost:1', group_id=GROUP, loginid='test',
                        password='mock', allow_group_control=True))
    monitor = NativeWtMonitor(config)
    groups, watches, calls = {}, {}, []
    fault = 'registration'

    def post(route, body, deadline):
        if route == 'login':
            return {}
        if route == 'qrygrp':
            return {'groups': list(groups.values())}
        if route == 'qrymons':
            return {'schedules': watches}
        if route == 'qrymon':
            return {'config': watches[GROUP]}
        if route == 'addgrp':
            if fault == 'registration':
                raise TimeoutError()
            groups[GROUP] = dict(body, id=GROUP, running=False)
        elif route == 'cfgmon':
            watches[GROUP] = body['config']
        elif route == 'startgrp':
            calls.append(route)
            if fault == 'lost reply':
                raise TimeoutError()
            # 已应答，但子进程在首次核对前退出。
        else:
            raise AssertionError(route)
        return {}

    def preflight(payload, _deadline):
        if 'run_id' not in payload:
            return dict(preflight_id='initial', expires_at=int(time())+30, blocking_reasons=[])
        return dict(run_id=payload['run_id'], descriptor_ref=payload['run_id']+'/expected.json',
                    descriptor_digest='a'*64)

    monitor._post = post
    with browser(settings, tmp_path, monitor, preflight) as client:
        for fault in ('registration', 'early exit', 'lost reply'):
            preview = dict(group_id=GROUP, tab_id=uuid4().hex, strategy='dual_thrust_etf', version='v1')
            record = client.post(CONTROL+'/preview', json=preview, headers=ORIGIN).json()
            assert record['blockers'] == []
            start = dict(action='start', group_id=GROUP, operation_id=uuid4().hex,
                         preview_id=record['preview_id'], tab_id=preview['tab_id'])
            assert client.post(CONTROL, json=start, headers=ORIGIN).status_code == 200
            expected = 'unknown' if fault == 'lost reply' else 'failed'
            eventually(client, CONTROL+'/operations/'+start['operation_id'], {expected})
            inventory = client.get('/internal/activity', headers=AUTH).json()
            assert inventory['complete'] == (expected == 'failed')
            assert len(inventory['pending_operations']) == int(expected == 'unknown')
        assert calls == ['startgrp', 'startgrp']


def test_cancel_reopened_worker_tree_and_release_only_matching_drain(tmp_path):
    settings = workspace(tmp_path, """
from pathlib import Path
import subprocess
import sys
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backtest_paths import backtest_run
with backtest_run('dual_thrust_etf') as path:
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(25)'])
    (path/'child.txt').write_text(str(child.pid))
    time.sleep(25)
""")
    key, drain = uuid4(), uuid4()
    job = UI+'/backtest-jobs/'+key.hex
    tasks = UI+'/backtest-tasks'
    root = Path(settings.backtest_archive_root)
    directory = root/'.jobs'/key.hex
    with browser(settings, tmp_path) as client:
        assert client.put(job, headers=ORIGIN, json=BODY).status_code == 200
        limit = monotonic()+5
        while monotonic() < limit and not list(root.glob('*/*/child.txt')):
            sleep(.05)
        assert list(root.glob('*/*/child.txt'))
        assert (directory/'worker.json').is_file() and (directory/'engine.json').is_file()
        assert client.put('/internal/drain/'+drain.hex).status_code == 403
        active = client.put('/internal/drain/'+drain.hex, headers=AUTH).json()
        assert active['complete'] and active['active_drain_id'] == drain.hex
        assert [item['key'] for item in active['backtest_tasks']] == [str(key)]
        assert client.put(job, headers=ORIGIN, json=BODY).status_code == 200
        assert client.put(UI+'/backtest-jobs/'+uuid4().hex, headers=ORIGIN, json=BODY).status_code == 409

    with browser(settings, tmp_path) as reopened:
        assert reopened.get('/internal/activity', headers=AUTH).json()['active_drain_id'] == drain.hex
        assert reopened.delete('/internal/drain/'+uuid4().hex, headers=AUTH).status_code == 409
        assert reopened.get(job).json()['state'] == 'running'
        assert reopened.post(tasks+'/'+key.hex+'/cancel', headers=ORIGIN).status_code == 200
        cancelled = eventually(reopened, job, {'cancelled'})
        assert reopened.post(tasks+'/'+key.hex+'/cancel', headers=ORIGIN).json() == cancelled
        assert (directory/'cancel.json').is_file()
        assert list((directory/'incomplete').glob('*/.wtpy-running'))
        assert list(locations(root, lambda: None)) == []
        assert reopened.get(tasks, params={'state': 'cancelled'}).json() == [cancelled]
        for _ in range(2):
            released = reopened.delete('/internal/drain/'+drain.hex, headers=AUTH).json()
            assert released['active_drain_id'] is None and released['backtest_tasks'] == []


def test_recovers_released_native_files_only_with_process_evidence(tmp_path):
    settings = workspace(tmp_path)
    root = Path(settings.backtest_archive_root)
    identifiers = [uuid4(), uuid4()]
    for key, verified in zip(identifiers, (True, False), strict=True):
        directory = root/'.jobs'/key.hex
        directory.mkdir(parents=True)
        output = root/'dual_thrust_etf'/('20190108-100303-'+key.hex[:12])
        output.mkdir(parents=True)
        relative = output.relative_to(root).as_posix()
        atomic(output/OWNER, dict(key=key.hex, relative=relative))
        atomic(directory/'request.json', BODY)
        atomic(directory/'output.json', dict(relative=relative))
        atomic(directory/'cancel.json', dict(requested_at='interrupted'))
        atomic(directory/'accepted.json', dict(accepted_at='2019-01-08T00:00:00+00:00'))
        if verified:
            atomic(directory/'engine_exit.json', dict(launched=True, tree_exited=True, exit_code=0))
        (output/'funds.csv').write_text(FUNDS)
        (output/'trades.csv').write_text(TRADES)
    assert list(locations(root, lambda: None)) == []
    with browser(settings, tmp_path) as client:
        recovered, unknown = [client.get(UI+'/backtest-jobs/'+key.hex).json() for key in identifiers]
        assert recovered['state'] == 'completed'
        assert unknown['state'] == 'unknown'
        published, = locations(root, lambda: None)
        assert identifiers[0].hex[:12] in published.name
        assert client.get('/internal/activity', headers=AUTH).json()['complete'] is False
