"""End-to-end state and recovery checks using only mock WatchDog and local fixture scripts."""
from pathlib import Path
from hashlib import sha256
import os
import sys
from time import monotonic, sleep, time
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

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


def browser(settings, tmp_path, monitor=None, runtime_probe=None, *, config_version=2):
    def authorize(request):
        if request.headers.get('authorization') != AUTH['authorization'] or 'origin' in request.headers:
            raise HTTPException(403, 'manager identity required')

    application = FastAPI()
    application.include_router(router(settings, monitor, runtime_probe=runtime_probe, internal_authorize=authorize,
                                      runs_root=tmp_path/'runs', config_version=config_version))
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
        self.last_start = descriptor
        self.snapshot = dict(run_id=descriptor['run_id'], strategy_version=descriptor['strategy_version'],
                             settings={key: descriptor[key] for key in ('strategy', 'entry', 'instruments',
                                                                        'benchmarks', 'parameters')})
        self.running = True

    def control(self, _deadline, group, action, *, expected_run, expected_digest=None):
        assert group == GROUP and action == 'stop' and expected_run == self.snapshot['run_id']
        self.commands.append(('stop', expected_run))
        self.running = False


def test_restart_required_blocks_direct_start_and_empty_primary_needs_strategy(tmp_path, monkeypatch):
    from guanheng_app.strategy_control import WEB_RESTART_REQUIRED

    monkeypatch.setenv('GUANHENG_CONFIG_VERSION', '2')
    version = [2]
    monitor = WatchDog()
    with browser(workspace(tmp_path), tmp_path, monitor, config_version=lambda: version[0]) as client:
        client.get(CONTROL)
        # 空槽尚无可复用策略。
        assert client.post(CONTROL+'/preview', json={'group_id': GROUP}, headers=ORIGIN).status_code in (404, 405)
        version[0] = None
        status = client.get(CONTROL).json()
        assert not status['start_enabled'] and status['stop_enabled']
        assert status['start_blocker'] == WEB_RESTART_REQUIRED
        start = dict(action='start', group_id=GROUP, operation_id=uuid4().hex, strategy='dual_thrust_etf', version='v1')
        blocked = client.post(CONTROL, json=start, headers=ORIGIN)
        assert blocked.status_code == 409
        assert blocked.json()['detail']['message'] == WEB_RESTART_REQUIRED
        assert monitor.commands == []


def test_direct_start_session_idempotency_cli_discovery_and_error_echo(tmp_path, monkeypatch):
    from guanheng_app import strategy_control
    from guanheng_app.job_publication import read

    def acknowledge(_):
        if not monitor.snapshot or not monitor.running:
            return
        folder = tmp_path/'runs'/monitor.snapshot['run_id']
        request = read(folder/'stop-request.json')
        if request:
            atomic(folder/'status.json', dict(run_id=request['run_id'], pid=123, process_created='mock',
                   sequence=1, heartbeat_at=time(), stop_ready=True, stop_operation_id=request['operation_id']))

    monkeypatch.setattr(strategy_control, 'sleep', acknowledge)
    live_pids = {}
    monkeypatch.setattr(
        strategy_control,
        'identity',
        lambda pid, **kwargs: (
            dict(pid=123, created='mock')
            if (pid == 123 and monitor.running)
            else (dict(pid=pid, created=live_pids[pid]) if pid in live_pids else None)
        ),
    )
    settings = workspace(tmp_path)
    monitor = WatchDog()

    with browser(settings, tmp_path, monitor) as client, browser(settings, tmp_path, monitor) as other:
        assert client.get(CONTROL).json()['current_run']['state'] == 'unregistered'
        first = dict(action='start', group_id=GROUP, operation_id=uuid4().hex,
                     strategy='dual_thrust_etf', version='v1', parameters={'days': 12})
        # 未建立本机控制会话的客户端拒绝提交写操作
        assert other.post(CONTROL, json=first, headers=ORIGIN).status_code == 403
        assert client.post(CONTROL, json=first, headers=ORIGIN).status_code == 200
        result = eventually(client, CONTROL+'/operations/'+first['operation_id'], {'succeeded'})
        # 相同 operation_id 幂等返回同一记录；不同请求复用同一 operation_id 返回 409
        assert client.post(CONTROL, json=first, headers=ORIGIN).json() == result
        assert client.post(CONTROL, json=first | {'parameters': {'days': 15}}, headers=ORIGIN).status_code == 409
        assert monitor.commands == [('start', result['run_id'])]
        atomic(tmp_path/'runs'/result['run_id']/'status.json', dict(
            run_id=result['run_id'], pid=123, process_created='mock', sequence=1, heartbeat_at=time()))

        stop = dict(action='stop', group_id=GROUP, operation_id=uuid4().hex, run_id=result['run_id'])
        assert client.post(CONTROL, json=stop, headers=ORIGIN).status_code == 200
        eventually(client, CONTROL+'/operations/'+stop['operation_id'], {'succeeded'})
        live_pids.pop(123, None)

        # 验证异步启动失败时从 runs/<run_id>/status.json 精准回显具体失败原因
        orig_start = monitor.start_selected

        def fail_on_startup(_deadline, group, _manifest, descriptor, _python):
            orig_start(_deadline, group, _manifest, descriptor, _python)
            monitor.running = False
            atomic(tmp_path/'runs'/descriptor['run_id']/'status.json', dict(
                run_id=descriptor['run_id'], pid=456, process_created='failed-proc',
                sequence=1, heartbeat_at=time(), runtime_state='failed',
                error_code='account_busy', message='账户锁已被另一策略组占用 (group_id=combo_a)'))

        monitor.start_selected = fail_on_startup
        second = dict(action='start', group_id=GROUP, operation_id=uuid4().hex,
                      strategy='dual_thrust_etf', version='v1')
        assert client.post(CONTROL, json=second, headers=ORIGIN).status_code == 200
        refused = eventually(client, CONTROL+'/operations/'+second['operation_id'], {'failed'})
        assert 'combo_a' in refused['message']

        # 验证 CLI 直跑进程通过 current-run.json 在观衡可见并可经 stop-request.json -> stop_ready 优雅停止
        cli_run = uuid4().hex
        live_pids[789] = 'cli-birth'
        cli_scope = tmp_path/'strategy-runtime/dual_thrust_etf'
        cli_scope.mkdir(parents=True, exist_ok=True)
        (tmp_path/'runs'/cli_run).mkdir(parents=True, exist_ok=True)
        atomic(cli_scope/'current-run.json', dict(
            run_id=cli_run, pid=789, process_created='cli-birth', launch_source='cli',
            strategy_id='dual_thrust_etf', strategy_version='v1', execution_mode='local_paper',
            started_at='2026-12-19T01:00:00+00:00',
            settings=dict(entry='run.py', instruments=['SSE.ETF.510300'], benchmarks=[], parameters={'days': 20}),
        ))
        atomic(tmp_path/'runs'/cli_run/'process.json', dict(run_id=cli_run, pid=789, process_created='cli-birth'))
        atomic(tmp_path/'runs'/cli_run/'status.json', dict(
            run_id=cli_run, pid=789, process_created='cli-birth', sequence=1,
            heartbeat_at=time(), runtime_state='running', execution_mode='local_paper', launch_source='cli'))
        discovered = client.get(CONTROL).json()['current_run']
        assert discovered['state'] == 'running' and discovered['run_id'] == cli_run
        assert discovered['launch_source'] == 'cli' and discovered['settings']['parameters']['days'] == 20

        def cli_acknowledge(_):
            req = read(tmp_path/'runs'/cli_run/'stop-request.json')
            if req:
                atomic(tmp_path/'runs'/cli_run/'status.json', dict(
                    run_id=cli_run, pid=789, process_created='cli-birth', sequence=2,
                    heartbeat_at=time(), runtime_state='stopping', stop_ready=True,
                    stop_operation_id=req['operation_id']))
                live_pids.pop(789, None)

        monkeypatch.setattr(strategy_control, 'sleep', cli_acknowledge)
        cli_stop = dict(action='stop', group_id=GROUP, operation_id=uuid4().hex, run_id=cli_run)
        assert client.post(CONTROL, json=cli_stop, headers=ORIGIN).status_code == 200
        eventually(client, CONTROL+'/operations/'+cli_stop['operation_id'], {'succeeded'})
        # WatchDog 未被误发 stopgrp（仅记录此前的那次 WatchDog stop）
        assert [c for c in monitor.commands if c[0] == 'stop'] == [('stop', result['run_id'])]


def test_start_failures_and_lost_reply_are_distinct(tmp_path, monkeypatch):
    from guanheng_app.native_wt_monitor import NativeWtMonitor
    monkeypatch.setattr('guanheng_app.strategy_control.identity', lambda _, **kwargs: None)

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
            # 已应答，子进程在首次心跳前退出，保留创建凭据。
            run = monitor._registered_snapshot(groups[GROUP], watches[GROUP])['run_id']
            atomic(tmp_path/'runs'/run/'process.json', dict(run_id=run, pid=123, process_created='exited'))
        else:
            raise AssertionError(route)
        return {}

    monitor._post = post
    with browser(settings, tmp_path, monitor) as client:
        client.get(CONTROL)
        for fault in ('registration', 'early exit', 'lost reply'):
            start = dict(action='start', group_id=GROUP, operation_id=uuid4().hex,
                         strategy='dual_thrust_etf', version='v1')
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


