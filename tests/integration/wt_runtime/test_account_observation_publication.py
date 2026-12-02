"""账户观察发布故障只影响可见性；替身扫描器全程零 SDK 调用。"""
import errno
import importlib.util
import json
from pathlib import Path
import sys
from threading import Event
import time
from types import SimpleNamespace

import pytest

from guanheng_wt_runtime import account_observation_process as owner


@pytest.fixture(params=['runtime', 'observer'])
def module(request, monkeypatch):
    if request.param == 'runtime':
        return owner
    repository = Path(__file__).resolve().parents[3]
    source = (repository / 'packages/observer-read-side/wt_runtime/guanheng_wt_runtime'
              / 'account_observation_process.py')
    spec = importlib.util.spec_from_file_location('guanheng_wt_runtime.observer_account_test', source)
    variant = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, variant)
    spec.loader.exec_module(variant)
    return variant


def test_observation_write_and_size_failures_keep_scan_owner_running(module, tmp_path, monkeypatch):
    monkeypatch.setattr(module, 'PUBLICATION_BYTES', 4096)
    scan = SimpleNamespace(total_seconds=2, configuration_sha256='a' * 64, account='synthetic',
                           environment='test', max_rows=1, ipc_schema=1, inspection_version=1,
                           source='synthetic', read_profile_version=1)
    config = SimpleNamespace(scan=scan, control_root=tmp_path, startup_seconds=2,
                             stop_seconds=3, refresh_seconds=.01, native_sha256=())
    recovered = Event()
    rounds = []
    failures = []
    prior = []
    replace_status = module.replace_status

    def run_scan(_config, scan_id, _deadline, _stop):
        rounds.append(scan_id)
        if len(rounds) == 2:
            prior.append(json.loads((process._directory / 'observation.json').read_bytes()))
        observation = {'payload': 'x' * 4096} if len(rounds) == 1 else {'payload': 'fresh'}
        return SimpleNamespace(scan_id=scan_id, complete=True, observation=observation,
                               completion={}, close={'error_code': None})

    def replace(candidate, target):
        if target.name == 'observation.json':
            value = json.loads(candidate.read_bytes())
            if value['state'] == 'refreshing' and not failures:
                # 首轮状态写失败，首个扫描结果还会独立超过读端字节预算。
                failures.append(candidate)
                raise OSError(errno.ENOSPC, 'synthetic observation write failure')
        else:
            value = None
        replace_status(candidate, target)
        if value and value['state'] == 'ready':
            recovered.set()

    monkeypatch.setattr(module, 'replace_status', replace)
    scanner = SimpleNamespace(run=run_scan, pending=False, reap=lambda _deadline: True)
    process = module.AccountObservationProcess(config, scanner=scanner)
    try:
        assert process.start(time.monotonic() + 2)
        assert recovered.wait(5)
        assert process.status()['ready']
        assert len(rounds) >= 2
        assert prior[0]['state'] == 'waiting'
        assert prior[0]['observation'] is None
        assert not failures[0].exists()
    finally:
        assert process.close(3)
    final = json.loads((process._directory / 'observation.json').read_bytes())
    assert final['observation'] == {'payload': 'fresh'}
    assert final['scan_id'] != rounds[0]
