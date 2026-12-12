"""离线验证策略运行端。全部连接、行情和 WT 账户均为替身。"""
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sys
from time import monotonic, sleep
from types import SimpleNamespace as Obj
from unittest.mock import Mock

import pytest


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
    assert verified.check(launch.sdk) == 'p2'
    generated = verified.bind_generated(tmp_path)
    (generated/'qmt-identity').write_text('other')
    with pytest.raises(ValueError, match='恢复目录'):
        verified.bind_generated(tmp_path)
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
    state_db.touch()
    export = Mock(side_effect=[OSError('busy'), 2, 2, 2, 2, 2, 2, 2])
    monkeypatch.setattr(runtime.online, 'publish', export)
    with runtime.online.Heartbeat(verified, state_db, interval=.02) as status:
        status.market()
        status.decision('skipped')
        deadline = monotonic()+2
        while monotonic() < deadline:
            report = json.loads(status.target.read_bytes())
            if report['attribution_sequence'] == 2:
                break
            sleep(.01)
        assert report['sequence'] >= 3 and report['attribution_sequence'] == 2
        assert report['decision'] == 'skipped' and report['market'] == 'received'
        assert report['process_created'] and report['trade_channel'] == 'unverified'
        assert 'source_id' not in report and 'binding_id' not in report
    assert export.call_args.args[:3] == (state_db, tmp_path, verified.identity_digest)


def test_sources_cannot_fall_back_to_samples(runtime):
    sample = dict(mode='sample_csv', allow_sample_data=True)
    demo = dict(id='dual_thrust_etf', engine='cta', online={}, backtest={'market_data':sample})
    assert runtime.market.market_config(demo, 'backtest')['mode'] == 'sample_csv'
    with pytest.raises(ValueError):
        runtime.market.market_config(demo, 'online', {'market_data':sample})
    etf = dict(demo, id='resonance_v1')
    for cfg in (sample, {}, dict(mode='wt_local',adjustment='none'),
                dict(mode='qmt_proxy',adjustment='front_ratio',analysis_adjustment='front_ratio')):
        with pytest.raises(ValueError):
            runtime.market.market_config(etf, 'backtest', {'market_data':cfg})
    dual = dict(mode='qmt_proxy', adjustment='none', analysis_adjustment='front_ratio')
    assert runtime.market.market_config(etf, 'backtest', {'market_data':dual}) == dual
    with pytest.raises(ValueError, match='Tick'):
        runtime.market.market_config(dict(demo,id='hft_if',engine='hft'), 'backtest',
                                     {'market_data':dict(mode='wt_local', adjustment='none', archive_tick=False)})


@pytest.mark.parametrize('native', [[202609011000], [202609010950,202609011000]])
def test_hybrid_checks_count_and_missing_minutes(runtime, monkeypatch, native):
    market = runtime.market
    calendar = dict(version='v1',calendar_coverage={s:[20260101,20261231] for s in ('SH','SZ')},
                    calendar_weekday_closures=dict(SH=[],SZ=[]))
    ctx = Obj(stra_get_date=lambda:20260901, stra_get_time=lambda:1000,
              stra_get_bars=lambda *a,**kw:Obj(bartimes=native, closes=[1]*len(native)))
    cfg = dict(mode='wt_local',calendar=calendar)
    source = Mock()
    with pytest.raises(ValueError, match='本地 WT'):
        market.online_bars(cfg, source, ctx, 'SSE.ETF.510300','m5',2,1)
    source.query.assert_not_called()
    monkeypatch.setattr(market, 'proxy_days', lambda *a:[20260831,20260901])
    bars = [Obj(start=datetime(2026,9,1,9,minute,tzinfo=market.SHANGHAI),open=1,close=1,low=1,high=1)
            for minute in (50,55)]
    source.query.return_value = Obj(complete=True,source='qmt',gaps=[],bars=bars)
    cfg.update(mode='wt_local_with_qmt')
    assert market.online_bars(cfg,source,ctx,'SSE.ETF.510300','m5',2,1).closes == [1,1]
    assert source.query.call_args.kwargs['adjustment'] == 'none'
    bars[0].start -= timedelta(minutes=5)
    with pytest.raises(ValueError, match='闭合时间'):
        market.online_bars(cfg,source,ctx,'SSE.ETF.510300','m5',2,1)