@pytest.mark.skipif(os.name != 'posix', reason='POSIX backtest session')
def test_cancel_after_native_engine_exits_with_a_live_child(tmp_path):
    from guanheng_app.process_evidence import identity

    settings = workspace(tmp_path, """
from pathlib import Path
import os
import subprocess
import sys

marker = Path(os.environ['GUANHENG_BACKTEST_ARCHIVE_ROOT']) / 'child.txt'
subprocess.Popen([sys.executable, '-c', '''
import os, signal, sys, time
from pathlib import Path
os.setpgid(0, 0)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
marker = Path(sys.argv[1])
pending = marker.with_suffix('.tmp')
pending.write_text(f'{os.getpid()} {sys.argv[2]}')
pending.rename(marker)
time.sleep(25)
''', str(marker), str(os.getpid())])
""")
    root = Path(settings.backtest_archive_root)
    marker = root/'child.txt'
    key = uuid4().hex
    job = UI+'/backtest-jobs/'+key
    with browser(settings, tmp_path) as client:
        assert client.put(job, headers=ORIGIN, json=BODY).status_code == 200
        limit = monotonic()+5
        while not marker.exists() and monotonic() < limit:
            sleep(.025)
        child, parent = map(int, marker.read_text().split())
        while identity(parent) is not None and monotonic() < limit:
            sleep(.025)
        assert identity(parent) is None
        assert identity(child) is not None
        assert client.post(UI+'/backtest-tasks/'+key+'/cancel', headers=ORIGIN).status_code == 200
        eventually(client, job, {'cancelled'})
        assert identity(child) is None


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


def test_nonzero_engine_exit_never_publishes_released_files(tmp_path):
    settings = workspace(tmp_path, f"""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backtest_paths import backtest_run
with backtest_run('dual_thrust_etf') as output:
    native = output / 'dual_thrust_etf'
    native.mkdir()
    (native/'funds.csv').write_text({FUNDS!r})
    (native/'trades.csv').write_text({TRADES!r})
raise SystemExit(7)
""")
    key = uuid4()
    job = UI + '/backtest-jobs/' + key.hex
    root = Path(settings.backtest_archive_root)
    directory = root / '.jobs' / key.hex
    with browser(settings, tmp_path) as client:
        assert client.put(job, headers=ORIGIN, json=BODY).status_code == 200
        assert eventually(client, job, {'failed', 'completed'})['state'] == 'failed'
        assert list(locations(root, lambda: None)) == []
    (directory/'finished.json').unlink()
    atomic(directory/'cancel.json', dict(requested_at='interrupted'))
    with browser(settings, tmp_path) as client:
        assert client.get(job).json()['state'] == 'cancelled'
        assert list(locations(root, lambda: None)) == []
        assert list(root.glob('dual_thrust_etf/*/funds.csv'))


def test_waiting_for_worker_identity_keeps_task_accepted(tmp_path, monkeypatch):
    from threading import Event
    from guanheng_app import backtest_jobs

    settings = workspace(tmp_path)
    waiting, release = Event(), Event()

    class Child:
        def wait(self):
            waiting.set()
            release.wait(3)

    monkeypatch.setattr(backtest_jobs.subprocess, 'Popen', lambda *args, **kwargs: Child())
    jobs = backtest_jobs.BacktestJobs(settings)
    key = uuid4()
    try:
        jobs.start(key, backtest_jobs.BacktestRequest(**BODY))
        assert waiting.wait(2)
        assert jobs.status(key)['state'] == 'accepted'
        assert jobs.cancel(key)['state'] == 'cancelling'
    finally:
        release.set()
    deadline = monotonic() + 2
    while key in jobs.dispatching and monotonic() < deadline:
        sleep(.01)
    assert jobs.status(key)['state'] == 'unknown'


@pytest.mark.parametrize(('source', 'kind'), [('qmt_proxy', 'qmt_terminal'), ('wt_local', 'local_archive')])
def test_etf_native_settings_keep_report_identity_and_numbers(tmp_path, source, kind):
    from guanheng_app.wtpy_native_results import read
    from guanheng_app.settings import StrategyRegistration
    from guanheng_app.strategy_catalog import strategy_catalog
    from guanheng_app.backtest_jobs import local_registrations

    old_registration = StrategyRegistration(
        strategy_id='resonance_v1', strategy_version='resonance-regime-v1', display_name='八 ETF 共振',
    )
    catalog = strategy_catalog(registered=local_registrations(ConsoleSettings(strategy_registrations=(old_registration,))))
    assert all(item['strategy_id'] != 'resonance_v1' for item in catalog['strategies'])
    output = tmp_path/'resonance_v1'/'20261211-160000-abcdef012345'
    output.mkdir(parents=True)
    (output/'funds.csv').write_text(FUNDS)
    (output/'trades.csv').write_text(TRADES)
    atomic(output/'result.json', dict(strategy_id='resonance-regime-v1', strategy_version='1.2.2',
                                     initial_capital_cny='123456', source=source,
                                     parameters=dict(budget_fraction=.7, fee_reserve_cny='5.5')))
    params = dict(capital=123456, fee_reserve=5.5, budget_fraction=.7)
    _, legacy, _ = read(tmp_path, output, 'test', lambda: None)
    assert legacy['provenance']['parameters'] == params
    atomic(output/'run-settings.json', dict(strategy='resonance_v1', strategy_version='resonance-regime-v1',
                                            parameters=params, private='not-public', instruments=['SSE.ETF.510300'],
                                            benchmarks=[], slippage=dict(value=4, unit='bps', ignored='not-public')))
    item, detail, _ = read(tmp_path, output, 'test', lambda: None, summaries=True)
    assert detail['source'] == source and detail['provenance']['kind'] == kind
    assert item['summary']['strategy'] == detail['strategy'] == {'id': 'resonance-regime-v1', 'version': '1.2.2'}
    assert detail['receipt_sha256'] != legacy['receipt_sha256']
    assert 'slippage' not in legacy['provenance']
    assert detail['provenance']['slippage'] == dict(value=4, unit='bps')
    assert detail['provenance']['benchmarks'] == []
    assert detail['provenance']['instruments'] == ['SSE.ETF.510300']
    assert item['summary']['trade_count'] == detail['trades']['total']
    assert item['summary']['net_pnl_cny'] == detail['funds'][-1]['dynbalance']
    assert item['summary']['fees_cny'] == detail['funds'][-1]['fee']
    assert detail['provenance']['parameters'] == params and 'not-public' not in str(detail)


