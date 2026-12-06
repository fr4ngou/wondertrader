"""覆盖 wtpy 受管状态及停机收据的协议。"""
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from guanheng_wt_runtime.wtpy_control import WtpyControl
from guanheng_wt_runtime.wtpy_process import ManagedWtpyExecution, RECEIPT_PREFIX

CONFIG = b'{}'
DIGEST = hashlib.sha256(CONFIG).hexdigest()


def test_wtpy_control_checks_identity_and_original_stop_deadline(tmp_path):
    control_id = str(uuid4())
    directory = tmp_path / control_id
    directory.mkdir()
    with pytest.raises(ValueError, match='配置已变化'):
        WtpyControl(directory, control_id, b'{"changed": true}', DIGEST)
    control = WtpyControl(directory, control_id, CONFIG, DIGEST)
    control.ready()
    control.channel('waiting')
    control.channel('connected')
    assert json.loads((directory / 'ready.json').read_bytes())['pid'] == os.getpid()
    assert json.loads((directory / 'channel.json').read_bytes())['channel_state'] == 'connected'
    assert control.stop_deadline() is None
    stop = directory / 'stop.json'
    deadline = time.monotonic() + 10
    request = dict(schema=RECEIPT_PREFIX + '-stop.v1', control_id=str(uuid4()), deadline=deadline)
    stop.write_text(json.dumps(request), encoding='ascii')
    with pytest.raises(ValueError, match='停机收据'):
        control.stop_deadline()
    request['control_id'] = control_id
    stop.write_text(json.dumps(request), encoding='ascii')
    assert control.stop_deadline() == deadline
    with pytest.raises(TimeoutError):
        control.closed(time.monotonic())
    assert not (directory / 'closed.json').exists()
    control.closed(deadline)
    assert json.loads((directory / 'closed.json').read_bytes())['closed'] is True


_CHILD = """
from pathlib import Path
import sys
import time

sys.path[:0] = sys.argv[4:6]
from guanheng_wt_runtime.wtpy_control import WtpyControl

control = WtpyControl(Path(sys.argv[1]), sys.argv[2], b'{}', sys.argv[3])
control.ready()
control.channel('connected')
while True:
    deadline = control.stop_deadline()
    if deadline is not None:
        control.closed(deadline)
        break
    time.sleep(.05)
"""


@pytest.mark.skipif(sys.platform != 'win32', reason='requires a Windows Job')
def test_windows_job_waits_for_wtpy_to_close(tmp_path):
    root = Path(__file__).resolve().parents[3]

    class Owner(ManagedWtpyExecution):
        def _command(self):
            return (sys.executable, '-I', '-B', '-c', _CHILD, str(self._directory), self._control_id,
                    DIGEST, str(root / 'apps/wt_runtime'), str(root / 'integrations'))

    config = tmp_path / 'strategy.json'
    config.write_bytes(CONFIG)
    owner = Owner(SimpleNamespace(control_root=tmp_path, pythonw=Path(sys.executable),
                                  strategy_config=config, strategy_sha256=DIGEST, startup_seconds=10,
                                  stop_seconds=5, max_output_bytes=65536))
    try:
        assert owner.start(time.monotonic() + 10)
        deadline = time.monotonic() + 5
        while owner.status().get('channel_state') != 'connected':
            assert time.monotonic() < deadline
            time.sleep(.05)
        assert owner.close(5)
        status = owner.status()
        assert status['state'] == 'closed'
        assert status['forced'] is False
    finally:
        owner.close(5)
