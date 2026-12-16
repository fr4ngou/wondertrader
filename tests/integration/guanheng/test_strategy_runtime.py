"""离线验证策略运行端。全部连接、行情和 WT 账户均为替身。"""
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace as Obj
from unittest.mock import Mock

import pytest

from guanheng_app.published_json import CollectionStatusPending, read_status_snapshot


def heartbeat_report(path):
    try:
        return read_status_snapshot(path).value
    except CollectionStatusPending:
        return {}


@pytest.fixture
def runtime(monkeypatch):
    strategies = Path(__file__).resolve().parents[3]/'strategies'
    monkeypatch.syspath_prepend(str(strategies))
    monkeypatch.syspath_prepend(str(strategies/'strategy_v1_wtpy'))
    import online_runtime
    import market_data
    import online_account
    monkeypatch.setitem(sys.modules, 'qmt.proxy.v1.reference_pb2', Obj(RuntimeInfoRequest=Obj))
    return Obj(online=online_runtime, market=market_data, account=online_account)


@pytest.fixture
def launch(runtime, tmp_path):
    run = 'a'*32
    manifest = tmp_path/'strategy.json'
    deployment = tmp_path/'online.local.json'
    entry = tmp_path/'run.py'
    client = tmp_path/'client.json'
    shared = tmp_path/'market_data.json'
    shared.write_text('{"version": 7}')
    entry.write_text('pass')
    client.write_text(json.dumps({k:'run.py' for k in ('ca_file','cert_file','key_file','client_id_file')}))
    deployment.write_text(json.dumps(dict(enable_execution=True, client='client.json', binding_id='test')))
    manifest.write_text(json.dumps(dict(id='dual_thrust_etf')))
    values = dict(strategy='dual_thrust_etf', entry='run.py', instruments=['SSE.ETF.510300'],
                  benchmarks=[], parameters=dict(days=30))
    identity = dict(source_id='source', binding_id='test', active_trade_route='local_paper',
                    route_epoch=3, paper_ledger_generation='first')
    common = dict(config_version=7, run_id=run, strategy_version='v1', parameters_digest=runtime.online.digest(values))
    expected = dict(**identity, **common, strategy_id=values['strategy'], enable_execution=True,
                    identity_digest=runtime.online.digest([1, *identity.values()]), client_config=str(client),
                    market_data_config=str(shared), deployment_digest=sha256(deployment.read_bytes()).hexdigest(),
                    manifest_digest=sha256(manifest.read_bytes()).hexdigest(), entry_digest=sha256(entry.read_bytes()).hexdigest())
    key = runtime.online.recovery_id(expected['identity_digest'], dict(ca_file=entry, client_id_file=entry))
    expected.update(runtime_dir=str(tmp_path/'runtime'/values['strategy']/key), process_generation='p1')
    target = tmp_path/run/'expected.json'
    target.parent.mkdir()
    target.write_text(json.dumps(expected))
    settings = dict(**values, **common, descriptor_ref=run+'/expected.json', runs_root=str(tmp_path),
                    descriptor_digest=sha256(target.read_bytes()).hexdigest())

    def start():
        return runtime.online.Launch(tmp_path, deployment, settings, entry)

    info = Obj(role='business', api_version=2, capabilities=['bound_commands'], process_generation='p1', HasField=lambda key: key=='account',
               source_id='source', agent_ready=True, account=Obj(**identity, route_committed=True, writes_enabled=True))
    sdk = Obj(reference=Obj(GetRuntimeInfo=lambda *a, **kw: info), timeout=1)
    return Obj(start=start, settings=settings, deployment=deployment, sdk=sdk, info=info)


