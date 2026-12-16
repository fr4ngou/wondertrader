import json
from time import monotonic
from guanheng_app.wt_monitor_panels import MonitorPanels, PANELS


def test_pending_registration_for_authorized_secondary_group(tmp_path, monkeypatch):
    from guanheng_app.native_wt_monitor import OWNER

    reader = MonitorPanels(tmp_path/'monitor.json')
    reader.config = dict(group_id='alpha', endpoint='http://localhost:8080')
    reader.auth = {}
    group = dict(id='beta', info=OWNER, path=str(tmp_path), running=False)
    monkeypatch.setattr(reader, '_groups', lambda _: {'beta': group})

    def request(route, args, _):
        assert route == 'qrymon' and args['groupid'] == 'beta'
        return {'config': {}}

    monkeypatch.setattr(reader, '_post', request)
    monkeypatch.setattr(reader, '_pending_registration', lambda candidate, watch: {'run_id': 'pending'})
    result = reader._query(monotonic()+1, 'beta', 'portfolio', 'positions', '')
    assert result['state'] == 'pending' and result['rows'] == []


def test_authorized_groups_and_member_scopes(tmp_path):
    path = tmp_path/'monitor.json'
    path.write_text(json.dumps(dict(group_id='alpha', endpoint='http://localhost:8080',
                                    loginid='observer', password='mock')))
    reader = MonitorPanels(path)
    groups = [dict(id=k, path='private', running=True) for k in ('alpha', 'alp', 'beta')]
    moved = False

    def request(route, args, deadline):
        if route == 'login':
            return dict(userinfo=dict(products='alpha,beta'))
        if route == 'qrygrp':
            return dict(groups=groups)
        if route == 'qrylogs':
            assert args['id'] == 'beta' and args['type'] == 'Runner'
            return dict(content="password=private")
        assert args['groupid'] in ('alpha', 'beta')
        if route == 'qrymon':
            return dict(config=dict(guard=True, param='private', schedule=dict(active=True,
                weekflag='0111110', tasks=[dict(active=True, time=925, action=0, extra='private')])))
        if route == 'qrystras':
            return dict(strategies=['one', 'two'])
        if route == 'qrychnls':
            return dict(channels=['c1', 'c2'])
        if moved:
            groups[2]['path'] = 'new'
        for scope, panels in PANELS.items():
            for selected, key in panels.values():
                if route != selected:
                    continue
                if scope == 'channel':
                    assert args['channelid'] == 'c2'
                    if key == 'funds':
                        return dict(funds=dict(c1=dict(CNY=dict(balance=500)), c2=dict(CNY=dict(balance=123))))
                    if key == 'positions':
                        return dict(positions=[{'code':'SSE.ETF.510300', 'long':dict(newvol=2, private='private')}])
                if scope == 'strategy':
                    assert args['strategyid'] == 'two'
                if key == 'performance':
                    return dict(performance={'SSE.510300':dict(closeprofit=12)})
                return {key: [dict(code='SSE.ETF.510300', date=20261201, fee=1, unknown='private')]}
        raise AssertionError(route)

    reader._post = request
    for scope, panels in PANELS.items():
        for panel in panels:
            member = dict(portfolio='', strategy='two', channel='c2')[scope]
            data = reader.query(monotonic()+1, 'beta', scope, panel, member)
            assert data['groups'] == ['alpha','beta'] and data['state'] == 'ready'
            assert len(data['rows']) == 1 and 'private' not in str(data)
            if scope == 'channel' and panel == 'funds':
                assert data['rows'] == [dict(currency='CNY', balance=123)]
    assert reader.query(monotonic()+1, 'alp', 'strategy', 'trades', '')['state'] == 'missing'
    moved = True
    for _ in range(2):
        result = reader.query(monotonic()+1, 'beta', 'channel', 'funds', 'c2')
        assert result['state'] == 'pending' and result['rows'] == []


def test_channel_tail_and_sse_reset_on_registration_change(tmp_path, monkeypatch):
    import asyncio
    from guanheng_app.wt_monitor_feed import channel_tail, HEADERS, events, runner_lines
    import pytest
    files = tmp_path/'generated/traders/mock'
    files.mkdir(parents=True)
    rows = [f'{i},20261130,93100123,SSE.ETF.510300,BUY,100,0,3.20,L{i},FALSE,test' for i in range(205)]
    (files/'orders.csv').write_text(HEADERS['orders']+'\n'+'\n'.join(rows)+'\npartial')
    (files/'trades.csv').write_text(HEADERS['trades']+'\n11,20261130,93000000,SSE.ETF.510300,BUY,100,3.20,T1,L11\n')
    data = channel_tail(tmp_path, 'mock', 'orders')
    assert len(data) == 200 and data[0]['orderid'] == 'L5' and data[-1]['total'] == '100'
    assert data[-1]['time'] == '20261130093100123' and 'remark' not in data[-1]
    assert channel_tail(tmp_path, 'mock', 'trades')[0]['tradeid'] == 'T1'
    with pytest.raises(ValueError):
        channel_tail(tmp_path, '../escape', 'trades')
    assert 'test-secret' not in str(runner_lines('token=test-secret'))
    assert '0123456789' not in str(runner_lines('account=0123456789'))
    class Request:
        async def is_disconnected(self):
            return False

    async def simulate():
        snapshots = iter([('a', 1), ('a', 1), ('a', 2), ('b', 3)])
        async def query():
            revision, length = next(snapshots)
            return dict(group_id='alpha', member='mock', revision=revision, local_channel=True,
                        state='ready', rows=data[:length])
        async def wait(seconds):
            pass
        monkeypatch.setattr(asyncio, 'sleep', wait)
        return [frame async for frame in events(Request(), query, 'alpha', 'mock', 'a')]

    frames = asyncio.run(simulate())
    assert 'L5' in frames[0] and frames[1].startswith(':') and 'L6' in frames[2]
    assert frames[-1].startswith('event: reset') and 'L7' not in frames[-1]

    async def revoke_during_read():
        valid = True

        async def query():
            nonlocal valid
            valid = False
            return dict(group_id='alpha', member='mock', revision='a', local_channel=True,
                        state='ready', rows=data[:1])

        return [frame async for frame in events(Request(), query, 'alpha', 'mock', 'a',
                                                session_valid=lambda: valid)]

    assert asyncio.run(revoke_during_read()) == []


