"""Loopback IPC server and WT config builders for Guanheng-managed `wtgo` subprocesses."""
from __future__ import annotations

import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import socketserver
from threading import Event, Lock, Thread
from typing import Callable

MAX_LINE_BYTES = 1024 * 1024
UNAUTH_READ_TIMEOUT = 3.0


class ConfigCaptureEngine:
    """Duck-typed shim passed to `configure_backtest` to capture WT config without loading `wtpy`."""

    def __init__(self, *, common_dir: Path | None = None):
        self.common_dir = common_dir
        self.config_data: dict | None = None
        self.config_file: Path | None = None
        self.stime: int | None = None
        self.etime: int | None = None

    def init(self, common_dir: str, cfg_file: str) -> None:
        self.common_dir = Path(common_dir).resolve()
        self.config_file = Path(cfg_file).resolve()
        raw = self.config_file.read_text(encoding='utf-8')
        if self.config_file.suffix.lower() in ('.yaml', '.yml'):
            import yaml

            self.config_data = yaml.safe_load(raw) or {}
        else:
            self.config_data = json.loads(raw)

    def init_with_config(self, common_dir: str, data: dict) -> None:
        self.common_dir = Path(common_dir).resolve()
        self.config_data = json.loads(json.dumps(data))

    def configBacktest(self, stime: int, etime: int) -> None:
        self.stime = int(stime)
        self.etime = int(etime)


def _abs_path(value: str, base_dir: Path, *, trailing_sep: bool = False) -> str:
    p = Path(value)
    resolved = p.resolve() if p.is_absolute() else (base_dir / p).resolve()
    text = str(resolved)
    if trailing_sep and not text.endswith(os.sep):
        text += os.sep
    return text


def build_wtgo_bt_config(
    raw_config: dict,
    base_dir: Path,
    *,
    engine_kind: str,
    stime: int | None = None,
    etime: int | None = None,
    enable_tick: bool = False,
) -> dict:
    """Normalize a WT backtest YAML/JSON config into an absolute-path JSON config for `WtBtPorter`."""
    doc = json.loads(json.dumps(raw_config or {}))
    # Avoid factory mockers conflicting with init_cta_mocker / init_hft_mocker.
    doc.pop('cta', None)
    doc.pop('hft', None)
    doc.pop('sel', None)
    env = dict(doc.get('env') or {})
    env['mocker'] = engine_kind
    doc['env'] = env

    replayer = dict(doc.get('replayer') or {})
    basefiles = dict(replayer.get('basefiles') or {})
    for key, val in list(basefiles.items()):
        if isinstance(val, str) and val.strip():
            basefiles[key] = _abs_path(val, base_dir)
    if basefiles:
        replayer['basefiles'] = basefiles

    if isinstance(replayer.get('fees'), str) and replayer['fees'].strip():
        replayer['fees'] = _abs_path(replayer['fees'], base_dir)
    if isinstance(replayer.get('adjfactor'), str) and replayer['adjfactor'].strip():
        replayer['adjfactor'] = _abs_path(replayer['adjfactor'], base_dir)
    if isinstance(replayer.get('path'), str) and replayer['path'].strip():
        replayer['path'] = _abs_path(replayer['path'], base_dir, trailing_sep=True)
    if isinstance(replayer.get('store'), dict) and isinstance(replayer['store'].get('path'), str):
        store = dict(replayer['store'])
        store['path'] = _abs_path(store['path'], base_dir, trailing_sep=True)
        replayer['store'] = store

    if stime is not None:
        replayer['stime'] = int(stime)
    if etime is not None:
        replayer['etime'] = int(etime)
    replayer['tick'] = bool(enable_tick or engine_kind == 'hft' or replayer.get('tick', False))
    doc['replayer'] = replayer
    return doc


class GoMemberAllocationStub:
    """Minimal member readiness stub registered with `AllocationBatchCoordinator`."""

    def __init__(self, expected_code: str | None = None) -> None:
        self.main_bars_ready = False
        self.expected_code = expected_code


