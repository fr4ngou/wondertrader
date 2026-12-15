from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from proxy import paper_config

ROUTE_MODES = ('local_paper', 'qmt_counter')
SWITCH_STATES = ('committed', 'switching', 'failed')
ROUTE_RELATIVE_PATH = Path('.manager') / 'trade_route.json'
LEDGER_DB_BY_MODE = {
    'local_paper': 'trade_paper.sqlite3',
    'qmt_counter': 'trade_qmt.sqlite3',
}
DEFAULT_PAPER_BROKER = dict(paper_config.DEFAULTS)


def route_file(pair_dir: str | Path) -> Path:
    return Path(pair_dir) / ROUTE_RELATIVE_PATH


def is_legacy_paper_only(profile: dict | None) -> bool:
    prof = profile or {}
    account_id = ((prof.get('account_binding') or {}).get('account_id') or '').strip()
    return 'paper_broker' in prof and account_id == 'paper-stock'


def normalize_paper_broker(raw: dict | None) -> dict:
    merged = dict(paper_config.DEFAULTS)
    if isinstance(raw, dict):
        for key in paper_config.DEFAULTS:
            if key not in raw or raw[key] is None:
                continue
            value = raw[key]
            if key == 't0_etfs' and isinstance(value, str):
                value = [item.strip() for item in value.split(',') if item.strip()]
            merged[key] = value
    parsed = paper_config.settings(merged)
    return {
        key: (list(parsed[key]) if isinstance(parsed[key], list) else str(parsed[key]))
        for key in paper_config.DEFAULTS
    }


def read_route(pair_dir: str | Path) -> dict | None:
    path = route_file(pair_dir)
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise ValueError(f'无效的交易路由配置: {path}')
    mode = raw.get('mode')
    if mode not in ROUTE_MODES:
        raise ValueError(f'不支持的交易路由模式: {mode!r}')
    pending_mode = raw.get('pending_mode')
    if pending_mode is not None and pending_mode not in ROUTE_MODES:
        raise ValueError(f'不支持的待确认交易路由模式: {pending_mode!r}')
    switch_state = raw.get('switch_state') or 'committed'
    if switch_state not in SWITCH_STATES:
        raise ValueError(f'不支持的路由切换状态: {switch_state!r}')
    switch_error = str(raw.get('switch_error') or '')
    pending_gen_raw = raw.get('pending_generation')
    if pending_gen_raw is not None and not isinstance(pending_gen_raw, str):
        raise ValueError(f'无效的待确认进程代标识: {pending_gen_raw!r}')
    pending_generation = pending_gen_raw.strip() or None if isinstance(pending_gen_raw, str) else None
    committed_gen_raw = raw.get('committed_generation')
    if committed_gen_raw is not None and not isinstance(committed_gen_raw, str):
        raise ValueError(f'无效的已提交进程代标识: {committed_gen_raw!r}')
    committed_generation = committed_gen_raw.strip() or None if isinstance(committed_gen_raw, str) else None
    paper = normalize_paper_broker(raw.get('paper_broker'))
    raw_epoch = raw.get('route_epoch')
    epoch = raw_epoch if type(raw_epoch) is int and raw_epoch >= 1 else 1
    return {
        'mode': mode,
        'pending_mode': pending_mode,
        'pending_generation': pending_generation,
        'committed_generation': committed_generation,
        'switch_state': switch_state,
        'switch_error': switch_error,
        'paper_broker': paper,
        'route_epoch': epoch,
        'updated_at_ms': raw.get('updated_at_ms'),
    }


def _atomic_write_route(path: Path, payload: dict) -> dict:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2) + '\n'
    with NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, prefix='.route-', suffix='.tmp',
                            delete=False) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    try:
        if os.name != 'nt':
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return payload


def write_route(pair_dir: str | Path, mode: str, paper_broker: dict | None = None,
                *, updated_at_ms: int | None = None) -> dict:
    if mode not in ROUTE_MODES:
        raise ValueError(f'不支持的交易路由模式: {mode!r}')
    path = route_file(pair_dir)
    # 若路由文件已存在但损坏，显式抛错，绝不静默将 route_epoch 重置回 1。
    existing = read_route(pair_dir) if path.is_file() else None
    if paper_broker is None and existing is not None:
        paper_broker = existing['paper_broker']
    if existing is None:
        epoch = 1
    elif (existing['mode'] != mode
          or existing.get('switch_state', 'committed') != 'committed'
          or existing.get('pending_mode') is not None):
        epoch = int(existing.get('route_epoch', 1)) + 1
    else:
        epoch = int(existing.get('route_epoch', 1))
    normalized_paper = normalize_paper_broker(paper_broker)
    payload = {
        'mode': mode,
        'pending_mode': None,
        'pending_generation': None,
        'committed_generation': None,
        'switch_state': 'committed',
        'switch_error': '',
        'paper_broker': normalized_paper,
        'route_epoch': epoch,
        'updated_at_ms': updated_at_ms,
    }
    return _atomic_write_route(path, payload)