def test_parameters_execution_and_generated_binding(launch, tmp_path):
    verified = launch.start()
    assert verified.check(launch.sdk) == 'p1'
    launch.info.process_generation = 'p2'
    with pytest.raises(ValueError, match='进程'):
        verified.check(launch.sdk)
    launch.info.process_generation = 'p1'
    with pytest.raises(ValueError, match='进程'):
        verified.check(launch.sdk)
    generated = verified.bind_generated()
    assert generated == verified.runtime_dir/'generated' and not (tmp_path/'generated').exists()
    assert Path(verified.trader()['state_db']) == verified.runtime_dir/'commands.sqlite'
    (generated/'qmt-identity').write_text('other')
    with pytest.raises(ValueError, match='恢复'):
        verified.bind_generated()
    launch.settings['parameters']['days'] = 5
    with pytest.raises(ValueError, match='参数'):
        launch.start()
    launch.settings['parameters']['days'] = 30
    launch.deployment.write_text('{"enable_execution": false}')
    with pytest.raises(ValueError, match='部署'):
        launch.start()


@pytest.mark.parametrize('field,value', [
    ('source_id','other'), ('binding_id','other'), ('active_trade_route','qmt_counter'),
    ('route_epoch',4), ('paper_ledger_generation','reset'), ('writes_enabled',False), ('route_committed',False),
])
def test_changed_route_blocks_start(launch, field, value):
    verified = launch.start()
    setattr(launch.info if field == 'source_id' else launch.info.account, field, value)
    with pytest.raises(ValueError):
        verified.check(launch.sdk)


def test_page_generation_rejected(runtime, launch):
    verified = launch.start()
    account = runtime.account.Account.__new__(runtime.account.Account)
    account.launch, account.sdk, account.binding, account.timeout = verified, launch.sdk, 'test', 1
    account.messages = Obj(AccountRequest=Obj, AccountListRequest=Obj)
    observation = Obj(**verified.expected, process_generation='p1', trading_day=20260901, observed_at_ms=0)
    balance = Obj(observation=observation, HasField=lambda _:True)
    other = Obj(**(vars(observation) | dict(process_generation='p2')))
    pages = [Obj(info=Obj(observation=obs,next_page_token=token),positions=[])
             for obs,token in ((observation,b'a'),(other,b''))]
    account.api = Obj(GetAccount=Mock(return_value=balance), ListPositions=Mock(side_effect=pages))
    with pytest.raises(ValueError, match='账户观测'):
        account.snapshot(20260901)


def test_atomic_heartbeat_survives_attribution_failure(runtime, launch, tmp_path, monkeypatch):
    verified = launch.start()
    state_db = tmp_path/'commands.sqlite'
    with sqlite3.connect(state_db) as db:
        db.execute('CREATE TABLE broker_links(day)')
        db.executemany('INSERT INTO broker_links VALUES(?)', [(b'20260901',), (b'20260901',)])
    db.close()
    export = Mock(side_effect=[OSError('busy'), 2, 2, 2, 2, 2, 2, 2])
    monkeypatch.setattr(runtime.online, 'publish', export)
    with runtime.online.Heartbeat(verified, state_db, interval=.02) as status:
        status.market()
        status.decision('skipped')
        deadline = monotonic()+2
        while monotonic() < deadline:
            report = heartbeat_report(status.target)
            if report.get('attribution_sequence') == 2:
                break
            sleep(.01)
        assert report['sequence'] >= 3 and report['attribution_sequence'] == 2
        assert report['decision'] == 'skipped' and report['market'] == 'received'
        assert report['process_created'] and report['trade_channel'] == 'unverified'
        assert 'source_id' not in report and 'binding_id' not in report
    assert export.call_args.args == (state_db, tmp_path, verified.identity_digest, '20260901')


def test_sources_cannot_fall_back_to_samples(runtime):
    sample = dict(mode='sample_csv', allow_sample_data=True)
    demo = dict(id='dual_thrust_etf', engine='cta', online={}, backtest={'market_data':sample})
    assert runtime.market.market_config(demo, 'backtest')['mode'] == 'sample_csv'
    with pytest.raises(ValueError):
        runtime.market.market_config(demo, 'online', {'market_data':sample})
    etf = dict(demo, id='resonance_v1')
    for cfg in (sample, {}, dict(mode='wt_local',adjustment='none'),
                dict(mode='qmt_proxy',adjustment='none',analysis_adjustment='front_ratio')):
        with pytest.raises(ValueError):
            runtime.market.market_config(etf, 'backtest', {'market_data':cfg})
    with pytest.raises(ValueError, match='Tick'):
        runtime.market.market_config(dict(demo,id='hft_if',engine='hft'), 'backtest',
                                     {'market_data':dict(mode='wt_local', adjustment='none', archive_tick=False)})