class GoRemoteTraderChannel:
    """Tracks TraderQmtProxy state/drain reported by the `wtgo gh-online` child process."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._state = 0
        self._drained = False
        self._drain_event = Event()

    def update_state(self, val: int) -> None:
        with self._lock:
            self._state = int(val)

    def mark_drained(self, ok: bool) -> None:
        with self._lock:
            self._drained = bool(ok)
            self._drain_event.set()

    def state(self) -> int:
        with self._lock:
            return self._state

    def drain(self, timeout: float = 5.0) -> bool:
        self._drain_event.wait(timeout=timeout)
        with self._lock:
            return self._drained


class _ReusableThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class GoOnlineIPCServer:
    """Authenticated loopback TCP JSON-lines IPC bridge between `OnlineRunner` and `wtgo gh-online`."""

    def __init__(
        self,
        *,
        on_event: Callable[[str, str], None],
        allow_write: Callable[[], bool],
        coordinators: dict[str, object] | None = None,
        on_before_run: Callable[[int], None] | None = None,
        on_trader_state: Callable[[int], None] | None = None,
        on_evaluated: Callable[[], None] | None = None,
    ) -> None:
        self.token = secrets.token_hex(32)
        self._on_event = on_event
        self._allow_write = allow_write
        self._on_before_run = on_before_run
        self._on_trader_state = on_trader_state
        self._on_evaluated = on_evaluated
        self._coordinators = dict(coordinators or {})
        self._member_stubs: dict[str, GoMemberAllocationStub] = {}
        self._conn_lock = Lock()
        self._client_bound = False
        self._active_conn: socket.socket | None = None
        self._pending_conns: set[socket.socket] = set()
        self._closing = False
        self._before_run_attempted = False
        self.last_error: str | None = None
        self._server = _ReusableThreadingTCPServer(('127.0.0.1', 0), self._make_handler())
        host, port = self._server.server_address
        self.addr = f'{host}:{port}'
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def register_member_stub(
        self,
        member_id: str,
        stub: GoMemberAllocationStub,
        *,
        expected_code: str | None = None,
    ) -> None:
        if expected_code is not None:
            stub.expected_code = expected_code
        self._member_stubs[member_id] = stub

    def _dispatch(self, req: dict) -> dict:
        token = req.get('token')
        if not isinstance(token, str) or not hmac.compare_digest(token, self.token):
            return {'ok': False, 'error': 'unauthorized'}

        op = req.get('op')
        try:
            if op == 'event':
                evt = str(req.get('event') or '')
                detail = str(req.get('detail') or '')
                if evt == 'error' and detail:
                    self.last_error = detail
                self._on_event(evt, detail)
                return {'ok': True}

            if op == 'before_run':
                with self._conn_lock:
                    if self._before_run_attempted:
                        return {'ok': False, 'error': 'before_run already attempted'}
                    self._before_run_attempted = True
                trader_state = int(req.get('trader_state') or 0)
                if self._on_before_run is not None:
                    self._on_before_run(trader_state)
                return {'ok': True}

            if op == 'allow_write':
                if 'trader_state' in req and req['trader_state'] is not None and self._on_trader_state is not None:
                    self._on_trader_state(int(req['trader_state']))
                return {'ok': True, 'allow': bool(self._allow_write())}

            if op == 'alloc_ready':
                member_id = str(req.get('member_id') or '')
                stub = self._member_stubs.get(member_id)
                if stub is None:
                    return {'ok': False, 'error': f'unknown allocation member {member_id}'}
                stub.main_bars_ready = True
                return {'ok': True}

            if op == 'alloc_position':
                member_id = str(req.get('member_id') or '')
                coord = self._coordinators.get(member_id)
                if coord is None:
                    return {'ok': False, 'error': f'unknown allocation member {member_id}'}
                req_code = str(req.get('code') or '').strip()
                stub = self._member_stubs.get(member_id)
                expected_code = getattr(stub, 'expected_code', None) if stub is not None else None
                if req_code and expected_code:
                    def _strip_symbol(code: str) -> str:
                        return code[:-1] if code and code[-1] in ('+', '-') else code

                    if _strip_symbol(req_code) != _strip_symbol(str(expected_code).strip()):
                        return {'ok': False, 'error': f'allocation symbol mismatch: {req_code} != {expected_code}'}
                shares = coord.member_total_shares(member_id)
                return {'ok': True, 'shares': float(shares)}

            if op == 'alloc_report_turn':
                member_id = str(req.get('member_id') or '')
                coord = self._coordinators.get(member_id)
                if coord is None:
                    return {'ok': False, 'error': f'unknown allocation member {member_id}'}
                stub = self._member_stubs.get(member_id)
                if stub is not None and 'main_bars_ready' in req:
                    stub.main_bars_ready = bool(req['main_bars_ready'])
                raw_target = req.get('target_shares')
                target = int(raw_target) if raw_target is not None else None
                bar_label = req.get('bar_label')
                label_int = int(bar_label) if bar_label is not None and int(bar_label) > 0 else None
                coord.report_turn(
                    member_id=member_id,
                    trading_day=int(req.get('trading_day') or 0),
                    wt_time=int(req.get('wt_time') or 0),
                    bar_label=label_int,
                    price=float(req['price']) if req.get('price') is not None else None,
                    target_shares=target,
                )
                if self._on_evaluated is not None:
                    self._on_evaluated()
                return {'ok': True}

            if op == 'alloc_report_skipped':
                member_id = str(req.get('member_id') or '')
                coord = self._coordinators.get(member_id)
                if coord is None:
                    return {'ok': False, 'error': f'unknown allocation member {member_id}'}
                bar_label = req.get('bar_label')
                label_int = int(bar_label) if bar_label is not None and int(bar_label) > 0 else None
                coord.report_skipped(
                    member_id,
                    int(req.get('trading_day') or 0),
                    int(req.get('wt_time') or 0),
                    label_int,
                )
                return {'ok': True}

            return {'ok': False, 'error': f'unknown op {op!r}'}
        except Exception as exc:
            return {'ok': False, 'error': str(exc)}

    def has_active_client(self) -> bool:
        with self._conn_lock:
            return not self._closing and self._active_conn is not None

    def _make_handler(self):
        parent = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                with parent._conn_lock:
                    if parent._closing or parent._client_bound:
                        rejected = True
                    else:
                        parent._pending_conns.add(self.connection)
                        rejected = False
                if rejected:
                    try:
                        err_payload = (
                            json.dumps({'ok': False, 'error': 'ipc server already bound or closing'}, ensure_ascii=False)
                            + '\n'
                        ).encode('utf-8')
                        self.wfile.write(err_payload)
                        self.wfile.flush()
                    except OSError:
                        pass
                    return
                authenticated = False
                try:
                    try:
                        self.connection.settimeout(UNAUTH_READ_TIMEOUT)
                    except OSError:
                        return
                    while True:
                        try:
                            line = self.rfile.readline(MAX_LINE_BYTES + 1)
                        except OSError:
                            break
                        if not line:
                            break
                        if len(line) > MAX_LINE_BYTES or (not line.endswith(b'\n') and len(line) >= MAX_LINE_BYTES):
                            parent.last_error = 'ipc request exceeds max line size'
                            try:
                                err_payload = (
                                    json.dumps({'ok': False, 'error': 'request exceeds max line size'}, ensure_ascii=False)
                                    + '\n'
                                ).encode('utf-8')
                                self.wfile.write(err_payload)
                                self.wfile.flush()
                            except OSError:
                                pass
                            break
                        should_break = False
                        try:
                            req = json.loads(line.decode('utf-8'))
                        except Exception as exc:
                            resp = {'ok': False, 'error': f'invalid request: {exc}'}
                            if not authenticated:
                                should_break = True
                        else:
                            if not isinstance(req, dict):
                                resp = {'ok': False, 'error': 'request must be json object'}
                                if not authenticated:
                                    should_break = True
                            elif not authenticated:
                                token = req.get('token')
                                if not isinstance(token, str) or not hmac.compare_digest(token, parent.token):
                                    resp = {'ok': False, 'error': 'unauthorized'}
                                    should_break = True
                                else:
                                    with parent._conn_lock:
                                        if parent._closing or parent._client_bound:
                                            bind_failed = True
                                        else:
                                            parent._client_bound = True
                                            parent._active_conn = self.connection
                                            parent._pending_conns.discard(self.connection)
                                            bind_failed = False
                                    if bind_failed:
                                        resp = {'ok': False, 'error': 'another client already bound'}
                                        should_break = True
                                    else:
                                        authenticated = True
                                        try:
                                            self.connection.settimeout(None)
                                        except OSError:
                                            break
                                        resp = parent._dispatch(req)
                            else:
                                resp = parent._dispatch(req)
                        payload = (json.dumps(resp, ensure_ascii=False) + '\n').encode('utf-8')
                        try:
                            self.wfile.write(payload)
                            self.wfile.flush()
                        except OSError:
                            break
                        if should_break:
                            break
                finally:
                    with parent._conn_lock:
                        parent._pending_conns.discard(self.connection)
                        if parent._active_conn is self.connection:
                            parent._active_conn = None

        return Handler

    def close(self) -> None:
        with self._conn_lock:
            self._closing = True
            conns: list[socket.socket] = []
            if self._active_conn is not None:
                conns.append(self._active_conn)
                self._active_conn = None
            if self._pending_conns:
                conns.extend(self._pending_conns)
                self._pending_conns.clear()
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        try:
            self._server.shutdown()
        except Exception:
            pass
        try:
            self._server.server_close()
        except Exception:
            pass
        self._thread.join(timeout=2.0)


def write_wtgo_online_holidays(calendar: dict, out_path: Path) -> Path:
    """Write WT holiday JSON compatible with `WtPorter` from Guanheng's exchange calendar."""
    from datetime import datetime, timedelta, timezone
    import sys

    if datetime.now().astimezone().utcoffset() != timedelta(hours=8):
        raise ValueError('在线 WT 进程需要使用北京时间 UTC+8')

    qmt_adapters_dir = str((Path(__file__).resolve().parents[2] / 'src/QmtAdapters').resolve())
    if qmt_adapters_dir not in sys.path:
        sys.path.insert(0, qmt_adapters_dir)
    from proxy.exchange_calendar import calendar_version

    if calendar.get('version') != calendar_version(calendar):
        raise ValueError('交易日历版本不符')

    shanghai = timezone(timedelta(hours=8))
    coverage = calendar['calendar_coverage']
    first = max(coverage[k][0] for k in ('SH', 'SZ'))
    last = min(coverage[k][1] for k in ('SH', 'SZ'))
    today = int(datetime.now(shanghai).strftime('%Y%m%d'))
    if not first <= today <= last:
        raise ValueError('沪深交易日历未覆盖今天')
    sh, sz = (
        [d for d in calendar['calendar_weekday_closures'][k] if first <= d <= last]
        for k in ('SH', 'SZ')
    )
    if sh != sz:
        raise ValueError('沪深日历不一致')
    out_path.write_text(json.dumps({'CHINA': list(map(str, sh))}), encoding='ascii')
    return out_path
