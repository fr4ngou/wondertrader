"""wtpy 子进程使用的启动、通道和停机收据。"""
import hashlib
import math
import os
from pathlib import Path
from time import monotonic
from uuid import UUID

from guanheng_market_client.runtime_status import replace_status

from .__main__ import _publish
from .managed_local_process import _json, _read, _sha
from .snapshot_publisher import SnapshotPublisher
from .wtpy_process import RECEIPT_PREFIX


class WtpyControl:
    """子进程在主线程读收据及发布状态，不从行情回调写文件。"""

    def __init__(self, directory, control_id, config_bytes, sha256):
        # 监督器提供的独占控制目录和本代生命周期身份。
        self.directory = Path(directory).resolve(strict=True)
        if self.directory.name != control_id or str(UUID(control_id)) != control_id:
            raise ValueError('wtpy 控制代无效')
        if hashlib.sha256(config_bytes).hexdigest() != _sha(sha256):
            raise ValueError('wtpy 策略配置已变化')
        # 发布只含本代、实际 Python PID 和配置摘要，不含策略账户或凭据。
        self.identity = {'pid': os.getpid(), 'control_id': control_id, 'configuration_sha256': sha256}
        self._snapshot = SnapshotPublisher(self.directory, replace=replace_status, name='channel.json')
        self._published_channel = None

    def channel(self, channel_state):
        if channel_state != self._published_channel:
            value = dict(schema=RECEIPT_PREFIX + '-channel.v1', **self.identity, channel_state=channel_state)
            if self._snapshot.publish(value):
                self._published_channel = channel_state

    def ready(self):
        _publish(self.directory, 'ready.json', dict(schema=RECEIPT_PREFIX + '-ready.v1', **self.identity))

    def stop_deadline(self):
        try:
            value = _json(_read(self.directory/'stop.json', 4096))
        except OSError as exc:
            if isinstance(exc, FileNotFoundError) or getattr(exc, 'winerror', None) in (32, 33):
                return None
            raise
        deadline = value.get('deadline')
        if (set(value) != {'schema', 'control_id', 'deadline'}
                or value['schema'] != RECEIPT_PREFIX + '-stop.v1'
                or value['control_id'] != self.identity['control_id']
                or type(deadline) not in (int, float) or not math.isfinite(deadline)):
            raise ValueError('wtpy 停机收据身份或截止无效')
        return deadline

    def closed(self, stop_deadline):
        if monotonic() >= stop_deadline:
            raise TimeoutError('wtpy 正常停机超过原截止')
        _publish(self.directory, 'closed.json',
                 dict(schema=RECEIPT_PREFIX + '-closed.v1', **self.identity, closed=True))