@pytest.mark.parametrize('native, missing', [
    ([202609011000], 202609010955),
    ([202609010950,202609011000], 202609010955),
    ([202609010955,202609011000], None),
])
def test_local_window_reports_gaps(runtime, native, missing):
    calendar = dict(version='v1',calendar_coverage={s:[20260101,20261231] for s in ('SH','SZ')},
                    calendar_weekday_closures=dict(SH=[],SZ=[]))
    bars = Obj(bartimes=native, closes=[1]*len(native))
    ctx = Obj(stra_get_date=lambda:20260901, stra_get_time=lambda:1000, stra_get_bars=Mock(return_value=bars))
    cfg = dict(mode='wt_local',calendar=calendar)
    if missing is None:
        assert runtime.market.online_bars(cfg, ctx, 'SSE.ETF.510300', 'm5', 2, 1) is bars
    else:
        with pytest.raises(ValueError, match=f'首根缺失时间 {missing}'):
            runtime.market.online_bars(cfg, ctx, 'SSE.ETF.510300', 'm5', 2, 1)
    ctx.stra_get_bars.assert_called_once_with('SSE.ETF.510300', 'm5', 2, isMain=True)


def test_only_caught_up_channel_can_write(runtime, launch, tmp_path):
    verified = launch.start()
    status = runtime.online.Heartbeat(verified, tmp_path/'commands.sqlite')
    status.sdk, status.channel = launch.sdk, Mock()
    status.channel.state.return_value = 0
    assert not status.allow_write()
    status.channel.state.return_value = 20260901
    assert status.allow_write()
    launch.info.process_generation = 'p2'
    assert not status.allow_write() and verified.changed.is_set()
    launch.info.process_generation = 'p1'
    assert not status.allow_write()


@pytest.mark.parametrize('reason', ['manual', 'generation', 'restart'])
def test_stop_drains_before_exit(runtime, launch, tmp_path, monkeypatch, reason):
    verified = launch.start()
    status = runtime.online.Heartbeat(verified, tmp_path/'commands.sqlite', interval=.02)
    channel = Mock()
    channel.state.return_value = 20260901
    monkeypatch.setattr(runtime.online, 'TraderChannel', lambda *args: channel)
    exited = Mock()
    monkeypatch.setattr(runtime.online, 'exit_host', exited)
    monkeypatch.setattr(runtime.online, 'sleep', Mock())
    started, done = Event(), Event()
    writes = []
    def calculation():
        started.set()
        status.stop.wait(timeout=2)
        if status.allow_write():
            writes.append('target')
        done.set()
    def drain():
        assert done.is_set() and not writes
        return True
    channel.drain.side_effect = drain
    def request(*args):
        worker = Thread(target=status.callback, args=(calculation,))
        worker.start()
        assert started.wait(1)
        if reason == 'manual':
            status.target.with_name('stop-request.json').write_text(json.dumps(dict(
                run_id=verified.run_id, operation_id='confirmed')))
        elif reason == 'generation':
            launch.info.process_generation = 'next'
        else:
            channel.state.return_value = -2
    engine = Mock()
    engine.run.side_effect = request
    with status:
        status.run(launch.sdk, engine, None)
    status.exit_after_cleanup(None, None, None)
    report = json.loads(status.target.read_bytes())
    channel.drain.assert_called_once()
    assert done.is_set() and not writes
    if reason == 'manual':
        assert report['runtime_state'] == 'stopping' and report['stop_ready']
        assert report['stop_operation_id'] == 'confirmed'
        exited.assert_called_once_with(0)
    else:
        assert report['runtime_state'] == 'failed' and not report.get('stop_ready')
        assert report['trade_channel'] == ('identity_changed' if reason == 'generation' else 'lost')
        exited.assert_called_once_with(1)


