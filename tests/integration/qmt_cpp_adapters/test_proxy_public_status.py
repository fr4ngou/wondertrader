"""Exercise real publisher threads and manager receipts with a mock SHM link, without QMT."""
from contextlib import ExitStack
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'src/QmtAdapters'))
from manager.runtime import ProxyOwner, ProxyRuntime
from proxy import public_status
from proxy.activity import Activity
from proxy.public_status import PublicStatus, ProxyStatus


DIGEST = 'a' * 64


def wait_for(predicate):
    deadline = time.monotonic() + 4
    while not predicate():
        assert time.monotonic() < deadline, 'publisher did not converge'
        time.sleep(.02)


def publisher(pair, root):
    return PublicStatus(root, 'qmt_proxy', configuration_sha256=DIGEST, private_dirs=(pair,))


def observe(pub, owner, pair, channel):
    service = SimpleNamespace(activity=Activity(), pair_directory=pair)
    pub.observe(ProxyStatus(channel, service))
    pub.update('ready', {'qmt_proxy': 'ready', 'qmt_agent_link': 'starting'})
    owner.publish('ready', public_control=pub.control, digest=DIGEST)


def link(runtime):
    return runtime.status()['components'].get('qmt_agent_link', {}).get('state')


@pytest.mark.parametrize('damage', [b'\0' * 531, None])
def test_recover_own_previous_status_without_carrying_over_handshake(tmp_path, damage):
    pair = tmp_path / 'pair'
    pair.mkdir()
    rt = ProxyRuntime(pair)
    root = rt.public_dir
    channel = SimpleNamespace(connection_status=lambda: (0, False, True))
    with publisher(pair, root) as old:
        old.update('ready', {'qmt_agent_link': 'ready'})
    if damage is None:
        old.status_file.unlink()
    else:
        old.status_file.write_bytes(damage)
    for _ in range(2):
        with ProxyOwner(pair, root) as owner, publisher(pair, root) as pub:
            assert pub.installed and pub.instance == old.instance and pub.control != old.control
            assert json.loads(pub.pointer.read_bytes())['wt_control_id'] == pub.control
            observe(pub, owner, pair, channel)
            wait_for(lambda: link(rt) == 'starting')
            for generation, connected, expected in ((1, True, 'ready'), (1, False, 'faulted'), (2, True, 'ready')):
                channel.connection_status = lambda: (generation, connected, True)
                pub.update()
                wait_for(lambda: link(rt) == expected)
            channel.connection_status = lambda: (0, False, True)
        assert not rt.status()['components']
    if damage is not None:
        assert old.status_file.read_bytes() == damage


def test_public_lock_busy_retries_without_restarting_proxy(tmp_path, monkeypatch):
    pair = tmp_path / 'pair'
    pair.mkdir()
    rt = ProxyRuntime(pair)
    root = rt.public_dir
    monkeypatch.setattr(public_status, '_REFRESH_SECONDS', .1)
    with ProxyOwner(pair, root) as owner, ExitStack() as stack:
        with publisher(pair, root) as blocker:
            assert blocker.installed
            waiting = stack.enter_context(publisher(pair, root))
            assert not waiting.installed
            observe(waiting, owner, pair, SimpleNamespace(connection_status=lambda: (1, True, True)))
            wait_for(lambda: link(rt) == 'ready')
        wait_for(lambda: waiting.installed and link(rt) == 'ready')
        assert json.loads(waiting.pointer.read_bytes())['wt_control_id'] == waiting.control


def test_private_fallback_rejects_stale_or_unrelated_activity(tmp_path):
    pair = tmp_path / 'pair'
    pair.mkdir()
    rt = ProxyRuntime(pair)
    root = rt.public_dir
    with publisher(pair, root) as blocker, ProxyOwner(pair, root) as owner, publisher(pair, root) as pub:
        assert not pub.installed
        observe(pub, owner, pair, SimpleNamespace(connection_status=lambda: (1, True, True)))
        wait_for(lambda: link(rt) == 'ready')
        assert '本机进程快照' in rt.status()['detail']
        assert json.loads(blocker.pointer.read_bytes())['wt_control_id'] == blocker.control
        activity = pair / 'client-activity.json'
        snap = json.loads(activity.read_bytes())
        for change in (dict(pid=0), dict(control_id=str(uuid4())), dict(published_at_ms=1),
                       dict(published_at_ms=10**15), dict(published_at_ms=None), dict(agent_link='unknown')):
            activity.write_text(json.dumps(dict(snap, **change)))
            assert link(rt) is None
        activity.write_bytes(b'\0' * 531)
        assert link(rt) is None


@pytest.mark.parametrize('damage', ['pointer', 'foreign', 'digest', 'custom'])
def test_do_not_take_over_unverified_directory(tmp_path, damage):
    pair = tmp_path / 'pair'
    pair.mkdir()
    root = tmp_path / ('custom' if damage == 'custom' else 'pair-status')
    with publisher(pair, root) as old:
        pass
    old.status_file.write_bytes(b'\0' * 531)
    if damage == 'pointer':
        old.pointer.write_bytes(b'\0')
    if damage == 'digest':
        old.pointer.write_text(json.dumps(dict(old.current, wt_configuration_sha256='b' * 64)))
    if damage == 'foreign':
        prior = dict(schema='guanheng.wt-runtime-status.v1', control_id=old.control,
                     instance_id=old.instance, components={'wtpy_channel': {}})
        old.status_file.write_text(json.dumps(prior))
    original = old.pointer.read_bytes()
    with publisher(pair, root) as pub:
        assert not pub.installed
    assert old.pointer.read_bytes() == original
