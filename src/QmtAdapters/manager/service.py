"""Local HTTP API + Guardian + Config Snippet backend for multi-instance QMT Proxy Manager."""
from __future__ import annotations

from contextlib import closing
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse

from proxy import identity, paper_config, paper_ledger, trade_route
from proxy.activity import read_activity
from proxy.collection_profile import collection_profile, collection_symbols
from proxy.manifest import verify_manifest

from . import autostart, collection, configuration, install, network
from .capabilities import MARKET, PERIODS, business_profile, describe_static_capabilities
from .runtime import ENTRY, ProxyRuntime, _lease, _load, _save
from .setup import ADAPTER, BASE_PROFILE, ROOT, Instances, create_pair_with_collector


def _slugify(value: str, fallback: str = 'instance') -> str:
    cleaned = re.sub(r'[^a-zA-Z0-9_-]+', '-', (value or '').strip()).strip('-').lower()
    return cleaned or fallback


def _safe_str(value) -> str:
    return '' if value is None else str(value).strip()


def _component_ready(val) -> bool:
    if isinstance(val, dict):
        return val.get('state') == 'ready'
    return val == 'ready'


def _kill_process_tree(pid: int):
    if not pid:
        return
    if os.name == 'nt':
        subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)], capture_output=True, check=False)
        return
    try:
        os.kill(pid, 9)
    except OSError:
        pass


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