def test_replayed_links_publish_by_broker_day(runtime, launch, tmp_path):
    verified = launch.start()
    status = runtime.online.Heartbeat(verified, tmp_path/'commands.sqlite')
    db = sqlite3.connect(status.db)
    try:
        db.executescript('CREATE TABLE broker_links(day,symbol,broker,command); CREATE TABLE command_runs(command,run);')
        db.execute('INSERT INTO command_runs VALUES(?,?)', (b'cmd', verified.run_id.encode()))
        for day in ('20260902', '20260901'):
            db.execute('INSERT INTO broker_links VALUES(?,?,?,?)', (day.encode(), b'510300.SH', b'123', b'cmd'))
            db.commit()
            status._publish()
            data = json.loads((status.target.parent/'attribution'/(day+'.json')).read_bytes())
            assert data['trading_day'] == day and data['records'][0]['broker_order_id'] == '123'
    finally:
        db.close()


@pytest.mark.parametrize('resolved', [False, True])
def test_pending_commands_checked_after_native_configuration(runtime, launch, tmp_path, resolved):
    from contextlib import closing
    from online_guard import check_recovery

    verified = launch.start()
    path = tmp_path / 'commands.sqlite'
    status = runtime.online.Heartbeat(verified, path)
    engine, channel = Mock(), Mock()
    channel.state.return_value = 0
    with closing(sqlite3.connect(path)) as db:
        db.execute('CREATE TABLE commands(pending INTEGER)')
        db.execute('INSERT INTO commands VALUES (1)')
        db.commit()
        check_recovery(tmp_path, {}, dict(positions={}, working=False), check_pending=False)

        def configure():
            if resolved:
                db.execute('UPDATE commands SET pending=0')
                db.commit()
        engine.commitConfig.side_effect = configure
        engine.run.side_effect = lambda _: status.stop.set()
        def verify():
            engine.commitConfig.assert_called_once()
            check_recovery(tmp_path, {}, dict(positions={}, working=False))
        if resolved:
            status.run(launch.sdk, engine, None, verify, channel=channel)
            engine.run.assert_called_once_with(True)
        else:
            with pytest.raises(ValueError, match='结果未知'):
                status.run(launch.sdk, engine, None, verify, channel=channel)
            engine.run.assert_not_called()


def test_stop_during_configuration_prevents_engine_start(runtime, launch, tmp_path, monkeypatch):
    verified = launch.start()
    status = runtime.online.Heartbeat(verified, tmp_path/'commands.sqlite')
    channel = Mock()
    channel.state.return_value = 0
    monkeypatch.setattr(runtime.online, 'TraderChannel', lambda *args: channel)
    engine, verify = Mock(), Mock()
    engine.commitConfig.side_effect = lambda: status.target.with_name('stop-request.json').write_text(
        json.dumps(dict(run_id=verified.run_id, operation_id='confirmed')))
    with status:
        status.run(launch.sdk, engine, None, verify)
    channel.drain.assert_called_once()
    engine.run.assert_not_called()
    verify.assert_not_called()


def test_heartbeat_needs_trader_baseline_and_caught_up_reports(runtime, launch, tmp_path):
    verified = launch.start()
    with runtime.online.Heartbeat(verified, tmp_path/'commands.sqlite', interval=.02) as status:
        status.channel = Mock()
        status.channel.state.return_value = 0
        status.sdk = launch.sdk

        def next_report(expected):
            sequence = status.report['sequence']
            until = monotonic() + 2
            while monotonic() < until:
                report = heartbeat_report(status.target)
                if report and report['sequence'] > sequence and report['trade_channel'] == expected:
                    return
                sleep(.01)
            pytest.fail(f'未收到交易通道状态 {expected}')

        next_report('unverified')
        status.channel.state.return_value = 20260901
        next_report('ready')
        status.channel.state.return_value = 0
        next_report('unverified')


def test_launch_records_pid_before_initializing_trader(launch):
    import os
    verified = launch.start()
    folder = verified.root / verified.run_id
    marker = json.loads((folder/'process.json').read_bytes())
    assert marker['run_id'] == verified.run_id and marker['pid'] == os.getpid()
    assert marker['process_created'] and not (folder/'status.json').exists()
    (folder/'process.json').write_text(json.dumps(dict(marker, pid=1)))
    with pytest.raises(ValueError, match='其他进程'):
        launch.start()
