"""Reversible cleanup of completed, Web-owned runs. No paths supplied by the browser."""
import csv
import os
from pathlib import Path
import re
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from . import wtpy_native_results as native
from .job_publication import JOINT_CTA_STRATEGY, OWNER, RUNNING, atomic, now, read, result_files, successful_exit
from .run_admission import problem


class Move(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['archive', 'restore']
    run_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    receipt_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    revision: str = Field(pattern=r'^[a-f0-9]{32}$')


def _record(path):
    if path.resolve() != path or path.is_symlink():
        raise ValueError('Non-local task evidence')
    return read(path)


def _inspect(root, directory):
    """The directory location commits the operation, even after an interrupted request."""
    request = _record(directory/'request.json')
    receipt = _record(directory/'finished.json')
    if not request or not receipt or receipt.get('state') != 'completed' or not receipt.get('files'):
        return None
    relative = Path(receipt['relative'])
    if (relative.is_absolute() or relative.drive or len(relative.parts) != 2
            or relative.as_posix() != receipt['relative']
            or not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.+-]{0,63}', relative.parent.name)
            or not native.RUN_NAME.fullmatch(relative.name)
            or _record(directory/'output.json') != {'relative': receipt['relative']}
            or not successful_exit(_record(directory/'engine_exit.json'))):
        raise ValueError('Not a managed run')
    live, stored = root/relative, directory/'shelved'/relative
    if live.resolve() != live or stored.resolve() != stored:
        raise ValueError('Non-local run')
    archived = stored.is_dir()
    source, destination = (stored, live) if archived else (live, stored)
    owner = {'relative': relative.as_posix(), 'key': directory.name}
    if (not source.is_dir() or os.path.lexists(source/RUNNING)
            or _record(source/OWNER) != owner or result_files(source) != receipt['files']):
        raise ValueError('Original evidence is inconsistent')
    run_id = native.identity(root, live)
    marker = _record(directory/'shelf.json') or {}
    if (archived or marker) and (
            marker.get('run_id') != run_id or not isinstance(marker.get('archived_at'), str)
            or not re.fullmatch(r'[a-f0-9]{64}', marker.get('receipt_sha256', ''))
            or not re.fullmatch(r'[a-f0-9]{32}', marker.get('revision', ''))):
        raise ValueError('Missing archive identity')
    item = dict(key=directory.name, run_id=run_id, strategy=relative.parent.name,
                archived=archived, started_at=native._started_at(relative.name),
                revision=marker.get('revision', directory.name),
                receipt_sha256=marker.get('receipt_sha256') if archived else None,
                archived_at=marker.get('archived_at') if archived else None)
    if relative.parent.name == JOINT_CTA_STRATEGY:
        snapshot = _record(directory/'settings.json')
        item.update(kind='group', group_id=snapshot['group_id'], group_revision=snapshot['group_revision'],
                    strategy=snapshot['strategy'])
    return item, source, destination


def is_shelved(root, directory):
    try:
        state = _inspect(root, directory)
    except _ERRORS as error:
        raise ValueError('Archived evidence is inconsistent') from error
    return bool(state and state[0]['archived'])


_ERRORS = (OSError, ValueError, TypeError, KeyError, ArithmeticError, csv.Error, IndexError, RuntimeError)


def router(jobs, require_control_write):
    routes = APIRouter()

    @routes.get('/backtest-shelf')
    def listing(response: Response):
        response.headers['Cache-Control'] = 'no-store'
        items, skipped = [], 0
        deadline = monotonic() + 7
        for key in jobs.keys():
            if monotonic() > deadline:
                raise problem(503, 'archive_timeout', '回测目录读取超时，请稍后重试')
            try:
                state = _inspect(jobs.root, jobs.directory(key))
                if state:
                    items.append(state[0])
            except (*_ERRORS, HTTPException):
                skipped += 1
        items.sort(key=lambda row: row['archived_at'] or row['started_at'] or '', reverse=True)
        return dict(items=items, skipped=skipped)

    @routes.post('/backtest-shelf/{key}')
    def move(key: UUID, body: Move, request: Request):
        require_control_write(request)
        directory = jobs.directory(key)
        deadline = monotonic() + 10

        def check():
            if monotonic() > deadline:
                raise problem(503, 'archive_timeout', '核验回测原件超时，未移动文件')

        try:
            state = _inspect(jobs.root, directory)
            if state is None:
                raise ValueError('Missing completed task')
            item, source, destination = state
            if (item['run_id'] != body.run_id or item['archived'] != (body.action == 'restore')
                    or item['revision'] != body.revision or os.path.lexists(destination)
                    or item['archived'] and item['receipt_sha256'] != body.receipt_sha256):
                raise ValueError('Stale selection')
            # Full CSV hashing can take seconds. Never delay a running worker or a cancel request.
            report, _, _ = native.read(source.parent.parent, source, body.run_id, check, summaries=True)
            if report['receipt_sha256'] != body.receipt_sha256:
                raise ValueError('Contents changed')
            with jobs.admission.lock, jobs.lock:
                jobs.admission.require_open()
                check()
                if _inspect(jobs.root, directory) != state or os.path.lexists(destination):
                    raise ValueError('Run changed during verification')
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.parent.resolve() != destination.parent:
                    raise ValueError('Destination changed')
                marker = dict(run_id=body.run_id, receipt_sha256=body.receipt_sha256,
                              archived_at=item['archived_at'] or now(), revision=uuid4().hex)
                atomic(directory/'shelf.json', marker)
                # Only a same-volume rename is allowed. Do not copy, merge or delete files.
                if os.path.lexists(destination):
                    raise ValueError('Occupied destination')
                source.rename(destination)
            return dict(run_id=body.run_id, archived=not item['archived'])
        except _ERRORS:
            raise problem(409, 'archive_conflict', '归属或内容已变化、原位置被占用或文件正被使用，请刷新后重试') from None

    return routes