def test_local_replay_uses_published_market_paths(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import json
    from guanheng_app.backtest_jobs import BacktestJobs, BacktestRequest
    from strategies import market_data

    config = tmp_path/'market_data.json'
    storage = tmp_path/'store'
    (storage/'history/his').mkdir(parents=True)
    calendar = tmp_path/'calendar.json'
    atomic(calendar, {'version': 'mock'})
    atomic(config, dict(version=1, storage_root=str(storage), calendar_file=str(calendar)))
    settings = workspace(tmp_path).model_copy(update={'market_data_config': str(config)})
    manifest_file = Path(settings.strategy_root)/'wtpy_demos/cta/strategy.json'
    data = json.loads(manifest_file.read_bytes())
    data['market_data']['backtest'] = dict(mode='wt_local', adjustment='none', start='2019-01-02', end='2019-01-08')
    atomic(manifest_file, data)
    jobs = BacktestJobs(settings)
    body = BacktestRequest(**BODY)
    manifest, values = jobs._prepare(body)
    work = tmp_path/'job'
    work.mkdir()
    command = jobs._command(work, manifest, body)
    path = Path(command[command.index('--market-data-config') + 1])
    assert path == config
    assert '--client' not in command and '--stubs' not in command
    checked = {}
    monkeypatch.setattr(market_data, '_configure_replay',
                        lambda _engine, _manifest, _values, _args, _output, config, _assets: checked.update(config))
    market_data.configure_backtest(None, manifest.data, values, SimpleNamespace(
        market_data_config=path, start=None), work)
    assert checked['storage_root'] == storage and checked['calendar'] == {'version': 'mock'}
    assert str(storage) not in (work/'run-settings.json').read_text()



def test_native_close_summary_is_independent_of_page_and_capital(tmp_path):
    from guanheng_app.wtpy_native_results import read
    from guanheng_app.wtpy_archive import DATASETS
    folder = tmp_path/'demo'
    folder.mkdir()
    (folder/'funds.csv').write_text(FUNDS)
    (folder/'trades.csv').write_text(TRADES + 'SSE.ETF.510300,201901080930,LONG,OPEN,1,100,entry,1,1\n'
                                     + 'SSE.ETF.510300,201901080931,LONG,CLOSE,2,100,exit,1,2\n')
    header = ','.join(DATASETS['closes'][1])
    (folder/'closes.csv').write_text(header+'\n'+''.join(
        f'SSE.ETF.510300,{direction},201901080930,1,201901080931,2,100,{profit},3,0,0,,,1,2\n'
        for direction,profit in [('LONG','1.25'),('SHORT','-0.5'),('LONG','0')]))
    _, detail, _ = read(tmp_path, folder, 'demo', lambda: None, limit=1)
    assert detail['trade_days'] == {'20190108': dict(buy=1, sell=1)}
    assert detail['outcomes'] == [
        dict(side='ALL', wins=1, losses=1, flat=1, gross='0.75'),
        dict(side='LONG', wins=1, losses=0, flat=1, gross='1.25'),
        dict(side='SHORT', wins=0, losses=1, flat=0, gross='-0.5')]
    item, _, _ = read(tmp_path, folder, 'demo', lambda: None, summaries=True)
    assert item['summary']['performance'] is None and item['summary']['net_pnl_cny'] == '100'


def test_group_crud_members_and_discovery(tmp_path):
    import json
    from guanheng_app.backtest_jobs import discover
    from strategies.host.manifest import resolve_saved_group
    settings = workspace(tmp_path)
    root = Path(settings.strategy_root)
    custom = root/'another'
    custom.mkdir()
    spec = json.loads((root/'wtpy_demos/cta/strategy.json').read_bytes())
    for fname in ('DualThrust.py', 'strategy.py', 'runBT.py', 'run.py'):
        (custom/fname).touch()
    atomic(custom/'strategy.json', dict(spec, id='another'))
    assert 'another' in discover(root)
    group_url = CONTROL + '/groups/' + GROUP
    with browser(settings, tmp_path, WatchDog()) as client:
        client.get(CONTROL)
        assert 'another' in [m['id'] for m in client.get(CONTROL).json()['strategies']]
        assert 'another' in [m['id'] for m in client.get(UI+'/backtest-jobs').json()]
        body = dict(strategy='dual_thrust_etf', name='dual', guard=True,
                    members=[dict(name='another', parameters={'days':2}, instruments=['SSE.ETF.510500'])])
        assert client.put(group_url, json=body).status_code == 403
        assert client.put(group_url+'x', json=body, headers=ORIGIN).status_code == 403
        assert client.put(group_url, json=body, headers=ORIGIN).status_code == 200
        assert client.put(group_url, json=body, headers=ORIGIN).status_code == 409
        row = client.get(CONTROL+'/groups').json()['groups'][GROUP]
        _, _, resolved_grp = resolve_saved_group(tmp_path, root, GROUP)
        assert resolved_grp['members'][0]['parameters']['days'] == 2
        assert resolved_grp['members'][0]['instance_name'] == 'another'
        assert client.put(group_url, json=dict(body, revision=row['revision'], name='new'), headers=ORIGIN).status_code == 200
        assert client.delete(group_url+'?revision='+row['revision'], headers=ORIGIN).status_code == 409
        rev = client.get(CONTROL+'/groups').json()['groups'][GROUP]['revision']
        assert client.delete(group_url+'?revision='+rev, headers=ORIGIN).status_code == 200
        assert client.get(CONTROL+'/groups').json()['groups'] == {}
    (root/'third').mkdir()
    atomic(root/'third/strategy.json', dict(spec, id='another'))
    assert 'another' not in discover(root)


def test_automation_rechecks_pin_and_blocks_live_crash_guard(tmp_path, monkeypatch):
    from datetime import datetime
    from guanheng_app.strategy_groups import Definition
    settings = workspace(tmp_path)
    dog = WatchDog()
    pin = ['initial']
    mode_box = ['local_paper']

    def probe(*_args):
        return dict(execution_mode=mode_box[0], automation_pin=pin[0] if mode_box[0] != 'qmt_counter' else None)

    with browser(settings, tmp_path, dog, probe) as client:
        client.get(CONTROL)
        base = client.app.state.strategy_control
        groups = base.groups
        spec = Definition(strategy='dual_thrust_etf', name='etf', guard=True, start='09:30', stop='15:30')
        groups.save(GROUP, '', spec)

        # 实盘次日恢复不开放异常退出后的守护拉起。
        mode_box[0] = 'qmt_counter'
        blocked_live = client.post(
            CONTROL,
            headers=ORIGIN,
            json=dict(action='start', group_id=GROUP, operation_id=uuid4().hex, strategy='dual_thrust_etf'),
        )
        assert blocked_live.status_code == 409
        assert blocked_live.json()['detail']['code'] == 'manual_only'

        mode_box[0] = 'local_paper'
        rev = groups.rows()[GROUP]['revision']
        run = uuid4().hex
        current = dict(state='stopped', run_id=run, group_id=GROUP)
        monkeypatch.setattr(base, 'current_run', lambda *_: current)
        calls = []
        monkeypatch.setattr(base, 'submit', lambda op, *_, **kwargs: calls.append(op.action))
        arm = dict(
            run=run,
            seen=False,
            pin='initial',
            config=2,
            created=time(),
            retried=False,
            settings=dict(instruments=['SSE.ETF.510300'], benchmarks=['SSE.ETF.510300'], parameters={}),
        )
        groups.event(GROUP, rev, arm=arm)
        groups.tick(datetime(2026,12,13,9,30))
        assert not calls
        groups.tick(datetime(2026,12,14,9,30))
        groups.tick(datetime(2026,12,14,9,30))
        assert calls == ['start']
        current['state'] = 'running'
        groups.tick(datetime(2026,12,14,15,30))
        assert calls == ['start','stop']
        groups.tick(datetime(2026,12,14,15,30))
        current['state'] = 'stopped'
        current['stop_operation_id'] = groups.rows()[GROUP]['arm']['stop_operation_id']
        groups.tick(datetime(2026,12,14,15,31))
        assert groups.rows()[GROUP]['arm']['parked']
        pin[0] = 'different'
        groups.tick(datetime(2026,12,15,9,30))
        assert groups.rows()[GROUP]['alert'] and not groups.rows()[GROUP]['arm']
        assert calls == ['start','stop']


def test_scheduled_stop_waits_for_same_run_evidence_after_version_change(tmp_path, monkeypatch):
    from datetime import datetime
    from guanheng_app.strategy_groups import Definition

    with browser(workspace(tmp_path), tmp_path, WatchDog(), config_version=3) as client:
        base = client.app.state.strategy_control
        groups = base.groups
        groups.save(GROUP, '', Definition(strategy='dual_thrust_etf', name='etf', stop='15:30'))
        run = uuid4().hex
        rev = groups.rows()[GROUP]['revision']
        groups.event(GROUP, rev, arm=dict(run=run, seen=True, config=2, created=time()))
        current = dict(state='unknown', run_id=None, group_id=GROUP)
        monkeypatch.setattr(base, 'current_run', lambda *_: current)
        calls = []
        monkeypatch.setattr(base, 'submit', lambda op, *_, **kwargs: calls.append((op.action, op.run_id.hex)))
        groups.tick(datetime(2026,12,14,15,30))
        assert not calls and groups.rows()[GROUP]['arm']['delayed_stop']
        current.update(state='running', run_id=run)
        groups.tick(datetime(2026,12,14,15,31))
        assert calls == [('stop', run)]
        current.update(state='stopped')
        current['stop_operation_id'] = groups.rows()[GROUP]['arm']['stop_operation_id']
        groups.tick(datetime(2026,12,14,15,31))
        assert groups.rows()[GROUP]['arm']['parked']


@pytest.mark.parametrize('mode,configured,stop_path', [
    ('read_only', False, 'scheduler'), ('local_paper', True, 'scheduler'), ('qmt_counter', False, 'scheduler'),
    ('qmt_counter', True, 'scheduler'), ('qmt_counter', True, 'manual'),
    ('qmt_counter', True, 'crash'), ('qmt_counter', False, 'wrongack'),
    ('qmt_counter', False, 'fallback'), ('qmt_counter', True, 'changed'),
    ('read_only', False, 'fallback'), ('local_paper', True, 'manual'),
    ('read_only', True, 'crash'), ('local_paper', False, 'wrongack'),
])
def test_market_close_waits_for_exit_and_only_resumes_verified_runs(tmp_path, monkeypatch, mode, configured, stop_path):
    from datetime import datetime
    from guanheng_app import strategy_control, strategy_groups
    from guanheng_app.job_publication import read

    work = tmp_path / 'work'
    marker = work / 'strategy-drained-20261211'
    now = datetime(2026, 12, 11, 15, 4)

    class Clock:
        @staticmethod
        def now(_):
            return now

    dog = WatchDog()
    monkeypatch.setattr(strategy_groups, 'datetime', Clock)
    monkeypatch.setattr(strategy_control, 'identity', lambda *_a, **_k: 123 if dog.running else None)
    cfg, calendar = tmp_path / 'market.json', tmp_path / 'calendar.json'
    atomic(cfg, dict(storage_root=str(tmp_path), calendar_file=str(calendar)))
    atomic(calendar, dict(version='test', calendar_coverage={m: [20260101, 20261231] for m in ('SH', 'SZ')},
                          calendar_weekday_closures={m: [20261214] for m in ('SH', 'SZ')}))
    settings = workspace(tmp_path).model_copy(update=dict(collection_enabled=True, market_data_config=str(cfg)))

    def acknowledge(_):
        assert not marker.exists()
        folder = tmp_path / 'runs' / dog.snapshot['run_id']
        req = read(folder / 'stop-request.json')
        if req:
            atomic(folder / 'status.json', dict(run_id=req['run_id'], pid=123, process_created='mock',
                   sequence=2, heartbeat_at=time(), runtime_state='stopping',
                   stop_ready=True, stop_operation_id=req['operation_id']))

    monkeypatch.setattr(strategy_control, 'sleep', acknowledge)
    live_pin = 'verified'
    def probe_target(*_):
        if mode == 'qmt_counter':
            return dict(execution_mode=mode, automation_pin=live_pin, expected_identity=dict(binding_id='live'))
        return dict(execution_mode=mode)

    with browser(settings, tmp_path, dog, probe_target) as client:
        client.get(CONTROL)
        base = client.app.state.strategy_control
        groups = base.groups
        if configured:
            groups.save(GROUP, '', strategy_groups.Definition(name='ETF', strategy='dual_thrust_etf',
                        start='09:03' if mode == 'qmt_counter' else None))
        start = dict(action='start', group_id=GROUP, operation_id=uuid4().hex, strategy='dual_thrust_etf')
        assert client.post(CONTROL, json=start, headers=ORIGIN).json()['detail']['code'] == 'market_not_ready'
        work.mkdir()
        (work / 'strategy-data-ready-20261211').touch()
        if configured and mode == 'qmt_counter':
            start['parameters'] = {'initial_cash': 200000}
            unconfirmed = client.post(CONTROL, json=start, headers=ORIGIN)
            assert unconfirmed.status_code == 409
            assert unconfirmed.json()['detail']['code'] == 'execution_target_changed'
            start.update(expected_execution_mode=mode, operation_id=uuid4().hex,
                         inventory_baseline='b'*64, inventory_quantities={GROUP+'/dual_thrust_etf': {'510300.SH': 200}})
        assert client.post(CONTROL, json=start, headers=ORIGIN).status_code == 200
        first = eventually(client, CONTROL+'/operations/'+start['operation_id'], {'succeeded'})['run_id']
        atomic(tmp_path/'runs'/first/'status.json', dict(run_id=first, pid=123, process_created='mock',
               sequence=1, heartbeat_at=time()))
        groups.tick(now)
        assert dog.running
        (work / 'strategy-data-ready-20261211').unlink()
        now = datetime(2026, 12, 11, 15, 5)
        if stop_path == 'fallback':
            dog.running = False
            atomic(tmp_path/'runs'/first/'status.json', dict(run_id=first, pid=123, process_created='mock',
                   sequence=2, heartbeat_at=time(), runtime_state='stopping', daily_stop=True))
        else:
            if stop_path == 'manual':
                stop = dict(action='stop', group_id=GROUP, operation_id=uuid4().hex, run_id=first)
                assert client.post(CONTROL, json=stop, headers=ORIGIN).status_code == 200
            else:
                groups.tick(now)
                assert not marker.exists()
                stop = next(r for r in base.records() if r['action'] == 'stop')
            eventually(client, CONTROL+'/operations/'+stop['operation_id'], {'succeeded'})
        assert not dog.running
        if stop_path in ('crash', 'wrongack'):
            # A missing or mismatched final receipt must never arm a restart,
            # even when WatchDog confirms exit and the operation is terminal.
            atomic(tmp_path/'runs'/first/'status.json', dict(
                run_id=first, pid=123, process_created='mock', sequence=3, heartbeat_at=time(),
                runtime_state='running' if stop_path == 'crash' else 'stopping',
                stop_ready=stop_path == 'wrongack', stop_operation_id=uuid4().hex))
        groups.tick(now)
        assert marker.is_file()
        if stop_path in ('crash', 'wrongack'):
            assert not groups.scheduled()[GROUP]['arm'] and groups.scheduled()[GROUP]['alert']
        assert (work / 'strategy-drain-request-20261211').is_file()
        denied = client.post(CONTROL, json={**start, 'operation_id': uuid4().hex}, headers=ORIGIN)
        assert denied.status_code == 409 and denied.json()['detail']['code'] == 'market_closing'
        for day in (12, 14):
            groups.tick(datetime(2026, 12, day, 9, 0))
        assert dog.commands == [('start', first)] + ([] if stop_path == 'fallback' else [('stop', first)])
        now = datetime(2026, 12, 15, 9, 3)
        groups.tick(now)
        assert not dog.running
        (work / 'strategy-data-ready-20261215').touch()
        if mode == 'read_only' and stop_path == 'scheduler':
            probe = base.probe_deployment_target
            attempts = []

            def unavailable(*args, strict=False, preview=False):
                assert strict
                attempts.append(strict)
                raise strategy_groups.problem(503, 'proxy_probe_failed', '暂时不可用')

            monkeypatch.setattr(base, 'probe_deployment_target', unavailable)
            groups.tick(now)
            groups.tick(now)
            assert attempts == [True] and groups.scheduled()[GROUP]['arm']['parked']
            monkeypatch.setattr(base, 'probe_deployment_target', probe)
            monkeypatch.setattr(strategy_groups, 'time', lambda: time() + 61)
        if mode == 'local_paper' and stop_path == 'scheduler':
            # The collector finds yesterday's DMB after the scheduler began
            # validating the account but before the start reaches admission.
            required = work / 'strategy-recovery-required-20261215'
            def request_recovery(*_):
                required.touch()
                return dict(execution_mode=mode)
            monkeypatch.setattr(base, 'runtime_probe', request_recovery)
            groups.tick(now)
            assert required.exists() and groups.rows()[GROUP]['arm']['parked']
            groups.tick(now)
            assert (work / 'strategy-recovered-20261215').is_file()
            assert not (work / 'strategy-drain-request-20261215').exists()
            required.unlink()
            monkeypatch.setattr(base, 'runtime_probe', lambda *_: dict(execution_mode=mode))
        if stop_path == 'changed':
            live_pin = 'other-account'
        groups.tick(now)
        if stop_path == 'changed':
            assert groups.scheduled()[GROUP]['alert'] and not groups.scheduled()[GROUP]['arm']
        if stop_path in ('manual', 'crash', 'wrongack', 'changed'):
            assert dog.commands == [('start', first), ('stop', first)]
        else:
            restart = next(r for r in base.records() if r['action'] == 'start' and r['run_id'] != first)
            eventually(client, CONTROL+'/operations/'+restart['operation_id'], {'succeeded'})
            assert dog.commands[-1] == ('start', restart['run_id'])
            assert bool(groups.rows()) == configured
            if mode == 'qmt_counter':
                assert groups.scheduled()[GROUP]['arm']['live_day'] == '20261215'
                assert dog.last_start['launch_target']['automation_only'] is True
                assert dog.last_start['launch_target']['expected'] == {'binding_id': 'live'}
                if configured:
                    assert dog.last_start['parameters']['initial_cash'] == 200000
                    assert 'inventory' not in dog.last_start
                groups.tick(now)
                assert len([cmd for cmd in dog.commands if cmd[0] == 'start']) == 2


@pytest.mark.parametrize('other_mode', ['read_only', 'local_paper'])
def test_daily_restart_waits_for_other_group_to_finish_starting(tmp_path, monkeypatch, other_mode):
    from datetime import datetime
    from types import SimpleNamespace
    from guanheng_app import strategy_groups

    now = datetime(2026, 12, 14, 9, 0)
    monkeypatch.setattr(strategy_groups, 'datetime', SimpleNamespace(now=lambda _: now))
    cfg, calendar = tmp_path / 'market.json', tmp_path / 'calendar.json'
    atomic(cfg, dict(storage_root=str(tmp_path), calendar_file=str(calendar)))
    atomic(calendar, dict(version='test', calendar_coverage={m: [20260101, 20261231] for m in ('SH', 'SZ')},
                          calendar_weekday_closures={m: [] for m in ('SH', 'SZ')}))
    (tmp_path / 'work').mkdir()
    (tmp_path / 'work/strategy-data-ready-20261214').touch()
    settings = workspace(tmp_path).model_copy(update=dict(collection_enabled=True, market_data_config=str(cfg)))
    dog = WatchDog()
    with browser(settings, tmp_path, dog, lambda *_: dict(execution_mode='local_paper', automation_pin='pin')) as client:
        base = client.app.state.strategy_control
        groups = base.groups
        groups.save(GROUP, '', strategy_groups.Definition(name='paper', strategy='dual_thrust_etf'))
        run = uuid4().hex
        dog.snapshot = dict(run_id=run, strategy_version='v1', settings=dict(strategy='dual_thrust_etf'))
        groups.event(GROUP, groups.rows()[GROUP]['revision'], arm=dict(
            run=run, parked=True, seen=False, pin='pin', config=2, retried=False,
            settings=dict(instruments=['SSE.ETF.510300'], benchmarks=[], parameters={})))

        other = dict(group_id='other', run_id=uuid4().hex, state='starting')
        controller = SimpleNamespace(monitor=SimpleNamespace(bound_group=lambda: 'other'),
                                     current_run=lambda *a, **k: other, records=base.records)
        monkeypatch.setattr(groups, 'all', lambda: [base, controller])
        with monkeypatch.context() as pending:
            pending.setattr(base, 'pending', lambda: [dict(group_id='other', action='start')])
            groups.tick(now)
            assert groups.rows()[GROUP]['arm']['parked'] and not base.records()
        for state in ('awaiting_report', 'starting'):
            other.update(state=state)
            groups.tick(now)
            assert groups.rows()[GROUP]['arm']['parked'] and not base.records()
        other.update(state='running', execution_mode=other_mode)
        groups.tick(now)
        if other_mode == 'read_only':
            operation, = base.records()
            eventually(client, CONTROL+'/operations/'+operation['operation_id'], {'succeeded'})
            assert dog.commands == [('start', operation['run_id'])]
        else:
            assert not groups.rows()[GROUP]['arm'] and not base.records()


def test_recovery_blocks_launch_and_waits_for_all_run_evidence(tmp_path, monkeypatch):
    from datetime import datetime
    from guanheng_app import strategy_groups
    from types import SimpleNamespace

    now = datetime(2026, 12, 14, 9, 0)
    monkeypatch.setattr(strategy_groups, 'datetime', SimpleNamespace(now=lambda _: now))
    work = tmp_path / 'work'
    work.mkdir()
    (work / 'strategy-recovery-required-20261214').touch()
    marker = work / 'strategy-recovered-20261214'
    cfg = tmp_path / 'market.json'
    atomic(cfg, dict(storage_root=str(tmp_path)))
    settings = workspace(tmp_path).model_copy(update=dict(collection_enabled=True, market_data_config=str(cfg)))
    with browser(settings, tmp_path, WatchDog()) as client:
        client.get(CONTROL)
        base = client.app.state.strategy_control
        start = dict(action='start', group_id=GROUP, operation_id=uuid4().hex, strategy='dual_thrust_etf')
        assert client.post(CONTROL, json=start, headers=ORIGIN).json()['detail']['code'] == 'market_closing'
        curr = dict(state='unknown', group_id=GROUP, run_id=None)
        monkeypatch.setattr(base, 'current_run', lambda *_: curr)
        base.groups.tick(now)
        assert not marker.exists()
        curr.update(state='unregistered')
        monkeypatch.setattr(base, 'discover_all_live_cli_runs', lambda: [{'group_id': 'other'}])
        base.groups.tick(now)
        assert not marker.exists()
        monkeypatch.setattr(base, 'discover_all_live_cli_runs', lambda: [])
        readers = work / 'strategy-readers'
        readers.mkdir()
        reader = readers / 'external.json'
        atomic(reader, dict(reader_id='external', run_id='other-state', pid=os.getpid(), process_created='birth'))
        monkeypatch.setattr(strategy_groups, 'identity', lambda pid, *, expected_created:
                            123 if pid == os.getpid() and expected_created == 'birth' else None)
        base.groups.tick(now)
        assert not marker.exists()
        atomic(reader, dict(run_id='external', pid=os.getpid(), process_created='old-birth'))
        base.groups.tick(now)
        assert marker.is_file()
        assert not reader.exists()
        assert not (work / 'strategy-drained-20261214').exists()
        assert strategy_groups.Groups.drain_marker({'storage_root': str(tmp_path)}, datetime(2026, 12, 15)) is None


def test_close_without_monitor_establishes_intent_before_scanning_readers(tmp_path, monkeypatch):
    from datetime import datetime
    from guanheng_app import strategy_groups

    cfg = tmp_path / 'market.json'
    atomic(cfg, dict(storage_root=str(tmp_path)))
    settings = workspace(tmp_path).model_copy(update=dict(collection_enabled=True, market_data_config=str(cfg)))
    work = tmp_path / 'work'
    marker = work / 'strategy-drained-20261214'
    request = work / 'strategy-drain-request-20261214'
    active = [True]

    def check_readers(directory):
        assert directory == work and request.is_file()
        return not active[0]

    monkeypatch.setattr(strategy_groups, 'readers_stopped', check_readers)
    with browser(settings, tmp_path) as client:
        groups = client.app.state.strategy_control.groups
        groups.tick(datetime(2026, 12, 14, 15, 4))
        assert not request.exists()
        groups.tick(datetime(2026, 12, 14, 15, 5))
        assert request.is_file() and not marker.exists()
        active[0] = False
        groups.tick(datetime(2026, 12, 14, 15, 6))
        assert marker.is_file()


def test_group_delete_keeps_existing_allocation_namespace(tmp_path):
    from contextlib import closing
    import sqlite3
    from guanheng_app.strategy_groups import Definition

    with browser(workspace(tmp_path), tmp_path, WatchDog()) as client:
        groups = client.app.state.strategy_control.groups
        groups.save(GROUP, '', Definition(strategy='dual_thrust_etf', name='etf'))
        row = groups.rows()[GROUP]
        ledger = tmp_path/'allocation'/('e'*64)/'ledger.sqlite'
        ledger.parent.mkdir(parents=True)
        with closing(sqlite3.connect(ledger)) as db, db:
            db.execute('CREATE TABLE members (id TEXT PRIMARY KEY, book TEXT NOT NULL)')
            db.execute('INSERT INTO members VALUES (?, ?)', (row['uid']+'/dual_thrust_etf', '{}'))
        with pytest.raises(HTTPException) as blocked:
            groups.save(GROUP, row['revision'])
        assert blocked.value.detail['code'] == 'allocation_exists'
        assert groups.rows()[GROUP] == row


def test_exclusive_writer_and_stale_guard(tmp_path, monkeypatch):
    import pytest
    from guanheng_app.strategy_groups import Definition
    with browser(workspace(tmp_path), tmp_path, WatchDog()) as client:
        base = client.app.state.strategy_control
        groups = base.groups
        spec = Definition(strategy='dual_thrust_etf', name='shared')
        groups.save(GROUP, '', spec)
        original = groups.rows()[GROUP]
        groups.event(GROUP, original['revision'], arm=None)
        groups.event(GROUP, original['revision'], expected=original, arm={'seen': True})
        assert not groups.rows()[GROUP].get('arm')
        groups.save(GROUP, original['revision'])
        groups.save(GROUP, '', spec)
        assert groups.rows()[GROUP]['uid'] != original['uid']
        monkeypatch.setattr(base, 'current_run', lambda *a, **k: dict(state='running', run_id='r', group_id=GROUP))
        with pytest.raises(HTTPException, match='account_busy'):
            groups.reserve_writer('other', 'local_paper')
        groups.reserve_writer('other', 'read_only')
        monkeypatch.setattr(base, 'pending', lambda: [dict(group_id=GROUP, action='start')])
        with pytest.raises(HTTPException, match='writer_pending'):
            groups.reserve_writer('other', 'local_paper')


def test_secondary_controller_dispatch_and_activity(tmp_path, monkeypatch):
    from guanheng_app.native_wt_monitor import NativeWtMonitor
    config = tmp_path/'monitor.json'
    atomic(config, dict(endpoint='http://localhost:1', group_id=GROUP, loginid='test',
                        password='mock', allow_group_control=True))
    monitor = NativeWtMonitor(config)
    groups, watches, calls = {}, {}, []
    def post(self, route, body, deadline):
        if route == 'login':
            return {'userinfo': {'products': [GROUP,'second']}}
        if route == 'qrygrp':
            return {'groups': list(groups.values())}
        if route == 'qrymons':
            return {'schedules': watches}
        if route == 'qrymon':
            return {'config': watches[body['groupid']]}
        assert self.bound_group() == 'second'
        if route == 'addgrp':
            groups['second'] = dict(body, id='second', running=False)
        elif route == 'cfgmon':
            watches['second'] = body['config']
        elif route == 'startgrp':
            calls.append(body['groupid'])
            groups['second']['running'] = True
        else:
            raise AssertionError(route)
        return {}
    monkeypatch.setattr(NativeWtMonitor, '_post', post)
    with browser(workspace(tmp_path), tmp_path, monitor) as client:
        client.get(CONTROL)
        group_url = CONTROL+'/groups/second'
        body = dict(strategy='dual_thrust_etf', name='second')
        assert client.put(group_url, json=body, headers=ORIGIN).status_code == 200
        rev = client.get(CONTROL+'/groups').json()['groups']['second']['revision']
        operation = uuid4().hex
        assert client.post(CONTROL, headers=ORIGIN, json=dict(
            group_id='second', action='start', operation_id=operation, strategy=body['strategy'],
        )).status_code == 200
        eventually(client, CONTROL+'/operations/'+operation, {'succeeded'})
        assert calls == ['second']
        assert client.get(CONTROL).json()['current_run']['state'] == 'unregistered'
        assert client.get(CONTROL+'?group_id=second').json()['current_run']['state'] == 'awaiting_report'
        assert [s['group_id'] for s in client.get('/internal/activity', headers=AUTH).json()['active_strategies']] == ['second']
        assert client.delete(group_url+'?revision='+rev, headers=ORIGIN).status_code == 409


@pytest.mark.parametrize('confirmed_mode', ['local_paper', 'qmt_counter'])
def test_allocation_start_binds_group_and_blocks_wrong_route(tmp_path, confirmed_mode):
    settings = workspace(tmp_path)
    mode = ['local_paper']

    def probe(*_args):
        return dict(execution_mode=mode[0], automation_pin='pin')

    dog = WatchDog()
    with browser(settings, tmp_path, dog, probe) as client:
        client.get(CONTROL)
        choices = {GROUP + '/dual_thrust_etf': {'510300.SH': 200}}
        bad = dict(
            action='start',
            group_id=GROUP,
            operation_id=uuid4().hex,
            strategy='dual_thrust_etf',
            version='v1',
            parameters={'initial_cash': 200000},
            inventory_quantities={'A': {'510300.SH': True}},
        )
        assert client.post(CONTROL, json=bad, headers=ORIGIN).status_code == 422

        mode[0] = 'qmt_counter'
        wrong_route = dict(
            action='start',
            group_id=GROUP,
            operation_id=uuid4().hex,
            strategy='dual_thrust_etf',
            version='v1',
            parameters={'initial_cash': 200000},
            inventory_baseline='b'*64,
            inventory_quantities=choices,
        )
        assert client.post(CONTROL, json=wrong_route, headers=ORIGIN).status_code == 409

        mode[0] = 'read_only'
        assert client.post(CONTROL, json=dict(wrong_route, operation_id=uuid4().hex), headers=ORIGIN).status_code == 409
        mode[0] = confirmed_mode
        good = dict(wrong_route, operation_id=uuid4().hex, expected_execution_mode=confirmed_mode)
        assert client.post(CONTROL, json=good, headers=ORIGIN).status_code == 200
        eventually(client, CONTROL+'/operations/'+good['operation_id'], {'succeeded'})


def test_group_member_version_and_inventory_reach_watchdog(tmp_path):
    import shutil
    from strategies.host.manifest import resolve_saved_group

    settings = workspace(tmp_path)
    root = Path(settings.strategy_root)
    shutil.copytree(Path(ConsoleSettings().strategy_root)/'manual', root/'manual')
    dog = WatchDog()
    submitted = []
    start = dog.start_selected
    def capture(deadline, group, manifest, descriptor, python):
        submitted.append(descriptor)
        start(deadline, group, manifest, descriptor, python)
    dog.start_selected = capture
    def probe(*args):
        return dict(execution_mode='local_paper', automation_pin='pin')
    with browser(settings, tmp_path, dog, probe) as client:
        client.get(CONTROL)
        child = dict(name='desk', strategy='manual', parameters=dict(initial_cash=2000))
        group = dict(strategy='dual_thrust_etf', name='mixed', members=[child])
        url = CONTROL + '/groups/' + GROUP
        assert client.put(url, json=group, headers=ORIGIN).status_code == 200
        _, spec, saved = resolve_saved_group(tmp_path, root, GROUP)
        assert saved['members'][0]['strategy_version'] == 'v1'
        operation = dict(action='start', group_id=GROUP, strategy='dual_thrust_etf', version='v1',
                         operation_id=uuid4().hex, parameters=dict(initial_cash=1500),
                         expected_execution_mode='local_paper',
                         inventory_quantities={spec.uid+'/desk': {'588030.SH': 100}})
        assert client.post(CONTROL, json=operation, headers=ORIGIN).status_code == 200
        eventually(client, CONTROL+'/operations/'+operation['operation_id'], {'succeeded'})
        descriptor, = submitted
        assert descriptor['members'] == saved['members']
        assert len(descriptor['inventory']['instruments']) == 7
        assert 'SSE.ETF.588030' in descriptor['inventory']['instruments']


def test_group_drain_continues_after_monitor_failure(tmp_path):
    from datetime import datetime
    from unittest.mock import Mock
    from guanheng_app.strategy_groups import Groups
    from threading import RLock

    groups = Groups.__new__(Groups)
    groups.gate = Mock(lock=RLock())
    groups.base = Mock()
    groups.primary = lambda: 'broken'
    groups.rows = lambda: {'broken': {}, 'healthy': {}}
    groups.scheduled = lambda: {}
    healthy = Mock()
    groups.base.current_run.side_effect = RuntimeError('monitor')
    healthy.current_run.return_value = dict(state='running', group_id='healthy', run_id=uuid4().hex)
    healthy.pending.return_value = []
    groups.controller = {'broken': groups.base, 'healthy': healthy}.__getitem__
    marker = tmp_path / 'strategy-drained-20261214'
    groups.drain(marker, datetime(2026, 12, 14, 15, 5), None)
    healthy.submit.assert_called_once()
    assert not marker.exists()


def test_strategy_scheduler_retries_after_unexpected_failure():
    from unittest.mock import Mock
    from guanheng_app.wt_run_control import _automation

    groups, stopping = Mock(), Mock()
    stopping.wait.side_effect = [False, False, True]
    groups.tick.side_effect = [RuntimeError('temporary failure'), None]
    _automation(groups, stopping)
    assert groups.tick.call_count == 2


def test_preview_identity_expiry_and_inputs(tmp_path, monkeypatch):
    from guanheng_app import strategy_control
    body = dict(strategy='dual_thrust_etf', version='v1', tab_id=uuid4().hex)
    with browser(workspace(tmp_path), tmp_path, WatchDog()) as client:
        choices = client.get(CONTROL).json()['strategies']
        assert choices[0]['parameters']['initial_cash']['modes'] == ['online']
        for invalid in (dict(group_id=GROUP), dict(group_revision='one'), dict(strategy='../x')):
            draft = dict(strategy=body['strategy'], version='v1') | invalid
            assert client.put(CONTROL+'/drafts', json=draft, headers=ORIGIN).status_code == 422
        preview = client.post(CONTROL+'/preview', json=body, headers=ORIGIN).json()
        assert preview['expires_at'] > time()
        confirm = dict(body, action='start', operation_id=uuid4().hex, preview_id=preview['preview_id'])
        wrong_tab = client.post(CONTROL, json=dict(confirm, tab_id=uuid4().hex), headers=ORIGIN)
        assert 'preview_changed' in wrong_tab.text
        client.cookies.clear()
        client.get(CONTROL)
        assert 'preview_changed' in client.post(CONTROL, json=confirm, headers=ORIGIN).text
        monkeypatch.setattr(strategy_control, 'PREVIEW_TTL_SECONDS', -1)
        expired = client.post(CONTROL+'/preview', json=body, headers=ORIGIN).json()
        assert 'preview_expired' in client.post(CONTROL, json=dict(confirm, preview_id=expired['preview_id']),
                                                headers=ORIGIN).text
        assert not client.get(CONTROL+'/groups').json()['groups']


def test_consumed_preview_cannot_restart_stopped_group(tmp_path, monkeypatch):
    from guanheng_app import strategy_control

    monitor = WatchDog()
    monkeypatch.setattr(strategy_control, 'identity', lambda pid, **kwargs:
                        dict(pid=pid, created='mock') if pid == 123 and monitor.running else None)
    with browser(workspace(tmp_path), tmp_path, monitor) as client:
        client.get(CONTROL)
        target = dict(strategy='dual_thrust_etf', version='v1', tab_id=uuid4().hex)
        preview = client.post(CONTROL+'/preview', json=target, headers=ORIGIN).json()
        start = dict(target, action='start', operation_id=uuid4().hex, preview_id=preview['preview_id'])
        assert client.post(CONTROL, json=start, headers=ORIGIN).status_code == 200
        started = eventually(client, CONTROL+'/operations/'+start['operation_id'], {'succeeded'})
        run = started['run_id']
        status = tmp_path/'runs'/run/'status.json'
        heartbeat = dict(run_id=run, pid=123, process_created='mock', sequence=1, heartbeat_at=time())
        atomic(status, heartbeat)
        stop = dict(action='stop', group_id=GROUP, operation_id=uuid4().hex, run_id=run)

        def acknowledge(_):
            request = strategy_control.read(status.parent/'stop-request.json')
            if request and monitor.running:
                atomic(status, dict(heartbeat, sequence=2, stop_ready=True, stop_operation_id=request['operation_id']))

        monkeypatch.setattr(strategy_control, 'sleep', acknowledge)
        assert client.post(CONTROL, json=stop, headers=ORIGIN).status_code == 200
        eventually(client, CONTROL+'/operations/'+stop['operation_id'], {'succeeded'})
        assert client.get(CONTROL).json()['current_run']['state'] == 'stopped'
        assert client.post(CONTROL, json=start, headers=ORIGIN).json() == started
        retry = client.post(CONTROL, json=dict(start, operation_id=uuid4().hex), headers=ORIGIN)
        assert retry.status_code == 409 and retry.json()['detail']['code'] == 'preview_expired'
        assert monitor.commands == [('start', run), ('stop', run)]


def test_wrong_tab_preserves_preview_for_original_tab(tmp_path):
    monitor = WatchDog()
    with browser(workspace(tmp_path), tmp_path, monitor) as client:
        client.get(CONTROL)
        target = dict(strategy='dual_thrust_etf', version='v1', tab_id=uuid4().hex)
        preview = client.post(CONTROL+'/preview', json=target, headers=ORIGIN).json()
        start = dict(target, action='start', operation_id=uuid4().hex, preview_id=preview['preview_id'])
        rejected = client.post(CONTROL, json=dict(start, tab_id=uuid4().hex), headers=ORIGIN)
        assert rejected.status_code == 409 and rejected.json()['detail']['code'] == 'preview_changed'
        assert not monitor.commands
        assert client.post(CONTROL, json=start, headers=ORIGIN).status_code == 200
        started = eventually(client, CONTROL+'/operations/'+start['operation_id'], {'succeeded'})
        assert monitor.commands == [('start', started['run_id'])]


def test_auto_preview_restart_and_concurrent_confirmation(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from guanheng_app.job_publication import read
    settings = workspace(tmp_path)
    monitor = WatchDog()
    body = dict(strategy='dual_thrust_etf', version='v1', action='start')
    with browser(settings, tmp_path, monitor) as client:
        client.get(CONTROL)
        preview = client.post(CONTROL+'/preview', json=body, headers=ORIGIN)
        assert preview.status_code == 200, preview.text
        assert preview.json()['auto_create'] and not monitor.commands
        assert not client.get(CONTROL+'/groups').json()['groups']
        def confirm(key):
            return client.post(CONTROL, json=dict(body, operation_id=key,
                               preview_digest=preview.json()['preview_digest']), headers=ORIGIN)
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(confirm, [uuid4().hex, uuid4().hex]))
        assert sorted(reply.status_code for reply in replies) == [200, 409], [reply.text for reply in replies]
        accepted = next(reply.json() for reply in replies if reply.status_code == 200)
        eventually(client, CONTROL+'/operations/'+accepted['operation_id'], {'succeeded'})
        assert len(monitor.commands) == 1
        assert confirm(accepted['operation_id']).json()['operation_id'] == accepted['operation_id']
    row = read(tmp_path/'.web-control/groups.json')[GROUP]
    assert row['auto_created']
    monitor.running = False
    with browser(settings, tmp_path, monitor) as client:
        client.get(CONTROL)
        again = client.post(CONTROL+'/preview', json=dict(body, parameters=dict(days=2)), headers=ORIGIN).json()
        assert again['reuse_auto'] and again['effective']['portfolio_uid'] == row['uid']
        path = tmp_path/'.web-control/groups.json'
        atomic(path, {GROUP: dict(row, strategy_version='old')})
        assert 'auto_group_version_conflict' in client.post(CONTROL+'/preview', json=body, headers=ORIGIN).text
        atomic(path, {})
        assert confirm(accepted['operation_id']).json()['operation_id'] == accepted['operation_id']


def test_manual_choice_drafts_and_revision(tmp_path):
    settings = workspace(tmp_path)
    monitor = WatchDog()
    group = CONTROL+'/groups/'+GROUP
    draft = dict(strategy='dual_thrust_etf', version='v1', parameters=dict(days=2))
    with browser(settings, tmp_path, monitor) as client:
        client.get(CONTROL)
        assert client.put(CONTROL+'/drafts', json=draft, headers=ORIGIN).status_code == 200
        for mode in ('online', 'backtest'):
            url = CONTROL+'/resolve?mode='+mode
            result = client.post(url, json=draft, headers=ORIGIN)
            assert result.json()['effective']['parameters']['days'] == 2 and result.json()['differences'] == []
            assert client.post(url, json=dict(draft, version='missing'), headers=ORIGIN).status_code == 409
        spec = dict(name='manual', strategy=draft['strategy'])
        assert client.put(group, json=spec, headers=ORIGIN).status_code == 200
        blocked = client.post(CONTROL+'/preview', json=draft, headers=ORIGIN)
        assert blocked.status_code == 409 and 'no_authorized_slot' in blocked.text
        body = dict(draft, group_id=GROUP, action='start', operation_id=uuid4().hex)
        preview = client.post(CONTROL+'/preview', json=body, headers=ORIGIN).json()
        revision = preview['effective']['group_revision']
        assert client.put(group, json=dict(spec, revision=revision, name='changed'), headers=ORIGIN).status_code == 200
        result = client.post(CONTROL, json=dict(body, preview_digest=preview['preview_digest']), headers=ORIGIN)
        assert result.status_code == 409 and not monitor.commands
    with browser(settings, tmp_path, monitor) as client:
        assert client.get(CONTROL+'/drafts', headers=ORIGIN).json()['strategy:dual_thrust_etf']['parameters'] == draft['parameters']


def test_group_job_snapshot_survives_edit(tmp_path, monkeypatch):
    from guanheng_app.backtest_jobs import BacktestJobs
    from guanheng_app.job_publication import read
    monkeypatch.setattr(BacktestJobs, '_launch', lambda *args: None)
    config = tmp_path/'market.json'
    atomic(config, dict(t0_etfs=['SSE.ETF.510300']))
    settings = workspace(tmp_path).model_copy(update=dict(market_data_config=str(config)))
    with browser(settings, tmp_path, WatchDog()) as client:
        client.get(CONTROL)
        group = CONTROL+'/groups/'+GROUP
        spec = dict(name='manual', strategy=BODY['strategy'], members=[dict(name='second', parameters=dict(days=2, initial_cash=50000))])
        assert client.put(group, json=spec, headers=ORIGIN).status_code == 200
        revision = client.get(CONTROL+'/groups').json()['groups'][GROUP]['revision']
        key = str(uuid4())
        job = UI+'/backtest-jobs/'+key
        atomic(tmp_path/'.web-control/strategy-drafts.json',
               {'group:' + GROUP: dict(group_revision=revision, parameters={'unknown': 1}, overrides={})})
        path = tmp_path/'.web-control/groups.json'
        atomic(path, {GROUP: dict(read(path)[GROUP], primary_settings=dict(parameters={'unknown': 2}))})
        result = client.put(job, json=dict(BODY, group_id=GROUP, group_revision=revision, initial_capital=5000), headers=ORIGIN)
        assert result.status_code == 200, result.text
        snapshot = result.json()['snapshot']
        assert snapshot['members'][0]['parameters']['days'] == 2
        assert snapshot['weights'] == {BODY['strategy']: 1, 'second': 1}
        assert snapshot['t0_etfs'] == ['SSE.ETF.510300']
        assert client.get(CONTROL+'/groups').json()['groups'][GROUP]['primary_budget'] is None
        online = dict(parameters=dict(initial_cash=20000, days=7, unknown=2))
        atomic(path, {GROUP: dict(read(path)[GROUP], primary_settings=online)})
        assert client.get(CONTROL+'/groups').json()['groups'][GROUP]['primary_budget'] == 20000
        funded = client.put(UI+'/backtest-jobs/'+str(uuid4()), headers=ORIGIN,
                            json=dict(BODY, group_id=GROUP, group_revision=revision, initial_capital=5000))
        assert funded.status_code == 200, funded.text
        assert funded.json()['snapshot']['weights'] == {BODY['strategy']: 20000, 'second': 50000}
        assert funded.json()['snapshot']['parameters'] == snapshot['parameters']
        draft = dict(strategy=BODY['strategy'], version='v1', group_id=GROUP, group_revision=revision)
        for overrides in ({}, {'second': dict(parameters=dict(initial_cash=300))}):
            resolved = client.post(CONTROL+'/resolve?mode=backtest', json=dict(draft, overrides=overrides), headers=ORIGIN)
            assert resolved.json()['differences'] == ['second.initial_cash']
        assert client.put(group, json=dict(spec, revision=revision, members=[]), headers=ORIGIN).status_code == 200
        assert client.get(job).json()['snapshot'] == snapshot
        assert read(tmp_path/'reports'/'.jobs'/key.replace('-', '')/'settings.json') == snapshot


@pytest.mark.parametrize('products', [[], ''])
def test_unrestricted_slots_and_monitor_failure(tmp_path, products):
    monitor = WatchDog()
    monitor.group_ids = lambda deadline: products
    with browser(workspace(tmp_path), tmp_path, monitor) as client:
        client.get(CONTROL)
        assert client.get(CONTROL+'/groups').json()['slots'] == [GROUP]
        def unavailable(deadline):
            raise TimeoutError()
        monitor.group_ids = unavailable
        result = client.post(CONTROL+'/preview', json=dict(strategy=BODY['strategy']), headers=ORIGIN)
        assert result.status_code == 503 and 'monitor_unavailable' in result.text


def test_failed_admission_and_two_tab_auto_identity(tmp_path, monkeypatch):
    from guanheng_app.strategy_groups import Groups, problem
    monitor = WatchDog()
    path = tmp_path/'.web-control/groups.json'
    with browser(workspace(tmp_path), tmp_path, monitor) as client:
        client.get(CONTROL)
        def preview():
            body = dict(strategy=BODY['strategy'], tab_id=uuid4().hex)
            response = client.post(CONTROL+'/preview', json=body, headers=ORIGIN)
            assert response.status_code == 200, response.text
            return dict(body, action='start', operation_id=uuid4().hex, preview_digest=response.json()['preview_digest'])
        first, second = preview(), preview()
        def busy(*args):
            raise problem(409, 'account_busy', '账户占用')
        with monkeypatch.context() as scoped:
            scoped.setattr(Groups, 'reserve_writer', busy)
            assert 'account_busy' in client.post(CONTROL, json=first, headers=ORIGIN).text
            assert 'account_busy' in client.post(CONTROL+'/preview', json=dict(strategy=BODY['strategy']), headers=ORIGIN).text
            assert not path.exists() and not monitor.commands
        assert client.post(CONTROL, json=first, headers=ORIGIN).status_code == 200
        eventually(client, CONTROL+'/operations/'+first['operation_id'], {'succeeded'})
        assert 'preview_changed' in client.post(CONTROL, json=second, headers=ORIGIN).text
        monitor.running = False
        monitor.snapshot = None
        old = client.get(CONTROL+'/groups').json()['groups'][GROUP]
        assert old['auto_created']
        current = client.post(CONTROL+'/preview', json=dict(group_id=GROUP), headers=ORIGIN)
        assert current.status_code == 200, current.text
        uid = current.json()['effective']['portfolio_uid']
        draft = dict(group_id=GROUP, group_revision=old['revision'], strategy=BODY['strategy'], version='v1')
        assert client.put(CONTROL+'/drafts', json=draft, headers=ORIGIN).is_success
        assert client.delete(CONTROL+'/groups/'+GROUP+'?revision='+old['revision'], headers=ORIGIN).is_success
        assert 'group:'+GROUP not in client.get(CONTROL+'/drafts').json()
        new = client.post(CONTROL+'/preview', json=dict(strategy=BODY['strategy']), headers=ORIGIN).json()['effective']
        assert new['portfolio_uid'] != uid and new['group_revision'] != old['revision']


def test_draft_admission_corruption_and_empty_target(tmp_path):
    with browser(workspace(tmp_path), tmp_path, WatchDog()) as client:
        draft = dict(strategy=BODY['strategy'], version='v1')
        url = CONTROL+'/drafts'
        assert client.put(url, json=draft, headers=ORIGIN).status_code == 403
        client.get(CONTROL)
        assert client.get(url).headers['cache-control'] == 'no-store'
        assert 'target_required' in client.post(CONTROL+'/preview', json={'action': 'start'}, headers=ORIGIN).text
        root = tmp_path/'.web-control'
        root.mkdir(exist_ok=True)
        atomic(root/'drain.json', dict(active_drain_id='pending'))
        assert 'admission_paused' in client.put(url, json=draft, headers=ORIGIN).text
        (root/'strategy-drafts.json').write_text('{')
        assert client.get(url).status_code == 503


def test_live_allocation_preview_uses_actual_route(tmp_path):
    settings = workspace(tmp_path)
    atomic(Path(settings.strategy_root)/'wtpy_demos/cta/online.local.json', dict(enable_execution=True))
    def probe(*args):
        return dict(execution_mode='qmt_counter', allocation_preview=dict(status='ready', available_cash=2345,
                    holdings=[], requires_inventory=False, inventory_baseline='b'*64))
    with browser(settings, tmp_path, WatchDog(), runtime_probe=probe) as client:
        client.get(CONTROL)
        body = dict(strategy=BODY['strategy'], parameters=dict(initial_cash=500))
        for expected in ({}, dict(expected_execution_mode='local_paper', expected_deployment_digest='a'*64)):
            result = client.post(CONTROL+'/preview', json=dict(body, **expected), headers=ORIGIN)
            assert result.status_code == 200, result.text
            assert result.json()['allocation_preview']['available_cash'] == 2345
            assert result.json()['execution_mode'] == 'qmt_counter'
            confirm = dict(body, **expected, action='start', operation_id=uuid4().hex, preview_digest=result.json()['preview_id'])
            assert 'execution_target_changed' in client.post(CONTROL, json=confirm, headers=ORIGIN).text


def test_reserved_joint_namespace_and_corrupt_portfolio(tmp_path):
    from guanheng_app.job_publication import result_files
    from guanheng_app.strategy_manifest import discover_strategies
    target = tmp_path/'joint_cta'/'run'
    target.mkdir(parents=True)
    atomic(target/'strategy.json', dict(id='joint_cta', name='collision'))
    assert 'joint_cta' not in discover_strategies(tmp_path)
    (target/'funds.csv').write_text(FUNDS)
    (target/'trades.csv').write_text(TRADES)
    for raw in ('{', '{}', '{"orders": []}'):
        (target/'portfolio.json').write_text(raw)
        with pytest.raises(ValueError):
            result_files(target)


def test_proxy_inventory_preview_matches_first_opening(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from guanheng_app.strategy_control import StrategyControl
    from strategies.host.runner import _ensure_strategies_on_path
    _ensure_strategies_on_path(Path(__file__).resolve().parents[3])
    import paper_allocation
    from account_allocation import Allocation
    from runtime_paths import ledger_identity

    expected = dict(active_trade_route='qmt_counter', source_id='fixture', binding_id='fixture',
                    paper_ledger_generation='', route_epoch=1)
    obs = dict(working=False, frozen=0, available=1234000, positions={'510300.SH': 200}, sellable={'510300.SH': 100})
    monkeypatch.setattr(paper_allocation, 'snapshot', lambda *args: obs)
    values = dict(instruments=['SSE.ETF.510300'])
    seeds = [['uid/first', '500'], ['uid/second', '800.25']]
    with pytest.raises(ValueError, match='runs_root'):
        StrategyControl._allocation_preview(SimpleNamespace(runs_root=None), None, expected, 'mock', values, seeds, {}, None)
    preview = StrategyControl._allocation_preview(SimpleNamespace(runs_root=tmp_path/'runs'), None, expected,
        'mock', values, seeds, {}, None)
    assert preview['required_cash'] == 1300.25 and preview['cash_shortfall'] == 66.25
    assert preview['requires_inventory'] and preview['available_cash'] == 1234
    assert preview['holdings'][0]['parts'][0]['member'] == 'uid/first'
    assert not (tmp_path/'allocation').exists()
    book = Allocation(':memory:', ledger_identity(expected), None)
    try:
        plan = book.inventory(obs, dict(seeds), dict(values, baseline=preview['inventory_baseline'],
                              quantities={'uid/first': {'510300.SH': 150}}))
        assert plan['holdings'][0]['remaining'] == 50
    finally:
        book.close()


def test_explicit_preview_identifies_independent_cli(tmp_path, monkeypatch):
    from guanheng_app.strategy_control import StrategyControl
    monkeypatch.setattr(StrategyControl, 'discover_all_live_cli_runs',
                        lambda self: [dict(strategy_id=BODY['strategy'], group_id=None, execution_mode='read_only')])
    with browser(workspace(tmp_path), tmp_path, WatchDog()) as client:
        client.get(CONTROL)
        body = dict(strategy=BODY['strategy'])
        preview = client.post(CONTROL+'/preview', json=body, headers=ORIGIN).json()
        assert preview['live_groups'] == ['命令行独立进程']
        confirm = dict(body, action='start', operation_id=uuid4().hex, preview_digest=preview['preview_id'])
        blocked = client.post(CONTROL, json=confirm, headers=ORIGIN)
        assert blocked.status_code == 409 and 'cli_running' in blocked.text

        assert client.put(CONTROL+'/groups/'+GROUP, json=dict(body, name='manual'), headers=ORIGIN).is_success
        body['group_id'] = GROUP
        preview = client.post(CONTROL+'/preview', json=body, headers=ORIGIN).json()
        assert preview['live_groups'] == ['命令行独立进程']
        confirm = dict(body, action='start', operation_id=uuid4().hex, preview_digest=preview['preview_id'])
        result = client.post(CONTROL, json=confirm, headers=ORIGIN)
        assert result.status_code == 200, result.text
        eventually(client, CONTROL+'/operations/'+confirm['operation_id'], {'succeeded'})


def test_automatic_start_with_cli_and_direct_retry_without_monitor(tmp_path, monkeypatch):
    from guanheng_app.run_admission import Admission
    from guanheng_app.strategy_control import OperationRequest, StrategyControl
    from guanheng_app.strategy_groups import Groups

    monitor = WatchDog()
    control = StrategyControl(workspace(tmp_path), monitor, Admission(tmp_path/'.web-control'),
                              runs_root=tmp_path/'runs', config_version=2)
    groups = Groups(control)
    monkeypatch.setattr(control, 'discover_all_live_cli_runs',
                        lambda: [dict(strategy_id=BODY['strategy'], group_id=None, execution_mode='read_only')])
    body = OperationRequest(group_id=GROUP, action='start', operation_id=uuid4(), strategy=BODY['strategy'])
    accepted = control.submit(body, 'scheduler', automatic=True)
    deadline = monotonic() + 8
    while monotonic() < deadline and control.operation(body.operation_id)['state'] != 'succeeded':
        sleep(.05)
    assert control.operation(body.operation_id)['state'] == 'succeeded'
    monkeypatch.setattr(groups, 'slots', lambda: pytest.fail('重复请求查询了授权槽'))
    monkeypatch.setattr(control, 'authorized', lambda group: pytest.fail('重复请求查询了监控权限'))
    assert control.submit(body)['run_id'] == accepted['run_id']
    assert len(monitor.commands) == 1


@pytest.mark.parametrize('present', [False, True])
def test_failed_operation_record_restores_auto_group_file(tmp_path, monkeypatch, present):
    from guanheng_app.strategy_control import StrategyControl

    monitor = WatchDog()
    path = tmp_path/'.web-control/groups.json'
    with browser(workspace(tmp_path), tmp_path, monitor) as client:
        client.get(CONTROL)
        if present:
            path.parent.mkdir(exist_ok=True)
            atomic(path, {})
        body = dict(strategy=BODY['strategy'])
        preview = client.post(CONTROL+'/preview', json=body, headers=ORIGIN).json()
        confirm = dict(body, action='start', operation_id=uuid4().hex, preview_digest=preview['preview_id'])

        def fail(self, value):
            assert path.is_file()
            raise OSError('receipt failed')

        monkeypatch.setattr(StrategyControl, '_record', fail)
        with pytest.raises(OSError, match='receipt failed'):
            client.post(CONTROL, json=confirm, headers=ORIGIN)
        assert not monitor.commands
        assert path.read_text().strip() == '{}' if present else not path.exists()
