"""用户级固定账户排他写锁、持有者身份发布与跨策略组未决命令交接。

设计要点（对应 V2 §3.3(3) 做法 A）：
1. SQLite `lock.sqlite` 仅持有 `BEGIN IMMEDIATE` 未提交长事务做内核级排他锁；
2. 占用者信息独立原子写入 `holder.json`，竞争失败方用 `(pid, process_created)` 校验存活身份；
3. `last-writer.json` 严格遵循「先读旧记录核销 → 完成全账户对账 → 初始化本轮库 → 原子更新新记录」，
   中途失败必须原样保留旧记录；
4. 本地仿真分账启用后在锁目录持久化规范 `ledger.sqlite` 绝对路径，阻止切换回原生 `strict` 或换目录重建空账本。
"""
from __future__ import annotations

import os
from pathlib import Path
import sqlite3

from .process_identity import (
    atomic_write_json,
    canonical_digest,
    current_process_record,
    process_identity,
    read_json,
    utc_now_iso,
)


class AccountBusyError(sqlite3.OperationalError):
    """同一交易账户正被另一个可写策略或可写策略组占用。"""


def user_account_lock_root(override: str | Path | None = None) -> Path:
    configured = override or os.environ.get('GUANHENG_ACCOUNT_LOCK_ROOT')
    if configured:
        return Path(configured).expanduser().resolve()
    if os.name == 'nt':
        base = Path(os.environ.get('LOCALAPPDATA') or (Path.home() / 'AppData/Local'))
        return (base / 'Guanheng/account-locks').resolve()
    base = Path(os.environ.get('XDG_STATE_HOME') or (Path.home() / '.local/state'))
    return (base / 'guanheng/account-locks').resolve()


def canonical_account_key(
    expected: dict,
    *,
    driver: str = 'qmt_proxy',
) -> str:
    source_id = str(expected.get('source_id') or '').strip()
    binding_id = str(expected.get('binding_id') or '').strip()
    route = str(expected.get('active_trade_route') or '').strip()
    if not driver or not source_id or not binding_id or route not in ('local_paper', 'qmt_counter'):
        raise ValueError('缺少有效的交易账户身份用于计算账户排他键')
    ledger_gen = str(expected.get('paper_ledger_generation') or '').strip() if route == 'local_paper' else ''
    if route == 'local_paper' and not ledger_gen:
        raise ValueError('本地仿真账户缺少账本代次 paper_ledger_generation')
    return canonical_digest([1, driver, source_id, binding_id, route, ledger_gen])


def account_lock_dir(expected: dict, *, driver: str = 'qmt_proxy', root: str | Path | None = None) -> Path:
    key = canonical_account_key(expected, driver=driver)
    return user_account_lock_root(root) / key


def describe_active_holder(lock_directory: Path) -> str:
    try:
        holder = read_json(lock_directory / 'holder.json')
    except (OSError, ValueError):
        holder = None
    if isinstance(holder, dict):
        pid = holder.get('pid')
        created = holder.get('process_created')
        if type(pid) is int and pid > 0 and isinstance(created, str) and created:
            try:
                alive = process_identity(pid, expected_created=created) is not None
            except OSError:
                alive = False
            if alive:
                owner_label = holder.get('group_id') or holder.get('strategy_id') or '未知策略'
                run_id = holder.get('run_id') or '未知'
                return f'同一账户仅允许一个可写策略组，当前正由 {owner_label} (run_id={run_id}, pid={pid}) 占用'
    return '同一账户仅允许一个可写策略组，账户当前正被其他可写策略占用'