class ManagerController:
    """Multi-instance orchestration, Guardian supervision, and JSON API business logic."""

    MAX_GUARDIAN_FAILURES = 5
    GUARDIAN_RESET_READY_SECONDS = 600.0
    STOP_QF_TIMEOUT_SECONDS = 35.0

    def __init__(self, state_root: str | Path, *, sdk_collector=None,
                 pair_creator=None, quotefactory_runner=None, archive_publisher=None,
                 autostart_folder=None, guardian_interval_sec: float = 2.0):
        self.state_root = Path(state_root).resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.instances = Instances(self.state_root)
        self.instances.migrate_legacy(self.state_root)
        self.sdk_collector = sdk_collector
        self.pair_creator = pair_creator
        self.quotefactory_runner = quotefactory_runner
        self.archive_publisher = archive_publisher
        self.autostart_folder = autostart_folder
        self.guardian_interval_sec = max(0.2, float(guardian_interval_sec))

        self._lock = threading.RLock()
        self._create_lock = threading.RLock()
        self._inst_locks: dict[str, threading.RLock] = {}
        self._runtimes: dict[str, ProxyRuntime] = {}
        self._desired_running: dict[str, bool] = {}
        self._guardian_backoff: dict[str, tuple[int, float]] = {}
        self._guardian_ready_since: dict[str, float] = {}
        self._guardian_paused_logged: set[str] = set()
        self._guardian_events: list[dict] = []
        self._known_handshakes: set[str] = set()
        self._manifest_cache: dict[str, tuple[tuple[int, int, int, int], bool, dict, str]] = {}
        self._qf_procs: dict[str, subprocess.Popen] = {}
        self._qf_handles: dict[str, dict] = {}
        self._guardian_stop = threading.Event()
        self._guardian_thread: threading.Thread | None = None
        self._shutdown_callback = None

        for row in self.instances.list_managed():
            self._reconcile_startup_route_state(row)
            try:
                self._sync_instance_public_files(row)
            except Exception as exc:
                logging.warning('启动同步实例 %s 公开配置文件失败: %s', row['instance_id'], exc)
            try:
                if row['role'] == 'business':
                    cur_route = trade_route.read_route(Path(row['pair']))
                    if cur_route and cur_route.get('switch_state', 'committed') != 'committed':
                        continue
                rt = self._runtime_for_row(row)
                st = rt.status()
                if st.get('state') in ('ready', 'starting', 'unknown'):
                    self._desired_running[row['instance_id']] = True
            except (OSError, ValueError):
                pass

    def _reconcile_startup_route_state(self, row: dict):
        """启动自检收敛遗留的孤立 switching 状态：对应新代已 ready 则补提交，否则停掉并标记为 failed。"""
        if row['role'] != 'business':
            return
        pair_path = Path(row['pair'])
        try:
            cur_route = trade_route.read_route(pair_path)
        except Exception:
            return
        if not cur_route or cur_route.get('switch_state') != 'switching':
            return
        pending_gen = cur_route.get('pending_generation')
        pending_mode = cur_route.get('pending_mode')
        rt = None
        st = {}
        try:
            rt = self._runtime_for_row(row)
            st = rt.status()
        except Exception:
            st = {}
        if (pending_gen
                and st.get('generation') == pending_gen
                and st.get('state') == 'ready'
                and st.get('pid') is not None
                and st.get('active_trade_route') == pending_mode):
            try:
                trade_route.commit_switch(pair_path, updated_at_ms=int(time.time() * 1000))
                self._record_guardian_event(
                    row['instance_id'],
                    row['name'],
                    'route_auto_committed',
                    f'上次切换目标代已就绪，启动自检已自动补提交路由至 {pending_mode}',
                )
                return
            except Exception:
                pass
        if rt is not None and pending_gen:
            try:
                marker = rt.root / f'stop-{pending_gen}'
                marker.touch(exist_ok=True)
                rt.stop()
            except Exception:
                pass
        try:
            trade_route.fail_switch(
                pair_path,
                error='上次切换途中管理器异常退出，请重新确认目标路由',
                updated_at_ms=int(time.time() * 1000),
            )
            self._record_guardian_event(
                row['instance_id'],
                row['name'],
                'route_switch_interrupted',
                f'上次向 {pending_mode or "目标路由"} 切换途中管理器退出且新代未就绪，已暂停并等待重新确认',
            )
        except Exception:
            pass

    def _inst_lock(self, instance_id: str) -> threading.RLock:
        with self._lock:
            lock = self._inst_locks.get(instance_id)
            if lock is None:
                lock = self._inst_locks[instance_id] = threading.RLock()
            return lock

    def set_shutdown_callback(self, callback):
        self._shutdown_callback = callback

    def request_shutdown(self):
        self.stop_guardian()
        if self._shutdown_callback is not None:
            threading.Thread(target=self._shutdown_callback, name='qmt-manager-shutdown', daemon=True).start()

    def _stop_qf_proc(self, proc: subprocess.Popen, work_dir: Path | None):
        if work_dir:
            stop_marker = work_dir / 'quote-factory' / 'quotefactory.stop'
            if stop_marker.parent.is_dir():
                stop_marker.touch(exist_ok=True)
        if proc.poll() is None:
            try:
                proc.wait(timeout=self.STOP_QF_TIMEOUT_SECONDS)
                return
            except subprocess.TimeoutExpired:
                pass
            _kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def close(self):
        self.stop_guardian()
        with self._lock:
            for inst_id, proc in list(self._qf_procs.items()):
                row = self.instances.get_managed(inst_id)
                col_cfg = self.instances.get_collection_config(inst_id) if row else None
                work_dir = Path(col_cfg['work']) if col_cfg and col_cfg.get('work') else None
                self._stop_qf_proc(proc, work_dir)
            self._qf_procs.clear()
            for inst_id, handle in list(self._qf_handles.items()):
                stopper = handle.get('stop')
                if callable(stopper):
                    try:
                        stopper()
                    except Exception:
                        pass
            self._qf_handles.clear()

    def _runtime_for_row(self, row: dict) -> ProxyRuntime:
        pair = row['pair']
        pair_path = Path(pair).resolve()
        cached = self._runtimes.get(row['instance_id'])
        if cached is not None and cached.pair == pair_path:
            return cached
        rt = ProxyRuntime(pair_path)
        self._runtimes[row['instance_id']] = rt
        return rt

    def _require_instance(self, instance_id: str) -> dict:
        row = self.instances.get_managed(instance_id)
        if not row:
            raise ApiError(f'未找到实例: {instance_id}', status=404)
        return row

    # ---- Boot & Guardian ----

    def start_on_boot(self) -> list[dict]:
        started = []
        for row in self.instances.list_managed():
            if not row['start_with_manager']:
                continue
            inst_id = row['instance_id']
            with self._inst_lock(inst_id):
                try:
                    self._desired_running[inst_id] = True
                    rt = self._runtime_for_row(row)
                    st = rt.start()
                    started.append({'instance_id': inst_id, 'status': st})
                except Exception as exc:
                    self._record_guardian_event(inst_id, row['name'], 'boot_start_failed', str(exc))
                    started.append({'instance_id': inst_id, 'error': str(exc)})
        return started

    def start_guardian(self):
        if self._guardian_thread and self._guardian_thread.is_alive():
            return
        self._guardian_stop.clear()
        self._guardian_thread = threading.Thread(
            target=self._guardian_loop, name='qmt-proxy-guardian', daemon=True
        )
        self._guardian_thread.start()

    def stop_guardian(self):
        self._guardian_stop.set()
        if self._guardian_thread and self._guardian_thread.is_alive():
            self._guardian_thread.join(timeout=3)
        self._guardian_thread = None

    def _guardian_loop(self):
        while not self._guardian_stop.wait(self.guardian_interval_sec):
            try:
                self.guardian_tick()
            except Exception:
                logging.exception('Guardian tick failed')

    def _record_guardian_event(self, instance_id: str, name: str, event: str, detail: str = ''):
        entry = {
            'at_ms': int(time.time() * 1000),
            'instance_id': instance_id,
            'name': name,
            'event': event,
            'detail': detail,
        }
        with self._lock:
            self._guardian_events.append(entry)
            if len(self._guardian_events) > 50:
                self._guardian_events = self._guardian_events[-50:]

    def guardian_tick(self, now_monotonic: float | None = None) -> list[dict]:
        """Inspect active desired instances and restart unexpected faults with per-instance locking."""
        actions = []
        now = time.monotonic() if now_monotonic is None else now_monotonic
        for candidate in self.instances.list_managed():
            inst_id = candidate['instance_id']
            lock = self._inst_lock(inst_id)
            if not lock.acquire(blocking=False):
                continue
            try:
                # 加锁后再重新读取当前实例、期望状态和真实运行时状态，避免与人工启停/切路由竞争。
                row = self.instances.get_managed(inst_id)
                if not row or not row['auto_restart_guard'] or not self._desired_running.get(inst_id):
                    self._guardian_ready_since.pop(inst_id, None)
                    continue
                if row['role'] == 'business':
                    try:
                        cur_route = trade_route.read_route(Path(row['pair']))
                        if cur_route and cur_route.get('switch_state', 'committed') != 'committed':
                            self._guardian_ready_since.pop(inst_id, None)
                            continue
                    except Exception:
                        pass
                try:
                    rt = self._runtime_for_row(row)
                    st = rt.status()
                except Exception as exc:
                    self._record_guardian_event(inst_id, row['name'], 'status_error', str(exc))
                    continue
                state = st.get('state')
                if state == 'ready':
                    since = self._guardian_ready_since.setdefault(inst_id, now)
                    if now - since >= self.GUARDIAN_RESET_READY_SECONDS:
                        self._guardian_backoff.pop(inst_id, None)
                        self._guardian_paused_logged.discard(inst_id)
                    continue
                if state == 'starting':
                    continue
                self._guardian_ready_since.pop(inst_id, None)
                if state in ('stopped', 'faulted') and st.get('pid') is None:
                    attempts, next_try = self._guardian_backoff.get(inst_id, (0, 0.0))
                    if attempts >= self.MAX_GUARDIAN_FAILURES:
                        if inst_id not in self._guardian_paused_logged:
                            self._guardian_paused_logged.add(inst_id)
                            self._record_guardian_event(
                                inst_id, row['name'], 'guardian_paused',
                                f'连续 {attempts} 次自动拉起后仍异常退出，已暂停自动重试，请人工排查后启动',
                            )
                        continue
                    if now < next_try:
                        continue
                    new_attempts = attempts + 1
                    backoff = min(30.0, float(2 ** min(attempts, 4)))
                    try:
                        new_st = rt.start()
                        # 即使 start() 当场返回 starting/ready，若随后迅速崩溃，仍累计尝试次数与退避，
                        # 仅当持续稳定处于 ready 超过 GUARDIAN_RESET_READY_SECONDS 时才清零计数。
                        self._guardian_backoff[inst_id] = (new_attempts, now + backoff)
                        if new_st.get('state') == 'ready':
                            self._guardian_ready_since[inst_id] = now
                        else:
                            self._guardian_ready_since.pop(inst_id, None)
                        self._record_guardian_event(
                            inst_id, row['name'], 'auto_restarted',
                            f'检测到进程异常退出（原状态 {state}），守护已自动拉起 PID={new_st.get("pid")}',
                        )
                        actions.append({'instance_id': inst_id, 'action': 'restarted', 'status': new_st})
                    except Exception as exc:
                        self._guardian_backoff[inst_id] = (new_attempts, now + backoff)
                        if new_attempts >= self.MAX_GUARDIAN_FAILURES:
                            self._guardian_paused_logged.add(inst_id)
                            self._record_guardian_event(
                                inst_id, row['name'], 'guardian_paused',
                                f'连续 {new_attempts} 次自动拉起失败（{exc}），已暂停自动重试，请人工排查后启动',
                            )
                        else:
                            self._record_guardian_event(inst_id, row['name'], 'restart_failed', str(exc))
                        actions.append({'instance_id': inst_id, 'action': 'failed', 'error': str(exc)})
            finally:
                lock.release()
        return actions

    # ---- Inspection & Bootstrap ----

    def _inspect_agent(self, row: dict, rt_status: dict) -> dict:
        pair_path = Path(row['pair'])
        qmt_text = (row.get('qmt') or '').strip()
        model_name = (row.get('model') or '').strip()
        qmt_path = Path(qmt_text).resolve() if qmt_text else None

        step1_ok = bool(qmt_path and qmt_path.is_dir())
        model_file = None
        step2_ok = False
        if step1_ok and model_name:
            try:
                model_file = install.model_path(qmt_path, model_name)
                step2_ok = model_file.is_file()
            except (OSError, ValueError):
                model_file = None

        step3_ok = False
        agent_script = pair_path / 'strategy.py'
        if step2_ok and model_file is not None and agent_script.is_file():
            try:
                expected_digest = install.digest(agent_script.read_bytes())
                current_digest = install.digest(install._existing(model_file))
                step3_ok = bool(expected_digest and current_digest == expected_digest)
            except (OSError, ValueError):
                step3_ok = False

        link_ready = _component_ready((rt_status.get('components') or {}).get('qmt_agent_link'))
        handshake_ms = None
        if (pair_path / 'proxy.json').is_file():
            try:
                route_id = _load(pair_path / 'proxy.json').get('source_id')
                if route_id:
                    if link_ready and route_id not in self._known_handshakes:
                        handshake_ms = self.instances.first_handshake(route_id, int(time.time() * 1000))
                        self._known_handshakes.add(route_id)
                    else:
                        handshake_ms = self.instances.first_handshake(route_id)
                        if handshake_ms is not None:
                            self._known_handshakes.add(route_id)
            except (OSError, ValueError):
                pass
        step4_ok = bool(link_ready)
        steps = [
            {'key': 'qmt_dir', 'label': 'QMT 目录就绪', 'ok': step1_ok,
             'detail': str(qmt_path) if step1_ok else '请填写有效 QMT 安装目录'},
            {'key': 'model_compiled', 'label': '模型已编译', 'ok': step2_ok,
             'detail': str(model_file) if model_file else '需在 QMT 模型研究创建并编译模型'},
            {'key': 'script_matched', 'label': '脚本一致', 'ok': step3_ok,
             'detail': '已写入最新配对策略脚本' if step3_ok else '请点击「安装 / 更新 QMT Agent」同步脚本'},
            {'key': 'shm_handshaked', 'label': '共享内存已握手', 'ok': step4_ok,
             'detail': 'SHM 通道已联通' if step4_ok else '请在 QMT 中点击运行模型并启动 Proxy'},
        ]
        return {
            'qmt_dir': qmt_text,
            'model_name': model_name,
            'model_file': str(model_file) if model_file else '',
            'strategy_file': str(agent_script),
            'first_handshake_ms': handshake_ms,
            'steps': steps,
            'all_ready': all(s['ok'] for s in steps),
        }

    def _read_audit_log(self, pair_path: Path, limit: int = 25) -> list[dict]:
        db_path = pair_path / 'client-registry.sqlite3'
        if not db_path.is_file():
            return []
        try:
            with closing(sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='client_audit'").fetchone():
                    return []
                rows = db.execute(
                    'SELECT id, at, actor, action, fp, rights FROM client_audit ORDER BY id DESC LIMIT ?',
                    (int(limit),),
                ).fetchall()
            out = []
            for row_id, at, actor, action, fp, rights_raw in rows:
                rights = json.loads(rights_raw) if rights_raw else {}
                out.append({
                    'id': row_id,
                    'at': at,
                    'actor': actor,
                    'action': action,
                    'fingerprint': fp,
                    'client_id': rights.get('client_id', ''),
                    'bindings': rights.get('bindings', []),
                    'download': bool(rights.get('download')),
                })
            return out
        except sqlite3.Error:
            return []

    def _read_pair_activity(self, pair_path: Path, rt_status: dict) -> dict:
        if rt_status.get('state') != 'ready' or not rt_status.get('pid'):
            return {}
        try:
            snap = read_activity(pair_path) or {}
        except Exception:
            return {}
        if snap.get('pid') != rt_status.get('pid'):
            return {}
        clients_map = snap.get('clients') or {}
        return {
            cid: {
                'streams': info.get('active_streams', 0),
                'last_seen_ms': info.get('last_seen_ms'),
                'last_rpc': info.get('last_rpc', ''),
            }
            for cid, info in clients_map.items()
        }

    def _issued_clients_dir(self, instance_id: str) -> Path:
        return self.state_root / 'issued-clients' / instance_id

    def _find_client_bundle(self, instance_id: str, pair_path: Path, client_id: str) -> dict | None:
        roots = [self._issued_clients_dir(instance_id), pair_path / 'issued-clients']
        for root in roots:
            if not root.is_dir():
                continue
            for child in sorted(root.iterdir()):
                cjson = child / 'client.json'
                cid_file = child / 'client.id'
                if cjson.is_file() and cid_file.is_file() and cid_file.read_text(encoding='utf-8').strip() == client_id:
                    return {
                        'client_json': str(cjson),
                        'cert_file': str(child / 'client.pem'),
                        'key_file': str(child / 'client.key'),
                        'ca_file': str(pair_path / 'ca.pem'),
                    }
        return None

    def _enrich_clients(self, pair_path: Path, rt_status: dict, instance_id: str = '') -> list[dict]:
        clients = identity.list_clients(pair_path)
        activity_map = self._read_pair_activity(pair_path, rt_status)
        enriched = []
        for c in clients:
            cid = c['client_id']
            act = activity_map.get(cid) or {}
            entry = dict(c)
            entry['writes_enabled'] = bool(c.get('writes_enabled', False))
            entry['activity'] = act
            # 列表接口不回传私钥或签名bundle明文路径，避免凭证路径随轮询泄露到渲染态。
            if c.get('local'):
                entry['has_bundle'] = (pair_path / 'client.json').is_file()
            elif instance_id:
                entry['has_bundle'] = self._find_client_bundle(instance_id, pair_path, cid) is not None
            else:
                entry['has_bundle'] = False
            enriched.append(entry)
        return enriched

    def _quotefactory_status(self, inst_id: str, col_cfg: dict | None) -> dict:
        proc = self._qf_procs.get(inst_id)
        if proc is not None and proc.poll() is None:
            return {'state': 'running', 'pid': proc.pid}
        handle = self._qf_handles.get(inst_id)
        if handle is not None:
            is_running = handle.get('is_running')
            if callable(is_running) and is_running():
                return {'state': 'running', 'pid': handle.get('pid')}
        if col_cfg and col_cfg.get('work'):
            status_file = Path(col_cfg['work']) / 'quote-factory' / 'quotefactory.status.json'
            data = _load(status_file)
            pid = data.get('pid')
            if data.get('state') == 'running' and collection.pid_alive(pid):
                return {'state': 'running', 'pid': pid}
        return {'state': 'stopped', 'pid': None}

    def _cached_pair_status(self, pair_path: Path) -> tuple[bool, dict, str]:
        """仅用于界面轮询展示的轻量清单缓存；所有启停与写操作路径必须直接调用无缓存 verify_manifest。"""
        pjson = pair_path / 'pair.json'
        xjson = pair_path / 'proxy.json'
        try:
            ps = pjson.stat()
            xs = xjson.stat()
            sig = (ps.st_mtime_ns, ps.st_size, xs.st_mtime_ns, xs.st_size)
        except OSError as exc:
            return False, {}, str(exc)
        key = str(pair_path)
        cached = self._manifest_cache.get(key)
        if cached and cached[0] == sig:
            return cached[1], cached[2], cached[3]
        try:
            verify_manifest(pair_path)
            proxy_cfg = json.loads(xjson.read_bytes())
            res = (True, proxy_cfg, '')
        except Exception as exc:
            res = (False, {}, str(exc))
        self._manifest_cache[key] = (sig, *res)
        return res

    def _build_instance_payload(self, row: dict) -> dict:
        inst_id = row['instance_id']
        pair_path = Path(row['pair'])
        manifest_ok, proxy_cfg, manifest_error = self._cached_pair_status(pair_path)

        rt_status = {
            'state': 'error', 'pid': None, 'components': {}, 'detail': manifest_error or '配对校验失败',
            'generation': None, 'endpoint': None, 'active_trade_route': None,
        }
        recent_activity = {}
        if manifest_ok:
            try:
                rt = self._runtime_for_row(row)
                rt_status = rt.status()
                recent_activity = self._read_pair_activity(pair_path, rt_status)
            except Exception as exc:
                rt_status['detail'] = str(exc)

        profile = (proxy_cfg.get('channel') or {}).get('profile') or {}
        static_caps = describe_static_capabilities(profile) if proxy_cfg else {'role': row['role']}
        try:
            if manifest_ok:
                net_raw = network.settings(pair_path)
                net_rev = network.revision(net_raw)
                net_cfg = {k: net_raw[k] for k in ('listen', 'server', 'port')}
            else:
                net_cfg, net_rev = {'listen': '127.0.0.1', 'server': 'localhost', 'port': 18443}, ''
        except Exception:
            net_cfg, net_rev = {'listen': '127.0.0.1', 'server': 'localhost', 'port': 18443}, ''

        failures = self._guardian_backoff.get(inst_id, (0, 0.0))[0]
        item = {
            'instance_id': inst_id,
            'name': row['name'],
            'role': row['role'],
            'pair': str(pair_path),
            'qmt': row['qmt'],
            'model': row['model'],
            'sdk': row['sdk'],
            'license': row['license'],
            'start_with_manager': bool(row['start_with_manager']),
            'auto_restart_guard': bool(row['auto_restart_guard']),
            'desired_running': bool(self._desired_running.get(inst_id, False)),
            'guardian_failures': failures,
            'guardian_paused': failures >= self.MAX_GUARDIAN_FAILURES and rt_status.get('state') not in ('ready', 'starting'),
            'manifest_ok': manifest_ok,
            'manifest_error': manifest_error,
            'route_id': proxy_cfg.get('source_id', ''),
            'runtime': rt_status,
            'recent_activity': recent_activity,
            'static_capabilities': static_caps,
            'network': net_cfg,
            'network_revision': net_rev,
            'agent_check': self._inspect_agent(row, rt_status),
            'clients': self._enrich_clients(pair_path, rt_status, inst_id) if manifest_ok else [],
            'client_audit': self._read_audit_log(pair_path) if manifest_ok else [],
        }

        if row['role'] == 'business' and manifest_ok:
            legacy_paper = trade_route.is_legacy_paper_only(profile)
            route_cfg = None if legacy_paper else trade_route.read_route(pair_path)
            if route_cfg is None:
                eff_mode = 'local_paper' if 'paper_broker' in profile else 'qmt_counter'
                paper_seed = profile.get('paper_broker') or trade_route.DEFAULT_PAPER_BROKER
            else:
                eff_mode = route_cfg['mode']
                paper_seed = route_cfg['paper_broker']
            try:
                gen, params = paper_ledger.read_state(pair_path, paper_seed, profile=profile)
            except Exception:
                gen, params = '', trade_route.normalize_paper_broker(paper_seed)
            active_route = rt_status.get('active_trade_route')
            sw_state = route_cfg.get('switch_state', 'committed') if route_cfg else 'committed'
            restart_pending = (
                sw_state == 'committed'
                and rt_status.get('state') in ('ready', 'starting')
                and active_route is not None
                and active_route != eff_mode
            )
            ledger_file = trade_route.ledger_db_path(pair_path, profile, route=route_cfg)[0]
            item['trade_route'] = {
                'mode': eff_mode,
                'pending_mode': route_cfg.get('pending_mode') if route_cfg else None,
                'switch_state': route_cfg.get('switch_state', 'committed') if route_cfg else 'committed',
                'switch_error': route_cfg.get('switch_error', '') if route_cfg else '',
                'active_mode': active_route,
                'restart_pending': restart_pending,
                'route_managed': route_cfg is not None,
                'legacy_paper_only': legacy_paper,
                'paper_broker': trade_route.normalize_paper_broker(paper_seed),
                'ledger_db': str(ledger_file),
                'paper_ledger': {'generation': gen, 'settings': params, 'db': str(trade_route.paper_ledger_path(pair_path, profile))},
            }
        elif row['role'] == 'collection':
            saved_col = self.instances.get_collection_config(inst_id) or {}
            if not saved_col:
                fallback_defs = collection.defaults(ROOT, self.state_root)
                saved_col = {
                    'pair': str(pair_path),
                    'model': row['model'] or 'WT_QMT_COLLECTION',
                    'storage_root': str(fallback_defs['storage_root']),
                    'work': str(fallback_defs['work']),
                    'archive': str(fallback_defs['archive']),
                    'archive_time': collection.DEFAULT_ARCHIVE_TIME,
                    'adapters': str(fallback_defs['adapters']),
                    'data_helper': '',
                    'contracts': '',
                }
            saved_col = collection.normalize_config(saved_col)
            receipts_info = collection.list_archive_receipts(saved_col.get('work', ''), saved_col.get('archive', ''))
            item['collection'] = {
                'config': saved_col,
                'quotefactory': self._quotefactory_status(inst_id, saved_col),
                'archive_receipts': receipts_info['receipts'],
                'latest_capture': receipts_info['latest_capture'],
            }

        return item

    def bootstrap(self) -> dict:
        rows = self.instances.list_managed()
        sources = collection.defaults(ROOT, self.state_root)
        prefs = self.instances.get_preferences()
        prefs['manager_autostart'] = autostart.manager_enabled(self.autostart_folder)
        instances_payload = [self._build_instance_payload(r) for r in rows]
        with self._lock:
            events = list(reversed(self._guardian_events[-20:]))
        return {
            'schema': 'qmt.manager-ui.v1',
            'state_root': str(self.state_root),
            'preferences': prefs,
            'collection_defaults': {key: sources[key] for key in ('contracts', 'data_helper')},
            'guardian': {
                'running': bool(self._guardian_thread and self._guardian_thread.is_alive()),
                'events': events,
            },
            'instances': instances_payload,
        }

    # ---- Isolation & Conflict Checks ----

    def _check_port_available(self, listen: str, port: int, *, exclude_instance_id: str | None = None):
        for other in self.instances.list_managed():
            if other['instance_id'] == exclude_instance_id:
                continue
            try:
                other_net = network.settings(Path(other['pair']))
            except Exception:
                continue
            if int(other_net.get('port', 0)) == port:
                raise ApiError(f'监听端口 {port} 已被托管实例「{other["name"]}」使用，请更换端口')

        # 如果当前就是本实例自己正在运行在相同 listen:port 上，允许保存（重启释放）。
        if exclude_instance_id:
            row = self.instances.get_managed(exclude_instance_id)
            if row:
                try:
                    cur_net = network.settings(Path(row['pair']))
                    cur_rt = self._runtime_for_row(row).status()
                    if (cur_rt.get('pid') is not None
                            and int(cur_net.get('port', 0)) == port
                            and cur_net.get('listen') == listen):
                        return
                except Exception:
                    pass

        family = socket.AF_INET6 if ':' in listen else socket.AF_INET
        if listen in ('', '0.0.0.0'):
            bind_host = '0.0.0.0'
        elif listen == 'localhost':
            bind_host = '127.0.0.1'
        else:
            bind_host = listen
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.bind((bind_host, port))
        except OSError as exc:
            raise ApiError(f'监听端口 {listen}:{port} 已被本机其他进程占用 ({exc.strerror or exc})') from exc
        finally:
            sock.close()

    def _check_agent_target_unique(self, qmt_dir: str, model: str, *, exclude_instance_id: str | None = None):
        qmt_clean = _safe_str(qmt_dir)
        model_clean = _safe_str(model)
        if not qmt_clean or not model_clean:
            return
        norm_qmt = os.path.normcase(str(Path(qmt_clean).resolve()))
        norm_model = model_clean.lower()
        for other in self.instances.list_managed():
            if other['instance_id'] == exclude_instance_id:
                continue
            oq = _safe_str(other.get('qmt'))
            om = _safe_str(other.get('model'))
            if not oq or not om:
                continue
            if os.path.normcase(str(Path(oq).resolve())) == norm_qmt and om.lower() == norm_model:
                raise ApiError(
                    f'QMT 目录 {qmt_clean} 下的模型 {model_clean} 已被实例「{other["name"]}」占用，请更换模型名防止互相覆盖'
                )

    def _check_collection_dirs_unique(self, work_dir: Path, archive_dir: Path, pair_dir: Path,
                                      *, exclude_instance_id: str | None = None):
        targets = (work_dir.resolve(), archive_dir.resolve(), pair_dir.resolve())
        for other in self.instances.list_managed():
            if other['instance_id'] == exclude_instance_id or other['role'] != 'collection':
                continue
            cfg = self.instances.get_collection_config(other['instance_id']) or {}
            other_dirs = [Path(other['pair']).resolve()]
            for key in ('work', 'archive'):
                if cfg.get(key):
                    other_dirs.append(Path(cfg[key]).resolve())
            for a in targets:
                for b in other_dirs:
                    if a == b or a.is_relative_to(b) or b.is_relative_to(a):
                        raise ApiError(
                            f'采集工作区/归档目录 {a} 与实例「{other["name"]}」的目录 {b} 重叠，请为各采集实例设置独立路径'
                        )

    # ---- Instance CRUD & Wizard ----

    def create_instance(self, payload: dict) -> dict:
        with self._create_lock:
            role = _safe_str(payload.get('role'))
            if role not in ('business', 'collection'):
                raise ApiError('请选择实例角色（business 或 collection）')
            name = _safe_str(payload.get('name')) or ('全推采集网关' if role == 'collection' else '业务主通道')
            qmt_dir = _safe_str(payload.get('qmt')) or self.instances.get_preferences().get('default_qmt_dir', '')
            model = _safe_str(payload.get('model')) or ('WT_QMT_COLLECTION' if role == 'collection' else 'WT_QMT_PROXY')
            listen = _safe_str(payload.get('listen')) or '127.0.0.1'
            server = _safe_str(payload.get('server')) or 'localhost'
            try:
                port = int(payload.get('port') or (18444 if role == 'collection' else 18443))
            except (TypeError, ValueError) as exc:
                raise ApiError('端口必须为 1–65535 的整数') from exc
            if not 1 <= port <= 65535:
                raise ApiError('端口必须在 1–65535 之间')

            sdk_python = _safe_str(payload.get('sdk'))
            license_file = _safe_str(payload.get('license'))
            pair_raw = _safe_str(payload.get('pair'))
            slug = _slugify(name, 'collection' if role == 'collection' else 'business')
            created_parent_to_clean = None
            if not pair_raw:
                inst_folder = self.state_root / 'instances' / slug
                idx = 2
                while (inst_folder / 'pair').exists():
                    inst_folder = self.state_root / 'instances' / f'{slug}-{idx}'
                    idx += 1
                pair_path = (inst_folder / 'pair').resolve()
                if not inst_folder.exists():
                    created_parent_to_clean = inst_folder.resolve()
            else:
                pair_path = Path(pair_raw)
                if not pair_path.is_absolute():
                    raise ApiError('配对目录必须使用绝对路径')
                pair_path = pair_path.resolve()
                if pair_path.exists():
                    raise ApiError(f'配对目录已存在，请选择全新的空路径（或通过换绑关联已有配对）: {pair_path}')

            self._check_port_available(listen, port)
            self._check_agent_target_unique(qmt_dir, model)

            base = json.loads(BASE_PROFILE.read_bytes())
            col_norm = None
            if role == 'business':
                account_id = _safe_str(payload.get('account_id'))
                binding_id = _safe_str(payload.get('binding_id'))
                environment = _safe_str(payload.get('environment')) or 'live'
                if not account_id:
                    raise ApiError('业务实例必须填写资金账号')
                try:
                    profile = business_profile(base, account_id, binding_id, environment=environment)
                except ValueError as exc:
                    raise ApiError(str(exc)) from exc
                initial_route = _safe_str(payload.get('initial_route')) or 'local_paper'
                if initial_route not in trade_route.ROUTE_MODES:
                    raise ApiError('初始交易路由必须为 local_paper 或 qmt_counter')
                paper_broker = payload.get('paper_broker')
            else:
                contracts_path = _safe_str(payload.get('contracts'))
                if not contracts_path or not Path(contracts_path).is_file():
                    raise ApiError('全推采集实例需要选择有效的股票与 ETF 合约资料 JSON 文件')
                contracts = collection.read_contracts(Path(contracts_path))
                symbols = collection.stock_scope(contracts)
                if not symbols:
                    raise ApiError('合约资料中未解析到沪深股票或 ETF 标的')
                profile = collection_profile(base, symbols)
                storage_root = _safe_str(payload.get('storage_root')) or str(pair_path.parent / 'storage')
                archive_time = _safe_str(payload.get('archive_time')) or collection.DEFAULT_ARCHIVE_TIME
                adapters = _safe_str(payload.get('adapters')) or str(collection.defaults(ROOT, self.state_root)['adapters'])
                data_helper = _safe_str(payload.get('data_helper'))
                try:
                    col_norm = collection.normalize_config({
                        'pair': str(pair_path),
                        'model': model,
                        'storage_root': storage_root,
                        'archive_time': archive_time,
                        'adapters': adapters,
                        'data_helper': data_helper,
                        'contracts': str(Path(contracts_path).resolve()),
                    })
                except Exception as exc:
                    raise ApiError(str(exc)) from exc
                self._check_collection_dirs_unique(Path(col_norm['work']), Path(col_norm['archive']), pair_path)
                existing_col_file = Path(col_norm['storage_root']) / 'collection.json'
                if existing_col_file.exists():
                    raise ApiError(f'所选存储根目录已存在采集配置文件 {existing_col_file}，请选择全新的空存储目录防止覆盖既有配置')

            owns_parent = False
            if created_parent_to_clean is not None and not created_parent_to_clean.exists():
                created_parent_to_clean.mkdir(parents=True, exist_ok=True)
                owns_parent = True
            else:
                pair_path.parent.mkdir(parents=True, exist_ok=True)

            # 文件系统级原子排他占位，确保同一目标路径下唯一创建者才拥有清理回滚权。
            claim_lock = pair_path.parent / f'.creating-{pair_path.name}.lock'
            owns_claim = False
            owns_pair_dir = False
            try:
                fd = os.open(str(claim_lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                owns_claim = True
            except FileExistsError as exc:
                raise ApiError(f'另一创建请求正在使用配对目录 {pair_path}，请勿重复提交') from exc

            created_instance_id: str | None = None
            created_cfg_file: Path | None = None
            cfg_claim_file: Path | None = None
            owns_cfg_claim = False
            cfg_root_existed = True
            cfg_existed_before = False
            prior_cfg_bytes: bytes | None = None
            try:
                if pair_path.exists():
                    raise ApiError(f'配对目录已存在，请选择全新的空路径（或通过换绑关联已有配对）: {pair_path}')
                owns_pair_dir = True
                create_pair_with_collector(
                    pair_path,
                    qmt_dir=qmt_dir,
                    approved_profile_dict=profile,
                    listen=listen,
                    server_name=server,
                    port=port,
                    sdk_python=sdk_python or None,
                    license_file=license_file or None,
                    sdk_collector=self.sdk_collector,
                    pair_creator=self.pair_creator,
                )
                if role == 'business':
                    trade_route.write_route(pair_path, initial_route, paper_broker=paper_broker, updated_at_ms=int(time.time() * 1000))

                created = self.instances.add_managed(
                    name=name,
                    role=role,
                    pair=pair_path,
                    qmt=qmt_dir,
                    model=model,
                    sdk=sdk_python,
                    license_file=license_file,
                    start_with_manager=bool(payload.get('start_with_manager', True)),
                    auto_restart_guard=bool(payload.get('auto_restart_guard', True)),
                )
                created_instance_id = created['instance_id']
                if col_norm is not None:
                    col_norm['pair'] = str(pair_path)
                    cfg_file = Path(col_norm['storage_root']) / 'collection.json'
                    cfg_root_existed = cfg_file.parent.exists()
                    cfg_file.parent.mkdir(parents=True, exist_ok=True)
                    cfg_claim_file = cfg_file.parent / '.claiming-collection.lock'
                    try:
                        fd_cfg = os.open(str(cfg_claim_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                        os.close(fd_cfg)
                        owns_cfg_claim = True
                    except FileExistsError as exc:
                        raise ApiError(f'另一请求正在写入采集存储目录 {cfg_file.parent}，请勿并发提交') from exc
                    if cfg_file.exists():
                        raise ApiError(f'所选存储根目录已存在采集配置文件 {cfg_file}，请选择全新的空存储目录防止覆盖既有配置')
                    cfg_existed_before = False
                    prior_cfg_bytes = None
                    created_cfg_file = cfg_file
                    _save(cfg_file, col_norm)
                    self.instances.save_collection_config(created_instance_id, col_norm)
                self._sync_instance_public_files(created)
                return self._build_instance_payload(created)
            except Exception as exc:
                if created_instance_id is not None:
                    (self.state_root / f'public-capabilities-{created_instance_id}.json').unlink(missing_ok=True)
                    (self.state_root / f'observer-account-{created_instance_id}.json').unlink(missing_ok=True)
                    try:
                        self.instances.remove_managed(created_instance_id)
                    except Exception:
                        pass
                if created_cfg_file is not None:
                    if prior_cfg_bytes is not None:
                        try:
                            created_cfg_file.write_bytes(prior_cfg_bytes)
                        except Exception:
                            pass
                    elif not cfg_existed_before:
                        created_cfg_file.unlink(missing_ok=True)
                if not cfg_root_existed and cfg_claim_file is not None and cfg_claim_file.parent.is_dir():
                    if owns_cfg_claim:
                        cfg_claim_file.unlink(missing_ok=True)
                        owns_cfg_claim = False
                    try:
                        cfg_claim_file.parent.rmdir()
                    except OSError:
                        pass
                if owns_pair_dir and pair_path.exists():
                    shutil.rmtree(pair_path, ignore_errors=True)
                if owns_parent and created_parent_to_clean is not None and created_parent_to_clean.exists():
                    shutil.rmtree(created_parent_to_clean, ignore_errors=True)
                if isinstance(exc, ApiError):
                    raise
                raise ApiError(str(exc)) from exc
            finally:
                if owns_cfg_claim and cfg_claim_file is not None:
                    cfg_claim_file.unlink(missing_ok=True)
                if owns_claim:
                    claim_lock.unlink(missing_ok=True)

    def update_instance(self, instance_id: str, payload: dict) -> dict:
        with self._create_lock, self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            next_qmt = payload['qmt'] if payload.get('qmt') is not None else row['qmt']
            next_model = payload['model'] if payload.get('model') is not None else row['model']
            self._check_agent_target_unique(next_qmt, next_model, exclude_instance_id=instance_id)
            updated = self.instances.update_managed(
                instance_id,
                name=payload.get('name'),
                qmt=payload.get('qmt'),
                model=payload.get('model'),
                sdk=payload.get('sdk'),
                license=payload.get('license'),
                start_with_manager=payload.get('start_with_manager'),
                auto_restart_guard=payload.get('auto_restart_guard'),
            )
            return self._build_instance_payload(updated)

    def attach_pair(self, instance_id: str, payload: dict) -> dict:
        with self._create_lock, self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            raw_pair = _safe_str(payload.get('pair'))
            if not raw_pair:
                raise ApiError('请输入有效的绝对路径配对目录')
            candidate = Path(raw_pair)
            if not candidate.is_absolute():
                raise ApiError('配对目录必须使用绝对路径')
            new_pair = candidate.resolve()
            try:
                verify_manifest(new_pair)
            except Exception as exc:
                raise ApiError(f'所选配对目录无效: {exc}') from exc
            rt = self._runtime_for_row(row)
            if rt.status().get('state') in ('ready', 'starting', 'unknown'):
                raise ApiError('请先停止当前 Proxy 再切换绑定配对目录')
            proxy_cfg = json.loads((new_pair / 'proxy.json').read_bytes())
            profile = (proxy_cfg.get('channel') or {}).get('profile') or {}
            detected_role = 'collection' if collection_symbols(profile) is not None else 'business'
            if detected_role != row['role']:
                raise ApiError(f'所选配对角色为 {detected_role}，与当前实例角色 {row["role"]} 不匹配')
            next_qmt = payload.get('qmt') if payload.get('qmt') is not None else row['qmt']
            next_model = payload.get('model') if payload.get('model') is not None else row['model']
            self._check_agent_target_unique(next_qmt, next_model, exclude_instance_id=instance_id)
            try:
                updated = self.instances.rebind_managed_pair(instance_id, new_pair, qmt=next_qmt, model=next_model)
            except ValueError as exc:
                raise ApiError(str(exc)) from exc
            if row['role'] == 'business' and not trade_route.is_legacy_paper_only(profile) and not trade_route.route_file(new_pair).is_file():
                trade_route.write_route(new_pair, 'local_paper')
            self._manifest_cache.pop(str(Path(row['pair'])), None)
            self._manifest_cache.pop(str(new_pair), None)
            self._runtimes.pop(instance_id, None)
            warnings = []
            try:
                self._sync_instance_public_files(updated)
            except Exception as exc:
                logging.warning('换绑配对后同步实例 %s 公开配置文件失败: %s', instance_id, exc)
                warnings.append(f'配对已换绑，但同步公开观察配置失败: {exc}')
            payload_out = self._build_instance_payload(updated)
            if warnings:
                payload_out['warnings'] = warnings
                payload_out['sync_warning'] = warnings[0]
            return payload_out

    def delete_instance(self, instance_id: str) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            try:
                rt = self._runtime_for_row(row)
                if rt.status().get('pid') is not None:
                    raise ApiError('请先停止运行中的 Proxy 再移除实例')
            except ApiError:
                raise
            except Exception:
                pass
            if row['role'] == 'collection':
                col_cfg = self.instances.get_collection_config(instance_id)
                if self._quotefactory_status(instance_id, col_cfg).get('state') == 'running':
                    raise ApiError('请先停止运行中的 QuoteFactory 再移除实例')
                self._qf_procs.pop(instance_id, None)
                self._qf_handles.pop(instance_id, None)
            self._desired_running.pop(instance_id, None)
            self._guardian_backoff.pop(instance_id, None)
            self._guardian_ready_since.pop(instance_id, None)
            self._guardian_paused_logged.discard(instance_id)
            self._runtimes.pop(instance_id, None)
            (self.state_root / f'public-capabilities-{instance_id}.json').unlink(missing_ok=True)
            (self.state_root / f'observer-account-{instance_id}.json').unlink(missing_ok=True)
            self.instances.remove_managed(instance_id)
            return {'removed': instance_id}

    # ---- Runtime Control ----

    def start_proxy(self, instance_id: str) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            self._desired_running[instance_id] = True
            self._guardian_backoff.pop(instance_id, None)
            self._guardian_ready_since.pop(instance_id, None)
            self._guardian_paused_logged.discard(instance_id)
            warnings = []
            try:
                self._sync_instance_public_files(row)
            except Exception as exc:
                logging.warning('启动实例 %s 前同步公开配置文件失败: %s', instance_id, exc)
                warnings.append(f'同步公开观察配置失败（不影响 Proxy 启动）: {exc}')
            try:
                st = self._runtime_for_row(row).start()
            except Exception as exc:
                raise ApiError(str(exc)) from exc
            return {
                'runtime': st,
                'instance': self._build_instance_payload(row),
                'warnings': warnings,
                'sync_warning': warnings[0] if warnings else None,
            }

    def stop_proxy(self, instance_id: str, *, wait: bool = True) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            self._desired_running[instance_id] = False
            self._guardian_backoff.pop(instance_id, None)
            self._guardian_ready_since.pop(instance_id, None)
            self._guardian_paused_logged.discard(instance_id)
            rt = self._runtime_for_row(row)
            try:
                st = rt.status()
                if wait and st.get('generation') and st.get('pid') is not None:
                    st = rt.stop_and_wait(st['generation'])
                else:
                    st = rt.stop()
            except Exception as exc:
                raise ApiError(str(exc)) from exc
            return {'runtime': st, 'instance': self._build_instance_payload(row)}

    def restart_proxy(self, instance_id: str) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            self._desired_running[instance_id] = True
            self._guardian_backoff.pop(instance_id, None)
            self._guardian_ready_since.pop(instance_id, None)
            self._guardian_paused_logged.discard(instance_id)
            warnings = []
            try:
                self._sync_instance_public_files(row)
            except Exception as exc:
                logging.warning('重启实例 %s 前同步公开配置文件失败: %s', instance_id, exc)
                warnings.append(f'同步公开观察配置失败（不影响 Proxy 重启）: {exc}')
            try:
                st = self._runtime_for_row(row).restart()
            except Exception as exc:
                raise ApiError(str(exc)) from exc
            return {
                'runtime': st,
                'instance': self._build_instance_payload(row),
                'warnings': warnings,
                'sync_warning': warnings[0] if warnings else None,
            }

    # ---- Trade Route & Paper Ledger ----

    def switch_trade_route(self, instance_id: str, payload: dict) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            if row['role'] != 'business':
                raise ApiError('仅业务通道支持交易路由切换')
            mode = _safe_str(payload.get('mode'))
            paper_broker = payload.get('paper_broker')
            pair_path = Path(row['pair'])
            try:
                result = self._runtime_for_row(row).switch_trade_route(mode, paper_broker=paper_broker)
            except Exception as exc:
                try:
                    cur = trade_route.read_route(pair_path)
                    if cur and cur.get('switch_state', 'committed') != 'committed':
                        self._desired_running[instance_id] = False
                except Exception:
                    pass
                raise ApiError(str(exc)) from exc

            # 一旦 switch_trade_route 返回，说明新路由已在磁盘上 committed（若在线切换则新代已 ready）。
            # 后续派生文件同步或视图刷新异常绝不可再覆盖为失败响应。
            route_doc = result.get('route') or {}
            effective_route = route_doc.get('mode') or mode
            if (result.get('status') or {}).get('pid') is not None:
                self._desired_running[instance_id] = True
                self._guardian_backoff.pop(instance_id, None)
                self._guardian_ready_since.pop(instance_id, None)
                self._guardian_paused_logged.discard(instance_id)

            warnings: list[str] = []
            try:
                self._sync_instance_public_files(row)
            except Exception as exc:
                logging.warning('路由已切换至 %s，但同步实例 %s 公开配置文件失败: %s', effective_route, instance_id, exc)
                warnings.append(f'路由已切换为 {effective_route} 并生效，但同步账户观察配置失败: {exc}')

            try:
                inst_payload = self._build_instance_payload(row)
            except Exception as exc:
                logging.warning('路由已切换至 %s，但构建实例 %s 视图失败: %s', effective_route, instance_id, exc)
                warnings.append(f'路由已切换为 {effective_route} 并生效，但刷新实例状态视图失败: {exc}')
                inst_payload = {
                    'instance_id': instance_id,
                    'role': row['role'],
                    'name': row['name'],
                    'pair': str(pair_path),
                    'runtime': result.get('status') or {},
                    'trade_route': {
                        'mode': effective_route,
                        'pending_mode': route_doc.get('pending_mode'),
                        'switch_state': route_doc.get('switch_state', 'committed'),
                        'switch_error': route_doc.get('switch_error', ''),
                        'active_mode': (result.get('status') or {}).get('active_trade_route') or effective_route,
                        'restart_pending': False,
                        'route_managed': True,
                    },
                }

            return {
                'switch': result,
                'effective_route': effective_route,
                'instance': inst_payload,
                'warnings': warnings,
                'sync_warning': warnings[0] if warnings else None,
            }

    def update_paper_broker(self, instance_id: str, payload: dict) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            if row['role'] != 'business':
                raise ApiError('仅业务通道拥有仿真参数')
            pair_path = Path(row['pair'])
            proxy_cfg = json.loads((pair_path / 'proxy.json').read_bytes())
            profile = (proxy_cfg.get('channel') or {}).get('profile') or {}
            if trade_route.is_legacy_paper_only(profile):
                raise ApiError('旧版纯仿真配对请在重置账本时指定参数')
            try:
                updated = trade_route.update_paper_broker(
                    pair_path, payload, updated_at_ms=int(time.time() * 1000)
                )
            except Exception as exc:
                raise ApiError(str(exc)) from exc
            return {'route': updated, 'instance': self._build_instance_payload(row)}

    def reset_paper_ledger(self, instance_id: str, payload: dict) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            if row['role'] != 'business':
                raise ApiError('仅业务通道拥有仿真账本')
            params = payload.get('paper_broker') or payload.get('parameters') or {}
            expected_gen = payload.get('expected_generation')
            pair_path = Path(row['pair'])
            if expected_gen is None:
                proxy_cfg = json.loads((pair_path / 'proxy.json').read_bytes())
                profile = (proxy_cfg.get('channel') or {}).get('profile') or {}
                expected_gen, _ = paper_ledger.read_state(pair_path, trade_route.DEFAULT_PAPER_BROKER, profile=profile)
            rt = self._runtime_for_row(row)
            try:
                archive = rt.reset_paper_account(params, expected_gen, lambda: self._require_instance(instance_id))
            except Exception as exc:
                raise ApiError(str(exc)) from exc
            return {'archive': str(archive) if archive else None, 'instance': self._build_instance_payload(row)}

    # ---- Collection Actions ----

    def save_collection_settings(self, instance_id: str, payload: dict) -> dict:
        with self._create_lock, self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            if row['role'] != 'collection':
                raise ApiError('仅采集通道支持全推与归档设置')
            current = self.instances.get_collection_config(instance_id) or {}
            merged = dict(current, **payload)
            merged['pair'] = str(Path(row['pair']).resolve())
            if not _safe_str(merged.get('model')):
                merged['model'] = row['model'] or 'WT_QMT_COLLECTION'
            try:
                normalized = collection.normalize_config(merged)
                # Validate paths/archive_time strictly if contracts & data_helper are provided
                if normalized.get('contracts') and normalized.get('data_helper') and normalized.get('adapters'):
                    collection.settings_from_dict(normalized)
            except Exception as exc:
                raise ApiError(str(exc)) from exc
            self._check_collection_dirs_unique(
                Path(normalized['work']), Path(normalized['archive']), Path(row['pair']),
                exclude_instance_id=instance_id,
            )
            if self._quotefactory_status(instance_id, current).get('state') == 'running' and current:
                old_paths = (
                    str(Path(current['work']).resolve()) if current.get('work') else '',
                    str(Path(current['archive']).resolve()) if current.get('archive') else '',
                )
                new_paths = (
                    str(Path(normalized['work']).resolve()),
                    str(Path(normalized['archive']).resolve()),
                )
                if old_paths != new_paths:
                    raise ApiError('请先停止运行中的 QuoteFactory 再修改采集存储目录')

            target_root = Path(normalized.get('storage_root') or Path(normalized['work']).parent).resolve()
            target_cfg = target_root / 'collection.json'
            current_root = (
                Path(current.get('storage_root') or Path(current['work']).parent).resolve()
                if (current.get('storage_root') or current.get('work'))
                else None
            )
            same_root = (
                current_root is not None
                and os.path.normcase(str(current_root)) == os.path.normcase(str(target_root))
            )

            def _ensure_target_cfg_safe():
                if target_cfg.exists() and not same_root:
                    owned_by_pair = False
                    if current_root is None and target_cfg.is_file():
                        try:
                            existing_pair = _safe_str(_load(target_cfg).get('pair'))
                            if existing_pair and (
                                os.path.normcase(str(Path(existing_pair).resolve()))
                                == os.path.normcase(str(Path(row['pair']).resolve()))
                            ):
                                owned_by_pair = True
                        except Exception:
                            owned_by_pair = False
                    if not owned_by_pair:
                        raise ApiError(
                            f'所选存储根目录已存在采集配置文件 {target_cfg}，请选择全新的空存储目录防止覆盖既有配置'
                        )

            _ensure_target_cfg_safe()

            target_root_existed = target_root.exists()
            target_root.mkdir(parents=True, exist_ok=True)
            claim_file = target_root / '.claiming-collection.lock'
            owns_claim = False
            try:
                fd = os.open(str(claim_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                owns_claim = True
            except FileExistsError as exc:
                raise ApiError(f'另一请求正在写入采集存储目录 {target_root}，请勿并发提交') from exc

            saved_ok = False
            try:
                _ensure_target_cfg_safe()
                had_cfg_before = target_cfg.exists()
                prior_cfg_bytes = target_cfg.read_bytes() if target_cfg.is_file() else None
                try:
                    _save(target_cfg, normalized)
                    self.instances.save_collection_config(instance_id, normalized)
                    saved_ok = True
                except Exception as exc:
                    if prior_cfg_bytes is not None:
                        try:
                            target_cfg.write_bytes(prior_cfg_bytes)
                        except Exception:
                            pass
                    elif not had_cfg_before:
                        target_cfg.unlink(missing_ok=True)
                    raise ApiError(f'保存采集设置失败: {exc}') from exc
                return {'collection': normalized, 'instance': self._build_instance_payload(row)}
            finally:
                if owns_claim:
                    claim_file.unlink(missing_ok=True)
                if not saved_ok and not target_root_existed and target_root.is_dir():
                    try:
                        target_root.rmdir()
                    except OSError:
                        pass

    def start_quotefactory(self, instance_id: str) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            if row['role'] != 'collection':
                raise ApiError('仅全推采集实例可以启动 QuoteFactory')
            saved = self.instances.get_collection_config(instance_id)
            if not saved:
                raise ApiError('请先保存采集存储目录、合约资料与原生依赖路径')
            if self._quotefactory_status(instance_id, saved)['state'] == 'running':
                raise ApiError('QuoteFactory 已在运行中，请勿重复启动')
            try:
                cfg = collection.settings_from_dict(saved)
            except Exception as exc:
                raise ApiError(str(exc)) from exc
            self._check_collection_dirs_unique(
                cfg['work'], cfg['archive'], cfg['pair'], exclude_instance_id=instance_id
            )
            cfg['work'].mkdir(parents=True, exist_ok=True)
            # 先确认独占工作区锁空闲再写配置和准备原生目录，避免覆盖正在采集中实例的文件。
            with _lease(cfg['work'] / 'collection.lock') as acquired:
                if not acquired:
                    raise ApiError('该采集工作目录已被另一采集进程锁定')
                try:
                    job = collection.prepare(cfg)
                except Exception as exc:
                    raise ApiError(str(exc)) from exc

            if self.quotefactory_runner is not None:
                handle = self.quotefactory_runner(cfg, job)
                self._qf_handles[instance_id] = handle if isinstance(handle, dict) else {'is_running': lambda: True, 'pid': None}
            else:
                settings_file = Path(saved.get('storage_root') or Path(saved['work']).parent) / 'collection.json'
                _save(settings_file, saved)
                flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
                log_path = cfg['work'] / 'quotefactory-runner.log'
                with open(log_path, 'ab') as log:
                    proc = subprocess.Popen(
                        [sys.executable, '-B', str(ENTRY), 'collection', 'run', '--settings', str(settings_file)],
                        cwd=job, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                        close_fds=True, creationflags=flags, start_new_session=os.name != 'nt',
                    )
                self._qf_procs[instance_id] = proc
            return {'quotefactory': self._quotefactory_status(instance_id, saved), 'instance': self._build_instance_payload(row)}

    def stop_quotefactory(self, instance_id: str) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            if row['role'] != 'collection':
                raise ApiError('仅全推采集实例拥有 QuoteFactory')
            saved = self.instances.get_collection_config(instance_id) or {}
            work_dir = Path(saved['work']) if saved.get('work') else None
            proc = self._qf_procs.pop(instance_id, None)
            if proc is not None:
                self._stop_qf_proc(proc, work_dir)
            elif work_dir:
                stop_marker = work_dir / 'quote-factory' / 'quotefactory.stop'
                if stop_marker.parent.is_dir():
                    stop_marker.touch(exist_ok=True)
            handle = self._qf_handles.pop(instance_id, None)
            if handle and callable(handle.get('stop')):
                handle['stop']()
            return {'quotefactory': self._quotefactory_status(instance_id, saved), 'instance': self._build_instance_payload(row)}

    def retry_archive(self, instance_id: str, payload: dict) -> dict:
        row = self._require_instance(instance_id)
        if row['role'] != 'collection':
            raise ApiError('仅全推采集实例拥有 DSB 归档任务')
        saved = self.instances.get_collection_config(instance_id)
        if not saved:
            raise ApiError('请先配置采集目录与归档参数')
        try:
            cfg = collection.settings_from_dict(saved)
            day = payload.get('day')
            reconcile = bool(payload.get('reconcile', False))
            res = collection.retry_archive(
                cfg,
                day=int(day) if day is not None else None,
                reconcile=reconcile,
                publisher=self.archive_publisher,
            )
        except Exception as exc:
            raise ApiError(str(exc)) from exc
        return {'retry': res, 'instance': self._build_instance_payload(row)}

    # ---- Agent Install / Verify ----

    def install_agent(self, instance_id: str) -> dict:
        row = self._require_instance(instance_id)
        if not row['qmt'] or not row['model']:
            raise ApiError('请先填写本实例的 QMT 安装目录与模型名称')
        self._check_agent_target_unique(row['qmt'], row['model'], exclude_instance_id=instance_id)
        try:
            pair_resolved = Path(row['pair']).resolve()
            qmt_resolved = Path(row['qmt']).resolve()
            target_model = install.model_path(qmt_resolved, row['model'])
            expected = install.digest(install._existing(target_model))
            msg, backup = install.install_agent(pair_resolved, qmt_resolved, row['model'], expected)
        except Exception as exc:
            raise ApiError(str(exc)) from exc
        return {
            'message': msg,
            'installed_to': str(target_model),
            'backup': str(backup) if backup else None,
            'instance': self._build_instance_payload(row),
        }

    # ---- Network & Client Auth & Snippets ----

    def save_network(self, instance_id: str, payload: dict) -> dict:
        with self._create_lock, self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            listen = _safe_str(payload.get('listen'))
            server = _safe_str(payload.get('server'))
            try:
                port = int(payload.get('port'))
            except (TypeError, ValueError) as exc:
                raise ApiError('端口必须为 1–65535 的整数') from exc
            if not 1 <= port <= 65535:
                raise ApiError('端口必须在 1–65535 之间')
            self._check_port_available(listen, port, exclude_instance_id=instance_id)
            expected_rev = payload.get('expected_revision')
            if expected_rev is None or expected_rev == '':
                expected_rev = network.revision(network.settings(Path(row['pair'])))
            else:
                expected_rev = str(expected_rev)
            try:
                network.save_settings(Path(row['pair']), listen, server, port, expected_rev)
                if payload.get('restart'):
                    self._desired_running[instance_id] = True
                    self._runtime_for_row(row).restart()
            except Exception as exc:
                raise ApiError(str(exc)) from exc
            return {'instance': self._build_instance_payload(row)}

    def issue_client(self, instance_id: str, payload: dict) -> dict:
        row = self._require_instance(instance_id)
        pair_path = Path(row['pair'])
        alias = _safe_str(payload.get('alias'))
        download = bool(payload.get('download', True))
        writes_enabled = bool(payload.get('writes_enabled', False))
        if writes_enabled and row['role'] != 'business':
            raise ApiError('全推采集实例固定为纯只读，不允许签发可写证书')
        proxy_cfg = json.loads((pair_path / 'proxy.json').read_bytes())
        profile = (proxy_cfg.get('channel') or {}).get('profile') or {}
        binding_id = _safe_str(payload.get('binding_id'))
        allow_account = writes_enabled or bool(payload.get('allow_trade', True))
        if not binding_id and allow_account and profile.get('trade_binding'):
            binding_id = profile['trade_binding']['binding_id']
        if row['role'] == 'collection':
            binding_id = ''

        csr_path_raw = _safe_str(payload.get('csr_path'))
        if csr_path_raw:
            csr_file = Path(csr_path_raw)
            dest = Path(_safe_str(payload.get('destination')) or str(csr_file.with_name('client.pem')))
            try:
                client_id = identity.issue(
                    pair_path,
                    csr_file,
                    dest,
                    download=download,
                    binding=binding_id or None,
                    alias=alias or None,
                    writes_enabled=writes_enabled,
                )
            except Exception as exc:
                raise ApiError(str(exc)) from exc
            return {
                'client_id': client_id,
                'cert_file': str(dest),
                'writes_enabled': writes_enabled,
                'instance': self._build_instance_payload(row),
            }

        # 一键签发客户端目录独立存于 state_root/issued-clients/<instance_id>/，与 pair 目录隔离。
        client_label = alias or _safe_str(payload.get('client_name')) or f'client-{secrets.token_hex(3)}'
        slug = _slugify(client_label, 'client')
        issued_root = self._issued_clients_dir(instance_id)
        target_dir = issued_root / slug
        idx = 2
        while target_dir.exists():
            target_dir = issued_root / f'{slug}-{idx}'
            idx += 1
        try:
            issued_root.mkdir(parents=True, exist_ok=True)
            net_cfg = network.settings(pair_path)
            csr_file = identity.initialize(target_dir)
            cert_file = target_dir / 'client.pem'
            client_id = identity.issue(
                pair_path,
                csr_file,
                cert_file,
                download=download,
                binding=binding_id or None,
                alias=alias or client_label,
                writes_enabled=writes_enabled,
            )
            identity.activate(target_dir, cert_file, pair_path / 'ca.pem', net_cfg['server'], net_cfg['port'])
        except Exception as exc:
            shutil.rmtree(target_dir, ignore_errors=True)
            raise ApiError(str(exc)) from exc
        return {
            'client_id': client_id,
            'bundle_dir': str(target_dir),
            'client_json': str(target_dir / 'client.json'),
            'writes_enabled': writes_enabled,
            'instance': self._build_instance_payload(row),
        }

    def set_client_writes(self, instance_id: str, payload: dict) -> dict:
        row = self._require_instance(instance_id)
        if row['role'] != 'business':
            raise ApiError('仅业务通道支持调整客户端下单写权限')
        client_id = _safe_str(payload.get('client_id'))
        if 'writes_enabled' not in payload:
            raise ApiError('请指定 writes_enabled 状态')
        try:
            rights = identity.set_writes(Path(row['pair']), client_id, bool(payload['writes_enabled']))
        except Exception as exc:
            raise ApiError(str(exc)) from exc
        return {'rights': rights, 'instance': self._build_instance_payload(row)}

    def set_client_alias(self, instance_id: str, payload: dict) -> dict:
        row = self._require_instance(instance_id)
        client_id = _safe_str(payload.get('client_id'))
        alias = _safe_str(payload.get('alias'))
        try:
            saved = identity.set_alias(Path(row['pair']), client_id, alias)
        except Exception as exc:
            raise ApiError(str(exc)) from exc
        return {'alias': saved, 'instance': self._build_instance_payload(row)}

    def rotate_client(self, instance_id: str, payload: dict) -> dict:
        row = self._require_instance(instance_id)
        pair_path = Path(row['pair'])
        csr_file = Path(_safe_str(payload.get('csr_path')))
        dest = Path(_safe_str(payload.get('destination')) or str(csr_file.with_name('client.pem')))
        download = bool(payload['download']) if 'download' in payload and payload['download'] is not None else None
        binding = (_safe_str(payload.get('binding_id')) or None) if 'binding_id' in payload else None
        try:
            client_id = identity.issue(
                pair_path,
                csr_file,
                dest,
                download=download,
                binding=binding,
                rotate=True,
                expected_fingerprint=_safe_str(payload.get('fingerprint')) or None,
            )
        except Exception as exc:
            raise ApiError(str(exc)) from exc
        return {'client_id': client_id, 'instance': self._build_instance_payload(row)}

    def revoke_client(self, instance_id: str, payload: dict) -> dict:
        row = self._require_instance(instance_id)
        pair_path = Path(row['pair'])
        client_id = _safe_str(payload.get('client_id'))
        fingerprint = _safe_str(payload.get('fingerprint'))
        try:
            identity.revoke(
                pair_path,
                client_id,
                fingerprint,
                allow_paired=bool(payload.get('allow_paired', False)),
            )
        except Exception as exc:
            raise ApiError(str(exc)) from exc
        return {'revoked': client_id, 'instance': self._build_instance_payload(row)}

    def _effective_account_environment(self, pair_path: Path, profile: dict) -> str:
        if trade_route.is_legacy_paper_only(profile):
            return 'simulation'
        try:
            route = trade_route.read_route(pair_path)
        except Exception:
            route = None
        if route is not None:
            eff_route = route['mode']
        else:
            eff_route = 'local_paper' if 'paper_broker' in profile else 'qmt_counter'
        if eff_route == 'local_paper':
            return 'simulation'
        return (profile.get('trade_binding') or {}).get('account_environment') or 'live'

    def _sync_instance_public_files(self, row: dict):
        inst_id = row['instance_id']
        pair_path = Path(row['pair'])
        proxy_file = pair_path / 'proxy.json'
        if not proxy_file.is_file():
            return
        try:
            proxy_cfg = json.loads(proxy_file.read_bytes())
        except (OSError, ValueError):
            return
        profile = (proxy_cfg.get('channel') or {}).get('profile') or {}
        cap_file = self.state_root / f'public-capabilities-{inst_id}.json'
        cap_payload = {
            'operations': [op for op in profile.get('operations', []) if op in MARKET or op == 'PrepareHistory'],
            'calendar_coverage': profile.get('calendar_coverage', {}),
        }
        _save(cap_file, cap_payload)
        if row['role'] == 'business':
            binding_id = ((profile.get('trade_binding') or {}).get('binding_id') or '').strip()
            trade_env = self._effective_account_environment(pair_path, profile)
            observer_profile_path = self.state_root / f'observer-account-{inst_id}.json'
            _save(observer_profile_path, {
                'binding_id': binding_id,
                'source_id': proxy_cfg.get('source_id', ''),
                'account_environment': trade_env,
            })

    def _client_bundle_or_placeholder(self, instance_id: str, pair_path: Path, client_row: dict | None) -> dict:
        if client_row and client_row.get('local'):
            return {
                'client_json': str(pair_path / 'client.json'),
                'ca_file': str(pair_path / 'ca.pem'),
                'cert_file': str(pair_path / 'client.pem'),
                'key_file': str(pair_path / 'client.key'),
            }
        if client_row:
            found = self._find_client_bundle(instance_id, pair_path, client_row['client_id'])
            if found:
                return found
        return {
            'client_json': '<path-to-client.json>',
            'ca_file': str(pair_path / 'ca.pem'),
            'cert_file': '<path-to-client.pem>',
            'key_file': '<path-to-client.key>',
        }

    def _pick_readonly_client(self, clients: list[dict], preferred_id: str | None) -> dict | None:
        active_ro = [c for c in clients if not c.get('revoked') and not c.get('writes_enabled')]
        if preferred_id:
            match = next((c for c in active_ro if c['client_id'] == preferred_id), None)
            if match is not None:
                return match
        return next((c for c in active_ro if not c.get('local')), active_ro[0] if active_ro else None)

    def build_snippets(self, instance_id: str, client_id: str | None = None) -> dict:
        row = self._require_instance(instance_id)
        enriched = self._build_instance_payload(row)
        pair_path = Path(row['pair'])
        proxy_cfg = json.loads((pair_path / 'proxy.json').read_bytes()) if (pair_path / 'proxy.json').is_file() else {}
        profile = (proxy_cfg.get('channel') or {}).get('profile') or {}
        net_cfg = enriched['network']
        binding_id = enriched['static_capabilities'].get('binding_id') or ''
        clients = enriched['clients']

        # WT 在线策略片段优先选用指定客户端（若需真下单请选已启用 writes_enabled 的客户端）。
        chosen_wt = None
        if client_id:
            chosen_wt = next((c for c in clients if c['client_id'] == client_id and not c.get('revoked')), None)
        if chosen_wt is None:
            chosen_wt = next((c for c in clients if not c.get('revoked') and c.get('writes_enabled')), None)
        if chosen_wt is None and clients:
            chosen_wt = next((c for c in clients if not c.get('revoked')), clients[0])
        wt_bundle = self._client_bundle_or_placeholder(instance_id, pair_path, chosen_wt)

        # 观衡与只读账户采集器必须使用只读证书，绝不挑选可下单证书。
        chosen_ro = self._pick_readonly_client(clients, client_id)
        ro_bundle = self._client_bundle_or_placeholder(instance_id, pair_path, chosen_ro)

        adapters_runtime = str(collection.defaults(ROOT, self.state_root)['adapters'])
        collection_root = ''
        for other in self.instances.list_managed():
            if other['role'] == 'collection':
                cc = self.instances.get_collection_config(other['instance_id']) or {}
                if cc.get('adapters'):
                    adapters_runtime = cc['adapters']
                if cc.get('storage_root'):
                    collection_root = cc['storage_root']
                    break
                if cc.get('work'):
                    collection_root = str(Path(cc['work']).parent)
                    break

        dll_suffix = '.dll' if os.name == 'nt' else '.so'
        rt_dir = Path(adapters_runtime)
        wt_online = {
            'client': wt_bundle['client_json'],
            'binding_id': binding_id,
            'enable_execution': False,
            'sdk_library': str(rt_dir / ('QmtProxySdk.dll' if os.name == 'nt' else 'libQmtProxySdk.so')),
            'parser_library': str(rt_dir / ('ParserQmtProxy' + dll_suffix)),
            'trader_library': str(rt_dir / ('TraderQmtProxy' + dll_suffix)),
            'dependency_dir': adapters_runtime,
            'holidays': str(ROOT / 'dist/common/holidays.json'),
        }
        if collection_root:
            wt_online['market_data_root'] = str(Path(collection_root) / 'work' / 'market')
            wt_online['market_history_root'] = str(Path(collection_root) / 'history')

        # 引用实例初始化/变更时已落盘的脱敏行情能力与只读账户剖面文件，保持 GET /snippets 纯只读无副作用。
        cap_file = self.state_root / f'public-capabilities-{instance_id}.json'

        guanheng = {
            'qmt_client_stubs': str(pair_path / 'sdk'),
            'qmt_market_client_config': ro_bundle['client_json'],
            'qmt_market_capabilities_file': str(cap_file),
            'wt_current_file': str(Path(enriched['runtime'].get('public_dir', '')) / 'CURRENT.json'),
            'account_source': 'qmt_proxy',
            'qmt_account_pair_dir': str(pair_path),
        }

        trade_env = self._effective_account_environment(pair_path, profile)
        readonly_observer = {
            'binding_id': binding_id,
            'source_id': proxy_cfg.get('source_id', ''),
            'account_environment': trade_env,
        }
        observer_profile_path = self.state_root / f'observer-account-{instance_id}.json'
        observer_snapshot = self.state_root / f'account-snapshot-{instance_id}.json'
        monitor_script = (ROOT / 'src/QmtAdapters/examples/account_monitor.py').resolve()
        readonly_observer_cmd = (
            f'"{sys.executable}" -B "{monitor_script}" --standalone '
            f'--stubs "{pair_path / "sdk"}" --account-profile "{observer_profile_path}" '
            f'--client "{ro_bundle["client_json"]}" --output "{observer_snapshot}"'
        )

        return {
            'client_id': chosen_wt['client_id'] if chosen_wt else '',
            'client_alias': chosen_wt.get('alias', '') if chosen_wt else '',
            'client_writes_enabled': bool(chosen_wt and chosen_wt.get('writes_enabled')),
            'readonly_client_id': chosen_ro['client_id'] if chosen_ro else '',
            'readonly_client_alias': chosen_ro.get('alias', '') if chosen_ro else '',
            'wt_online': json.dumps(wt_online, ensure_ascii=False, indent=2),
            'guanheng': json.dumps(guanheng, ensure_ascii=False, indent=2),
            'readonly_observer': json.dumps(readonly_observer, ensure_ascii=False, indent=2),
            'readonly_observer_cmd': readonly_observer_cmd,
        }

    # ---- Global Settings & Portable Import/Export ----

    def save_preferences(self, payload: dict) -> dict:
        try:
            if 'manager_autostart' in payload:
                autostart.configure_manager(bool(payload['manager_autostart']), self.autostart_folder)
            prefs = self.instances.save_preferences(payload)
        except Exception as exc:
            raise ApiError(str(exc)) from exc
        prefs['manager_autostart'] = autostart.manager_enabled(self.autostart_folder)
        return {'preferences': prefs}

    def export_config(self) -> dict:
        return configuration.export_bundle(self.instances, self.state_root)

    def import_config(self, payload: dict) -> dict:
        raw_text = payload.get('raw') if isinstance(payload, dict) and 'raw' in payload else json.dumps(payload)
        try:
            parsed = configuration.parse_bundle(raw_text)
            if parsed.get('schema') == configuration.SCHEMA_V3:
                prefs = parsed.get('preferences') or {}
                self.instances.save_preferences(prefs)
                updated = []
                registered = []
                unpaired_templates = []
                for item in parsed.get('instances', []):
                    match = next(
                        (r for r in self.instances.list_managed() if r['instance_id'] == item.get('instance_id')
                         or os.path.normcase(r['pair']) == os.path.normcase(item.get('pair', ''))),
                        None,
                    )
                    if match:
                        self.instances.update_managed(
                            match['instance_id'],
                            name=item.get('name'),
                            qmt=item.get('qmt'),
                            model=item.get('model'),
                            start_with_manager=item.get('start_with_manager'),
                            auto_restart_guard=item.get('auto_restart_guard'),
                        )
                        if item.get('role') == 'collection' and item.get('collection'):
                            self.instances.save_collection_config(match['instance_id'], item['collection'])
                        self._sync_instance_public_files(self._require_instance(match['instance_id']))
                        updated.append(match['instance_id'])
                    else:
                        pair_raw = _safe_str(item.get('pair'))
                        pair_ok = False
                        if pair_raw:
                            p = Path(pair_raw)
                            try:
                                verify_manifest(p)
                                pair_ok = True
                            except Exception:
                                pair_ok = False
                        if pair_ok:
                            created = self.instances.add_managed(
                                name=item.get('name') or '导入实例',
                                role=item.get('role') or 'business',
                                pair=p,
                                qmt=item.get('qmt') or '',
                                model=item.get('model') or 'WT_QMT_PROXY',
                                sdk=item.get('sdk') or '',
                                license_file=item.get('license') or '',
                                start_with_manager=bool(item.get('start_with_manager', True)),
                                auto_restart_guard=bool(item.get('auto_restart_guard', True)),
                            )
                            if item.get('role') == 'collection' and item.get('collection'):
                                self.instances.save_collection_config(created['instance_id'], item['collection'])
                            self._sync_instance_public_files(created)
                            registered.append(created['instance_id'])
                        else:
                            unpaired_templates.append({
                                'name': item.get('name', ''),
                                'role': item.get('role', 'business'),
                                'qmt': item.get('qmt', ''),
                                'model': item.get('model', ''),
                                'pair': pair_raw,
                            })
                return {
                    'schema': configuration.SCHEMA_V3,
                    'updated': updated,
                    'registered': registered,
                    'unpaired_templates': unpaired_templates,
                    'bootstrap': self.bootstrap(),
                }
            return {'schema': parsed.get('schema'), 'parsed': parsed}
        except Exception as exc:
            raise ApiError(str(exc)) from exc


class ManagerHttpServer:
    """Loopback HTTP server serving offline assets and authenticated JSON API."""

    WEB_DIR = Path(__file__).resolve().parent / 'web'
    TICKET_TTL_SECONDS = 60.0

    def __init__(self, controller: ManagerController, host: str = '127.0.0.1', port: int = 0):
        self.controller = controller
        self.host = host
        self.token = secrets.token_urlsafe(32)
        self.session_secret = secrets.token_urlsafe(32)
        self._tickets: dict[str, float] = {}
        self._ticket_lock = threading.Lock()
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, format, *args):
                return

            def _send_json(self, status: int, body: dict, extra_headers: dict[str, str] | None = None):
                encoded = json.dumps(body, ensure_ascii=False).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(encoded)))
                self.send_header('Cache-Control', 'no-store')
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(encoded)

            def _send_bytes(self, status: int, data: bytes, content_type: str, extra_headers: list[tuple[str, str]] | None = None):
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store')
                if extra_headers:
                    for k, v in extra_headers:
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _valid_host(self) -> bool:
                host_hdr = (self.headers.get('Host') or '').strip().lower()
                return host_hdr in {f'127.0.0.1:{server_ref.port}', f'localhost:{server_ref.port}'}

            def _valid_origin(self) -> bool:
                origin = (self.headers.get('Origin') or '').strip().lower()
                if not origin:
                    return True
                return origin in {f'http://127.0.0.1:{server_ref.port}', f'http://localhost:{server_ref.port}'}

            def _authorized(self) -> bool:
                hdr_token = (self.headers.get('X-Qmt-Manager-Token') or '').strip()
                if hdr_token and secrets.compare_digest(hdr_token, server_ref.token):
                    return True
                raw_cookie = self.headers.get('Cookie') or ''
                if raw_cookie:
                    jar = cookies.SimpleCookie()
                    try:
                        jar.load(raw_cookie)
                    except cookies.CookieError:
                        return False
                    morsel = jar.get('qmt_mgr_session')
                    if morsel and secrets.compare_digest(morsel.value, server_ref.session_secret):
                        return True
                return False

            def _read_json(self) -> dict:
                try:
                    length = int(self.headers.get('Content-Length') or '0')
                except ValueError:
                    raise ApiError('无效的 Content-Length', status=400)
                if length <= 0:
                    return {}
                raw = self.rfile.read(min(length, 2 * 1024 * 1024))
                try:
                    obj = json.loads(raw.decode('utf-8'))
                except Exception as exc:
                    raise ApiError(f'请求 JSON 解析失败: {exc}', status=400) from exc
                if not isinstance(obj, dict):
                    raise ApiError('请求体必须为 JSON 对象', status=400)
                return obj

            def _serve_asset(self, rel_path: str, set_cookie: bool = False):
                mapping = {
                    '/': ('index.html', 'text/html; charset=utf-8'),
                    '/index.html': ('index.html', 'text/html; charset=utf-8'),
                    '/styles.css': ('styles.css', 'text/css; charset=utf-8'),
                    '/app.js': ('app.js', 'application/javascript; charset=utf-8'),
                    '/favicon.svg': ('favicon.svg', 'image/svg+xml'),
                    '/favicon.ico': ('favicon.ico', 'image/x-icon'),
                }
                if rel_path not in mapping:
                    self._send_json(404, {'error': '资源不存在'})
                    return
                fname, ctype = mapping[rel_path]
                file_path = server_ref.WEB_DIR / fname
                if not file_path.is_file():
                    self._send_json(404, {'error': f'缺少前端文件: {fname}'})
                    return
                headers = []
                if set_cookie:
                    headers.append((
                        'Set-Cookie',
                        f'qmt_mgr_session={server_ref.session_secret}; Path=/; HttpOnly; SameSite=Strict',
                    ))
                self._send_bytes(200, file_path.read_bytes(), ctype, extra_headers=headers)

            def do_GET(self):
                if not self._valid_host():
                    self._send_json(403, {'error': 'Forbidden Host'})
                    return
                parsed = urllib.parse.urlparse(self.path)
                if not parsed.path.startswith('/api/'):
                    qs = urllib.parse.parse_qs(parsed.query)
                    ticket = (qs.get('ticket') or [''])[0]
                    set_cookie = False
                    if ticket:
                        now_mono = time.monotonic()
                        with server_ref._ticket_lock:
                            expired_keys = [k for k, exp in server_ref._tickets.items() if exp <= now_mono]
                            for k in expired_keys:
                                server_ref._tickets.pop(k, None)
                            exp = server_ref._tickets.pop(ticket, None)
                            if exp is not None and exp > now_mono:
                                set_cookie = True
                    self._serve_asset(parsed.path, set_cookie=set_cookie)
                    return
                if not self._authorized():
                    self._send_json(403, {'error': '未授权的本地管理访问'})
                    return
                try:
                    self._route_get(parsed.path, urllib.parse.parse_qs(parsed.query))
                except ApiError as exc:
                    self._send_json(exc.status, {'error': exc.message})
                except Exception as exc:
                    logging.exception('API GET error')
                    self._send_json(500, {'error': str(exc)})

            def do_POST(self):
                if not self._valid_host() or not self._valid_origin():
                    self._send_json(403, {'error': 'Forbidden Host or Origin'})
                    return
                if not self._authorized():
                    self._send_json(403, {'error': '未授权的本地管理访问'})
                    return
                parsed = urllib.parse.urlparse(self.path)
                try:
                    body = self._read_json()
                    self._route_post(parsed.path, body)
                except ApiError as exc:
                    self._send_json(exc.status, {'error': exc.message})
                except Exception as exc:
                    logging.exception('API POST error')
                    self._send_json(500, {'error': str(exc)})

            def _route_get(self, path: str, qs: dict[str, list[str]]):
                if path == '/api/bootstrap':
                    self._send_json(200, server_ref.controller.bootstrap())
                    return
                if path == '/api/config/export':
                    self._send_json(200, server_ref.controller.export_config())
                    return
                m = re.fullmatch(r'/api/instances/([^/]+)/snippets', path)
                if m:
                    inst_id = urllib.parse.unquote(m.group(1))
                    cid = (qs.get('client_id') or [None])[0]
                    self._send_json(200, server_ref.controller.build_snippets(inst_id, cid))
                    return
                self._send_json(404, {'error': 'API 路径不存在'})

            def _route_post(self, path: str, body: dict):
                ctrl = server_ref.controller
                if path == '/api/instances':
                    self._send_json(201, ctrl.create_instance(body))
                    return
                if path == '/api/preferences':
                    self._send_json(200, ctrl.save_preferences(body))
                    return
                if path == '/api/config/import':
                    self._send_json(200, ctrl.import_config(body))
                    return
                if path == '/api/guardian/tick':
                    self._send_json(200, {'actions': ctrl.guardian_tick()})
                    return
                if path == '/api/system/ticket':
                    t = server_ref.issue_launch_ticket()
                    self._send_json(200, {'ticket': t, 'launch_url': f'{server_ref.base_url}/?ticket={t}'})
                    return
                if path == '/api/system/shutdown':
                    ctrl.request_shutdown()
                    self._send_json(200, {'stopping': True})
                    return

                m = re.fullmatch(r'/api/instances/([^/]+)/([a-z0-9/_-]+)', path)
                if not m:
                    self._send_json(404, {'error': 'API 路径不存在'})
                    return
                inst_id = urllib.parse.unquote(m.group(1))
                action = m.group(2)
                handlers = {
                    'update': lambda: ctrl.update_instance(inst_id, body),
                    'attach-pair': lambda: ctrl.attach_pair(inst_id, body),
                    'delete': lambda: ctrl.delete_instance(inst_id),
                    'start': lambda: ctrl.start_proxy(inst_id),
                    'stop': lambda: ctrl.stop_proxy(inst_id, wait=bool(body.get('wait', True))),
                    'restart': lambda: ctrl.restart_proxy(inst_id),
                    'trade-route': lambda: ctrl.switch_trade_route(inst_id, body),
                    'paper-broker': lambda: ctrl.update_paper_broker(inst_id, body),
                    'paper-ledger/reset': lambda: ctrl.reset_paper_ledger(inst_id, body),
                    'collection/settings': lambda: ctrl.save_collection_settings(inst_id, body),
                    'collection/quotefactory/start': lambda: ctrl.start_quotefactory(inst_id),
                    'collection/quotefactory/stop': lambda: ctrl.stop_quotefactory(inst_id),
                    'collection/archive/retry': lambda: ctrl.retry_archive(inst_id, body),
                    'agent/install': lambda: ctrl.install_agent(inst_id),
                    'network': lambda: ctrl.save_network(inst_id, body),
                    'clients/issue': lambda: ctrl.issue_client(inst_id, body),
                    'clients/alias': lambda: ctrl.set_client_alias(inst_id, body),
                    'clients/writes': lambda: ctrl.set_client_writes(inst_id, body),
                    'clients/rotate': lambda: ctrl.rotate_client(inst_id, body),
                    'clients/revoke': lambda: ctrl.revoke_client(inst_id, body),
                }
                fn = handlers.get(action)
                if fn is None:
                    self._send_json(404, {'error': f'未知实例操作: {action}'})
                    return
                self._send_json(200, fn())

        self._httpd = ThreadingHTTPServer((self.host, int(port)), Handler)
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, name='qmt-manager-http', daemon=True)

    @property
    def base_url(self) -> str:
        return f'http://127.0.0.1:{self.port}'

    def issue_launch_ticket(self, ttl_seconds: float | None = None) -> str:
        ticket = secrets.token_urlsafe(24)
        ttl = self.TICKET_TTL_SECONDS if ttl_seconds is None else float(ttl_seconds)
        now_mono = time.monotonic()
        with self._ticket_lock:
            expired_keys = [k for k, exp in self._tickets.items() if exp <= now_mono]
            for k in expired_keys:
                self._tickets.pop(k, None)
            self._tickets[ticket] = now_mono + ttl
        return ticket

    def launch_url(self) -> str:
        return f'{self.base_url}/?ticket={self.issue_launch_ticket()}'

    def start(self):
        self._thread.start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3)