def test_native_filters_safe_update_and_conflicts(tmp_path):
    from hashlib import sha256
    from threading import Lock
    from types import SimpleNamespace
    import pytest
    from fastapi import HTTPException
    from guanheng_app.wt_group_filters import _filters, FilterChange
    from guanheng_app.run_admission import Admission
    from guanheng_app.native_wt_monitor import OWNER
    from guanheng_app.job_publication import read, atomic
    folder = tmp_path/'strategy-runtime/demo'/('8'*64)
    (folder/'generated').mkdir(parents=True)
    atomic(folder/'generated'/'marker.json', dict(marks=['s'], executers=['exec']))
    atomic(folder/'wt.json', dict(env=dict(name='cta', filters='filters.json')))
    run = 'a'*32
    expected = tmp_path/'runs'/run/'expected.json'
    expected.parent.mkdir(parents=True)
    atomic(expected, dict(runtime_dir=str(folder)))
    record = dict(action='start', group_id='one', run_id=run, registration_digest='known',
                  descriptor_digest=sha256(expected.read_bytes()).hexdigest())
    current = dict(group_id='one', state='stopped', run_id=run, settings=dict(instruments=['SSE.ETF.510300']))
    file = folder/'filters.json'
    def post(route, args, deadline):
        if route == 'qrymon':
            return dict(config=dict(guard=False))
        assert route == 'qryportfilters' and args == dict(groupid='one')
        saved = read(file) or {}
        return dict(filters=dict(strategy_filters={'s':bool(saved.get('strategy_filters'))},
                                 executer_filters={'exec':False},
                                 code_filters={k:True for k in saved.get('code_filters', {})}))
    monitor = SimpleNamespace(config={'group_id':'one'}, auth={}, lock=Lock(), products=['one'],
                              _connect=lambda d:None, _post=post,
                              _group=lambda d:dict(info=OWNER,path=str(folder),running=False),
                              _registered_snapshot=lambda *args:dict(digest='known', member_codes=['SSE.ETF.510500']))
    control = SimpleNamespace(current_run=lambda d:current, runs_root=tmp_path/'runs', monitor=monitor,
                              group_lock=Lock(), memory_lock=Lock(), groups=None, admission=Admission(tmp_path),
                              last_current=current, records=lambda:[record], authorized=lambda g:True,
                              pending=lambda:[], previews={'previous':1})
    info = _filters(control, 'one')
    assert info['editable'] and info['options']['executer_filters'] == ['exec']
    assert info['options']['code_filters'] == ['SSE.ETF.510300', 'SSE.ETF.510500']
    change = FilterChange(revision=info['revision'], strategy_filters=['s'], code_filters=[], executer_filters=[])
    invalid = change.model_copy(update={'strategy_filters':['hidden']})
    with pytest.raises(HTTPException) as exc:
        _filters(control, 'one', invalid)
    assert exc.value.status_code == 422 and not file.exists()
    current['state'] = 'running'
    with pytest.raises(HTTPException) as exc:
        _filters(control, 'one', change)
    assert exc.value.status_code == 403 and not file.exists()
    current['state'] = 'stopped'
    assert _filters(control, 'one', change)['saved']
    assert not control.previews and read(file)['strategy_filters'] == {'s':{'action':'redirect','target':0}}
    with pytest.raises(HTTPException) as exc:
        _filters(control, 'one', change)
    assert exc.value.status_code == 409
    atomic(file, {'strategy_filters':{'s':{'action':'ignore'}}})
    with pytest.raises(HTTPException):
        _filters(control, 'one')
    atomic(folder/'wt.json', dict(env=dict(name='hft')))
    with pytest.raises(HTTPException) as exc:
        _filters(control,'one')
    assert exc.value.detail['code'] == 'filter_unsupported'


def test_filter_http_boundary_rejects_foreign_origin_and_missing_session(tmp_path):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from guanheng_app.strategy_control import StrategyControl
    from guanheng_app.run_admission import Admission
    from guanheng_app.wt_group_filters import install_filters

    app = FastAPI()
    app.state.strategy_control = StrategyControl(SimpleNamespace(strategy_root=tmp_path), None,
                                                 Admission(tmp_path), None)
    install_filters(app)
    route = '/v1/ui/strategy-control/filters?group_id=alpha'
    body = dict(revision='1'*64, strategy_filters=[], code_filters=[], executer_filters=[])
    with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 50124)) as client:
        assert client.put(route, json=body, headers={'Origin':'http://example.org'}).status_code == 403
        denied = client.put(route, json=body, headers={'Origin':'http://localhost'})
        assert denied.status_code == 403 and denied.json()['detail']['code'] == 'session_required'
        assert client.get(route, headers={'Origin':'http://localhost'}).status_code == 403
        assert client.put(route, json=dict(body, path='bad'), headers={'Origin':'http://localhost'}).status_code == 422