class AccountWriteLock:
    """持有单账户排他写锁直至进程本地清理完成。"""

    def __init__(
        self,
        expected: dict,
        *,
        run_id: str,
        strategy_id: str,
        group_id: str | None = None,
        driver: str = 'qmt_proxy',
        root: str | Path | None = None,
    ):
        self.expected = dict(expected)
        self.driver = driver
        self.run_id = run_id
        self.strategy_id = strategy_id
        self.group_id = group_id
        self.directory = account_lock_dir(expected, driver=driver, root=root)
        self.lock_db_path = self.directory / 'lock.sqlite'
        self.holder_path = self.directory / 'holder.json'
        self.last_writer_path = self.directory / 'last-writer.json'
        self.allocation_binding_path = self.directory / 'allocation-ledger.json'
        self._conn: sqlite3.Connection | None = None
        self._holder_record: dict | None = None

    @staticmethod
    def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
        code = getattr(exc, 'sqlite_errorcode', None)
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return True
        msg = str(exc).lower()
        return 'locked' in msg or 'busy' in msg

    def acquire(self) -> 'AccountWriteLock':
        if self._conn is not None:
            return self
        self.directory.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.lock_db_path, timeout=0, isolation_level=None)
        try:
            conn.execute('PRAGMA journal_mode=DELETE')
            conn.execute('CREATE TABLE IF NOT EXISTS mutex (id INTEGER PRIMARY KEY CHECK(id=1))')
        except sqlite3.OperationalError as exc:
            conn.close()
            if self._is_busy_error(exc):
                # 另一进程已持有写事务时，DDL/PRAGMA 可能立即触发 SQLITE_BUSY。
                raise AccountBusyError(describe_active_holder(self.directory)) from None
            raise
        try:
            conn.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as exc:
            conn.close()
            if self._is_busy_error(exc):
                raise AccountBusyError(describe_active_holder(self.directory)) from None
            raise
        try:
            proc = current_process_record(self.run_id)
            holder = dict(
                proc,
                strategy_id=self.strategy_id,
                group_id=self.group_id,
                acquired_at=utc_now_iso(),
            )
            atomic_write_json(self.holder_path, holder)
            self._conn = conn
            self._holder_record = holder
            return self
        except BaseException:
            try:
                conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
            conn.close()
            raise

    def _require_held(self) -> None:
        if self._conn is None:
            raise RuntimeError('尚未持有账户排他写锁')

    def read_last_writer(self) -> dict | None:
        self._require_held()
        if not self.last_writer_path.exists():
            return None
        try:
            data = read_json(self.last_writer_path)
        except (OSError, ValueError) as exc:
            raise ValueError('无法读取上一可写运行交接记录 last-writer.json，请人工核实账户') from exc
        if not isinstance(data, dict) or data.get('writer_mode') not in ('strict', 'paper_allocation'):
            raise ValueError('上一可写运行交接记录 last-writer.json 格式损坏，请人工核实账户')
        return data

    def commit_last_writer(
        self,
        *,
        writer_mode: str,
        db_path: Path,
        client_id: str,
        expected: dict | None = None,
    ) -> dict:
        self._require_held()
        if writer_mode not in ('strict', 'paper_allocation'):
            raise ValueError(f'无效的写入模式 {writer_mode}')
        resolved_db = Path(db_path).resolve()
        if not client_id or not isinstance(client_id, str):
            raise ValueError('缺少客户端身份 client_id，无法登记可写交接记录')
        record = dict(
            version=1,
            writer_mode=writer_mode,
            db_path=str(resolved_db),
            client_id=client_id,
            expected=dict(expected or self.expected),
            run_id=self.run_id,
            strategy_id=self.strategy_id,
            group_id=self.group_id,
            updated_at=utc_now_iso(),
        )
        atomic_write_json(self.last_writer_path, record)
        return record

    def verify_allocation_mode(
        self,
        *,
        allocation_enabled: bool,
        state_root: Path,
    ) -> Path | None:
        """核验或绑定本地仿真分账库路径，禁止切换回原生 strict 或换 state_root 重建空分账库。"""
        self._require_held()
        if self.expected.get('active_trade_route') != 'local_paper':
            if allocation_enabled:
                raise ValueError('策略分账仅开放本地仿真路由 local_paper')
            return None

        from runtime_paths import allocation_file, has_allocation

        candidate_ledger = allocation_file(Path(state_root).resolve(), self.expected).resolve()
        recorded = None
        if self.allocation_binding_path.exists():
            try:
                recorded = read_json(self.allocation_binding_path)
            except (OSError, ValueError) as exc:
                raise ValueError('无法读取仿真分账路径登记，请人工核对账本') from exc
            if not isinstance(recorded, dict) or not isinstance(recorded.get('ledger_path'), str):
                raise ValueError('仿真分账路径登记格式无效，请人工核对账本')

        local_exists = has_allocation(Path(state_root).resolve(), self.expected)
        if recorded is not None:
            bound_path = Path(recorded['ledger_path']).resolve()
            if not allocation_enabled:
                raise ValueError('此仿真账户已有分账，不能切回原生可写执行')
            if bound_path != candidate_ledger:
                raise ValueError(
                    f'此仿真账本代次的分账库已绑定在 {bound_path}，当前运行目录指向 {candidate_ledger}，禁止换目录重建新账本'
                )
            if not bound_path.is_file() or not local_exists:
                raise ValueError(f'找不到已登记的原仿真分账账本或账本已损坏 {bound_path}，禁止在空目录重新建账')
            return bound_path

        if local_exists:
            import tempfile

            ephemeral_tmp = (
                not os.environ.get('GUANHENG_ACCOUNT_LOCK_ROOT')
                and candidate_ledger.is_relative_to(Path(tempfile.gettempdir()).resolve())
            )
            if not ephemeral_tmp:
                # 兼容升级前已在当前 state_root 建账的分账库，补齐锁目录路径绑定。
                self.bind_allocation_ledger(candidate_ledger)
            if not allocation_enabled:
                raise ValueError('此仿真账户已有分账，不能切回原生可写执行')
            return candidate_ledger

        return candidate_ledger if allocation_enabled else None

    def bind_allocation_ledger(self, ledger_path: Path) -> None:
        self._require_held()
        resolved = Path(ledger_path).resolve()
        if not resolved.is_file():
            raise ValueError(f'分账账本文件尚未建账落盘: {resolved}')
        atomic_write_json(
            self.allocation_binding_path,
            dict(
                version=1,
                ledger_path=str(resolved),
                expected=dict(self.expected),
                bound_run_id=self.run_id,
                bound_at=utc_now_iso(),
            ),
        )

    def close(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            if self._holder_record is not None and self.holder_path.exists():
                current = read_json(self.holder_path)
                if isinstance(current, dict) and current.get('run_id') == self.run_id and current.get('pid') == self._holder_record.get('pid'):
                    self.holder_path.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
        finally:
            try:
                conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
            conn.close()

    def __enter__(self) -> 'AccountWriteLock':
        return self.acquire()

    def __exit__(self, *_exc) -> None:
        self.close()
