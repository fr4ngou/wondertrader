"""WatchDog 两步登记故障恢复。测试替身不调用原生监控或启动进程。"""
from copy import deepcopy
import json
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest

from guanheng_app.native_wt_monitor import NativeWtMonitor, SessionExpired, StartNotSent, registration_snapshot
from guanheng_app.run_admission import Admission
from guanheng_app.settings import ConsoleSettings
from guanheng_app.strategy_control import StrategyControl


GROUP = 'temporary'
MUTATIONS = {'addgrp', 'cfgmon', 'startgrp'}


class FakeWatchDog:
    def __init__(self, root):
        self.root = root
        self.config = root/'monitor.json'
        self.config.write_text(json.dumps(dict(endpoint='http://localhost:1', group_id=GROUP,
            loginid='mock', password='mock', allow_group_control=True)))
        self.group = None
        self.watch = {}
        self.fault = None
        self.calls = []
        self.manifest = SimpleNamespace(folder=root/'source', entry=Path('run.py'),
                                        data=dict(name='test', engine='cta'))
        self.manifest.folder.mkdir()
        self.reopen()

    def reopen(self):
        self.monitor = NativeWtMonitor(self.config)
        self.monitor._post = self.post

    def values(self, route='a'):
        return dict(entry='run.py', strategy='demo', parameters={}, instruments=[], benchmarks=[],
                    runtime_dir=str(self.root/'runtime'/route), run_id=uuid4().hex)

    def start(self, values):
        return self.monitor.start_selected(monotonic()+3, GROUP, self.manifest, values, 'mock-python')

    def registration(self):
        return self.monitor.registration(monotonic()+3)

    def post(self, route, body, deadline):
        if route == 'login':
            return {}
        if route == 'qrygrp':
            return dict(groups=[deepcopy(self.group)] if self.group else [])
        if route == 'qrymons':
            return dict(schedules=deepcopy(self.watch))
        if route == 'qrymon':
            return dict(config=deepcopy(self.watch.get(GROUP)))
        assert route in MUTATIONS
        self.calls.append(route)
        if route == 'addgrp':
            self.group = dict(body, id=GROUP, running=False)
            if self.fault == 'race':
                self.watch[GROUP] = {'id': GROUP, 'param': 'manual'}
        elif route == 'cfgmon':
            if self.fault == 'before_config':
                raise TimeoutError()
            self.watch[GROUP] = deepcopy(body['config'])
            if self.fault == 'after_config':
                raise TimeoutError()
            if self.fault == 'readback':
                self.watch[GROUP]['param'] = 'manual'
        elif route == 'startgrp':
            if self.fault == 'expired':
                raise SessionExpired()
            if self.fault == 'lost_start':
                raise TimeoutError()
            self.group['running'] = True
        return {}


def test_long_group_path_preserves_original_registration_and_recovers(tmp_path):
    dog = FakeWatchDog(tmp_path)
    values = dog.values()
    runtime = tmp_path/'strategy-runtime/groups'/uuid4().hex/'dual_thrust_etf'/('e'*64)
    while len(str(runtime)) < 200:
        runtime /= 'nested'
    values['runtime_dir'] = str(runtime)
    dog.fault = 'after_config'
    with pytest.raises(StartNotSent):
        dog.start(values)
    assert dog.group['path'] == str(runtime)
    dog.reopen()
    assert dog.registration()['not_dispatched']
    dog.fault = None
    dog.start(values)
    assert not dog.monitor._receipt(str(runtime)).exists()


@pytest.mark.parametrize('fault', ['before_config', 'after_config', 'expired'])
@pytest.mark.parametrize('migrate', [False, True])
def test_partial_registration_survives_restart_and_requires_new_confirmation(tmp_path, fault, migrate):
    dog = FakeWatchDog(tmp_path)
    if migrate:
        dog.start(dog.values('previous'))
        dog.group['running'] = False
        dog.calls.clear()
    values = dog.values()
    dog.fault = fault
    with pytest.raises(StartNotSent):
        dog.start(values)
    dog.reopen()
    current = dog.registration()
    assert current['not_dispatched'] and current['running'] is False
    digest = registration_snapshot(GROUP, values)[1]
    assert current['snapshot']['digest'] == digest and current['snapshot']['run_id'] == values['run_id']
    control = StrategyControl(ConsoleSettings(), dog.monitor, Admission(tmp_path/'ops'), None, runs_root=tmp_path/'runs')
    control._record(dict(action='start', group_id=GROUP, run_id=values['run_id'], operation_id=uuid4().hex,
                         registration_digest=digest, state='failed', submitted=False))
    assert control.current_run(monotonic()+2)['state'] == 'stopped'
    assert dog.monitor.read(monotonic()+2)['results_pending']
    failed_calls = ['addgrp', 'cfgmon'] + (['startgrp'] if fault == 'expired' else [])
    assert dog.calls == failed_calls
    dog.fault = None
    following = dog.values()
    dog.start(following)
    assert dog.calls == failed_calls + ['cfgmon', 'startgrp']
    assert dog.registration()['snapshot']['run_id'] == following['run_id']
    assert not dog.registration().get('not_dispatched')


@pytest.mark.parametrize('conflict', ['owner', 'running', 'unknown', 'pid', 'path', 'name', 'watch', 'snapshot', 'receipt'])
def test_partial_registration_cannot_overwrite_changed_target(tmp_path, conflict):
    dog = FakeWatchDog(tmp_path)
    values = dog.values()
    dog.fault = 'before_config'
    with pytest.raises(StartNotSent):
        dog.start(values)
    dog.fault = None
    if conflict == 'watch':
        dog.watch[GROUP] = dict(id=GROUP, param='manual')
    elif conflict == 'snapshot':
        next((dog.manifest.folder/'.guanheng-runs').glob('*.json')).write_text('{}')
    elif conflict == 'receipt':
        dog.monitor._receipt(values['runtime_dir']).unlink()
    else:
        dog.group.update(dict(owner=dict(info='manual'), running=dict(running=True), unknown=dict(running=None),
                              pid=dict(pid=42), path=dict(path=str(tmp_path)), name=dict(name='manual'))[conflict])
    assert not dog.registration().get('not_dispatched')
    with pytest.raises(StartNotSent):
        dog.start(dog.values())
    assert dog.calls == ['addgrp', 'cfgmon']


@pytest.mark.parametrize('fault,expected', [('race', ['addgrp']), ('readback', ['addgrp', 'cfgmon'])])
def test_recheck_before_both_schedule_and_launch(tmp_path, fault, expected):
    dog = FakeWatchDog(tmp_path)
    dog.fault = fault
    with pytest.raises(StartNotSent):
        dog.start(dog.values())
    assert dog.calls == expected
    assert not dog.registration().get('not_dispatched')


def test_lost_start_reply_never_proves_not_dispatched(tmp_path):
    dog = FakeWatchDog(tmp_path)
    dog.fault = 'lost_start'
    with pytest.raises(TimeoutError):
        dog.start(dog.values())
    dog.reopen()
    assert dog.calls == ['addgrp', 'cfgmon', 'startgrp']
    assert not dog.registration().get('not_dispatched')
