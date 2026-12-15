"""Shared persistent admission gate for strategy starts and new backtests."""
from pathlib import Path
from threading import RLock
from uuid import uuid4

from fastapi import HTTPException

from .job_publication import atomic, now, read


def problem(status, code, message, *, field=None, retryable=None):
    detail = dict(code=code, message=message, request_id=uuid4().hex)
    if field is not None:
        detail['field'] = field
    if retryable is not None:
        detail['retryable'] = retryable
    return HTTPException(status, detail)


class Admission:
    def __init__(self, root):
        self.root = Path(root).resolve() if root else None
        self.lock = RLock()

    def state(self):
        if self.root is None:
            return {}
        try:
            return read(self.root/'drain.json') or {}
        except (OSError, ValueError) as error:
            raise problem(503, 'drain_unverified', '无法核实退出暂停状态') from error

    def require_open(self):
        if self.state().get('active_drain_id') is not None:
            raise problem(409, 'admission_paused', '正在退出检查，暂停接收新策略启动和回测')

    def _update(self, value):
        if self.root is None:
            raise problem(503, 'admission_unconfigured', '未配置退出暂停记录目录')
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            atomic(self.root/'drain.json', value)
        except OSError as error:
            raise problem(503, 'drain_storage_unavailable', '无法保存退出暂停状态') from error

    def set_drain(self, identifier):
        current = self.state()
        active = current.get('active_drain_id')
        if active == identifier:
            return current
        if active is not None:
            raise problem(409, 'drain_conflict', '已有不同的退出编号')
        if identifier in current.get('released_drain_ids', []) or identifier == current.get('released_drain_id'):
            return current
        value = dict(current, active_drain_id=identifier, drain_started_at=now())
        self._update(value)
        return value

    def clear_drain(self, identifier):
        current = self.state()
        active = current.get('active_drain_id')
        released = set(current.get('released_drain_ids', []))
        if current.get('released_drain_id'):
            released.add(current['released_drain_id'])
        if active != identifier:
            if active is None and identifier in released:
                return current
            raise problem(409, 'drain_conflict', '退出编号与当前暂停不一致')
        value = dict(active_drain_id=None, drain_started_at=None, released_drain_ids=sorted(released | {identifier}))
        self._update(value)
        return value