def begin_switch(pair_dir: str | Path, target_mode: str, paper_broker: dict | None = None,
                 *, pending_generation: str | None = None, updated_at_ms: int | None = None) -> dict:
    """Record a two-phase switch attempt bound to a single pending Proxy generation."""
    if target_mode not in ROUTE_MODES:
        raise ValueError(f'不支持的交易路由模式: {target_mode!r}')
    if not isinstance(pending_generation, str) or not pending_generation.strip():
        raise ValueError('切换路由必须绑定待确认进程代标识')
    path = route_file(pair_dir)
    existing = read_route(pair_dir) if path.is_file() else None
    committed_mode = existing['mode'] if existing is not None else 'local_paper'
    prev_epoch = int(existing.get('route_epoch', 1)) if existing is not None else 1
    # 每次跨路由切换尝试（含最终失败的尝试）均单调递增 route_epoch，隔离任何曾短暂拉起的未确认进程代；
    # route_epoch 为单调安全代次而非成功切换计数。
    if existing is not None and (
        committed_mode != target_mode
        or existing.get('switch_state', 'committed') != 'committed'
        or existing.get('pending_mode') is not None
    ):
        epoch = prev_epoch + 1
    else:
        epoch = prev_epoch
    seed_paper = paper_broker if paper_broker is not None else (existing['paper_broker'] if existing is not None else None)
    payload = {
        'mode': committed_mode,
        'pending_mode': target_mode,
        'pending_generation': pending_generation.strip(),
        'committed_generation': existing.get('committed_generation') if existing is not None else None,
        'switch_state': 'switching',
        'switch_error': '',
        'paper_broker': normalize_paper_broker(seed_paper),
        'route_epoch': epoch,
        'updated_at_ms': updated_at_ms,
    }
    return _atomic_write_route(path, payload)


def commit_switch(pair_dir: str | Path, *, updated_at_ms: int | None = None) -> dict:
    """Promote the pending route to committed once the restarted Proxy confirms ready."""
    path = route_file(pair_dir)
    existing = read_route(pair_dir)
    if existing is None:
        raise ValueError(f'未找到待提交的交易路由配置: {path}')
    final_mode = existing.get('pending_mode') or existing['mode']
    payload = {
        'mode': final_mode,
        'pending_mode': None,
        'pending_generation': None,
        'committed_generation': existing.get('pending_generation'),
        'switch_state': 'committed',
        'switch_error': '',
        'paper_broker': existing['paper_broker'],
        'route_epoch': int(existing.get('route_epoch', 1)),
        'updated_at_ms': updated_at_ms if updated_at_ms is not None else existing.get('updated_at_ms'),
    }
    return _atomic_write_route(path, payload)


def fail_switch(pair_dir: str | Path, error: str = '', *, updated_at_ms: int | None = None) -> dict:
    """Mark a failed switch without promoting pending_mode, blocking accidental restarts."""
    path = route_file(pair_dir)
    existing = read_route(pair_dir)
    if existing is None:
        raise ValueError(f'未找到待标记的交易路由配置: {path}')
    payload = {
        'mode': existing['mode'],
        'pending_mode': existing.get('pending_mode'),
        'pending_generation': None,
        'committed_generation': existing.get('committed_generation'),
        'switch_state': 'failed',
        'switch_error': str(error or ''),
        'paper_broker': existing['paper_broker'],
        'route_epoch': int(existing.get('route_epoch', 1)),
        'updated_at_ms': updated_at_ms if updated_at_ms is not None else existing.get('updated_at_ms'),
    }
    return _atomic_write_route(path, payload)


def update_paper_broker(pair_dir: str | Path, paper_broker: dict | None,
                        *, updated_at_ms: int | None = None) -> dict:
    """Update only paper_broker settings while preserving mode, transition state, and route_epoch."""
    path = route_file(pair_dir)
    existing = read_route(pair_dir) if path.is_file() else None
    mode = existing['mode'] if existing is not None else 'local_paper'
    pending_mode = existing.get('pending_mode') if existing is not None else None
    pending_generation = existing.get('pending_generation') if existing is not None else None
    committed_generation = existing.get('committed_generation') if existing is not None else None
    switch_state = existing.get('switch_state', 'committed') if existing is not None else 'committed'
    switch_error = existing.get('switch_error', '') if existing is not None else ''
    epoch = int(existing['route_epoch']) if existing is not None else 1
    payload = {
        'mode': mode,
        'pending_mode': pending_mode,
        'pending_generation': pending_generation,
        'committed_generation': committed_generation,
        'switch_state': switch_state,
        'switch_error': switch_error,
        'paper_broker': normalize_paper_broker(paper_broker),
        'route_epoch': epoch,
        'updated_at_ms': updated_at_ms,
    }
    return _atomic_write_route(path, payload)


def ledger_db_path(pair_dir: str | Path, profile: dict | None,
                   route: dict | None = None, *, active_generation: str | None = None) -> tuple[Path, str, bool]:
    """Return ``(db_path, effective_mode, route_managed)``."""
    pair = Path(pair_dir)
    if is_legacy_paper_only(profile):
        return pair / 'trade.sqlite3', 'local_paper', False
    resolved = route if route is not None else read_route(pair)
    if resolved is None:
        mode = 'local_paper' if 'paper_broker' in (profile or {}) else 'qmt_counter'
        return pair / 'trade.sqlite3', mode, False
    if (resolved.get('switch_state') == 'switching'
            and resolved.get('pending_mode') in ROUTE_MODES
            and active_generation
            and resolved.get('pending_generation') == active_generation):
        mode = resolved['pending_mode']
    else:
        mode = resolved['mode']
    return pair / LEDGER_DB_BY_MODE[mode], mode, True


def paper_ledger_path(pair_dir: str | Path, profile: dict | None = None) -> Path:
    pair = Path(pair_dir)
    if is_legacy_paper_only(profile):
        return pair / 'trade.sqlite3'
    if route_file(pair).is_file():
        return pair / LEDGER_DB_BY_MODE['local_paper']
    return pair / 'trade.sqlite3'


class PaperRouteChannelGuard:
    """Block SHM trade/account operations while passing market/history/calendar ops."""

    def __init__(self, inner):
        self._inner = inner

    def call(self, op: str, args=None, deadline: float | None = None):
        if op in paper_config.TRADE_OPS:
            raise RuntimeError(f'local_paper 路由已拦截柜台交易接口调用: {op}')
        return self._inner.call(op, args, deadline)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)
