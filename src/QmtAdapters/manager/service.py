"""Local HTTP API + Guardian + Config Snippet backend for multi-instance QMT Proxy Manager."""
from __future__ import annotations

from contextlib import closing, contextmanager
from functools import wraps
from hashlib import sha256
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
from tempfile import TemporaryDirectory
import threading
import time
import urllib.parse

from proxy import identity, paper_config, paper_ledger, trade_route
from proxy.collection_profile import collection_profile, collection_symbols
from proxy.manifest import PairManifestChanged, verify_manifest

from . import autostart, configuration, install, network
from .capabilities import MARKET, business_profile, describe_static_capabilities
from .runtime import ProxyRuntime, _load, _save, current_activity
from .setup import BASE_PROFILE, ROOT, Instances, create_pair_with_collector


def _slugify(value: str, fallback: str = 'instance') -> str:
    cleaned = re.sub(r'[^a-zA-Z0-9_-]+', '-', (value or '').strip()).strip('-').lower()
    return cleaned or fallback


def _safe_str(value) -> str:
    return '' if value is None else str(value).strip()


def _agent_link(runtime):
    state = runtime.get('state')
    if state in ('stopped', 'closed', 'faulted'):
        return False, 'Proxy 未运行', '请先启动本实例的 Proxy'
    if state in ('starting', 'stopping'):
        return False, ('Proxy 启动中' if state == 'starting' else 'Proxy 停止中'), '请等待 Proxy 完成启停'
    link = (runtime.get('components') or {}).get('qmt_agent_link')
    if isinstance(link, dict):
        link = link.get('state')
    if state in (None, 'ready'):
        if link == 'ready':
            return True, '已握手连通', 'SHM 通道已联通'
        if link == 'starting':
            return False, '等待握手', '请确认 QMT 已运行本实例对应的模型'
        if link == 'faulted':
            return False, '握手已断开', '请检查模型运行状态和 Proxy 日志'
    return False, '状态未知', '缺少有效的本次运行快照，请检查 Proxy 状态发布日志'


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _serialize_instance_mutation(method):
    @wraps(method)
    def serialized(self, instance_id, *args, **kwargs):
        with self._inst_lock(instance_id):
            return method(self, instance_id, *args, **kwargs)
    return serialized


def _checked_client_mutation(method):
    @_serialize_instance_mutation
    @wraps(method)
    def checked(self, instance_id, payload):
        row = self._require_instance(instance_id)
        try:
            with self._runtime_for_row(row).checked_pair() as (_, digest):
                return method(self, instance_id, payload, pair_digest=digest)
        except (OSError, ValueError, RuntimeError) as exc:
            raise ApiError(str(exc)) from exc
    return checked


class ManagerController:
    """Multi-instance orchestration, Guardian supervision, and JSON API business logic."""

    MAX_GUARDIAN_FAILURES = 5
    GUARDIAN_RESET_READY_SECONDS = 600.0

    def __init__(self, state_root: str | Path, *, sdk_collector=None,
                 pair_creator=None,
                 autostart_folder=None, guardian_interval_sec: float = 2.0):
        self.state_root = Path(state_root).resolve()
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.instances = Instances(self.state_root)
        self.instances.migrate_legacy(self.state_root)
        self.sdk_collector = sdk_collector
        self.pair_creator = pair_creator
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
        self._guardian_stop = threading.Event()
        self._guardian_thread: threading.Thread | None = None
        self._shutdown_callback = None
        self._exiting = False
        self.exit_notice = threading.Event()
        self._pending_changes = 0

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

    @contextmanager
    def changing(self):
        # 不串行化不同实例的操作。退出和已有操作互斥。
        with self._lock:
            if self._exiting:
                raise ApiError('正在停止所有 Proxy，请等待退出完成', status=409)
            self._pending_changes += 1
        try:
            yield
        finally:
            with self._lock:
                self._pending_changes -= 1

    def stop_managed_proxies(self):
        with self._lock:
            if self._exiting or self._pending_changes:
                raise ApiError('管理器有操作正在进行，请稍后重试退出', status=409)
            self._exiting = True
        try:
            failures = []
            for row in self.instances.list_managed():
                key = row['instance_id']
                with self._inst_lock(key):
                    self._desired_running[key] = False
                    try:
                        runtime = self._runtime_for_row(row)
                        status = runtime.status()
                        if status['state'] in ('stopped', 'faulted') and not status.get('pid'):
                            continue
                        if not status.get('generation') or status['state'] == 'unknown':
                            raise RuntimeError('无法核实 Proxy 运行身份')
                        stopped = runtime.stop_and_wait(status['generation'])
                        if stopped['state'] != 'stopped' or stopped.get('pid'):
                            raise RuntimeError('尚未停止')
                    except Exception as exc:
                        failures.append(f"{row['name']}（{exc}）")
            if failures:
                raise ApiError('以下实例未确认停止，请检查后重试：' + '、'.join(failures), status=409)
        except Exception:
            with self._lock:
                self._exiting = False
            raise

    def request_shutdown(self):
        if self._shutdown_callback is not None:
            # 立即登记用户退出意图。主线程在 Manager.close 中等待守护线程结束。
            self._shutdown_callback()
        else:
            self.stop_guardian()

    def close(self):
        self.stop_guardian()

    def _runtime_for_row(self, row: dict) -> ProxyRuntime:
        pair = row['pair']
        pair_path = Path(pair).resolve()
        cached = self._runtimes.get(row['instance_id'])
        if cached is not None and cached.pair == pair_path:
            return cached
        rt = ProxyRuntime(pair_path, registered_manifest=self.instances.registered_manifest)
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
                    if isinstance(exc, PairManifestChanged):
                        self._clear_start_request(inst_id)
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
                if self._exiting or not row or not row['auto_restart_guard'] or not self._desired_running.get(inst_id):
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
                        if isinstance(exc, PairManifestChanged):
                            self._clear_start_request(inst_id)
                            self._record_guardian_event(inst_id, row['name'], 'restart_rejected', str(exc))
                            actions.append({'instance_id': inst_id, 'action': 'failed', 'error': str(exc)})
                            continue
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

        link_ready, link_label, link_detail = _agent_link(rt_status)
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
             'status_label': link_label, 'detail': link_detail},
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
        clients_map = current_activity(pair_path, rt_status).get('clients')
        if not isinstance(clients_map, dict):
            return {}
        return {
            cid: {
                'streams': info.get('active_streams', 0),
                'last_seen_ms': info.get('last_seen_ms'),
                'last_rpc': info.get('last_rpc', ''),
            }
            for cid, info in clients_map.items() if isinstance(info, dict)
        }

    def _issued_clients_dir(self, instance_id: str) -> Path:
        return self.state_root / 'issued-clients' / instance_id

    def _local_bundle_dirs(self, instance_id: str, pair_path: Path):
        roots = [self._issued_clients_dir(instance_id), pair_path / 'issued-clients']
        for root in roots:
            if not root.is_dir() or root.is_symlink():
                continue
            for child in sorted(root.iterdir()):
                if child.is_dir() and child.resolve().parent == root.resolve() and not child.is_symlink():
                    cjson, cid = child / 'client.json', child / 'client.id'
                    if cjson.is_file() and cid.is_file() and not (cjson.is_symlink() or cid.is_symlink()):
                        yield child

    def _find_client_bundle(self, instance_id: str, pair_path: Path, client: dict) -> dict | None:
        for child in self._local_bundle_dirs(instance_id, pair_path):
            certificate = child / 'client.pem'
            key = child / 'client.key'
            try:
                if (child / 'client.id').read_text(encoding='utf-8').strip() != client['client_id']:
                    continue
                if sha256(certificate.read_bytes().strip()).hexdigest() != client['fingerprint'] or not key.is_file():
                    continue
            except FileNotFoundError:
                continue
            return {
                'client_json': str(child / 'client.json'),
                'cert_file': str(certificate),
                'key_file': str(key),
                'ca_file': str(pair_path / 'ca.pem'),
            }
        return None

    def _enrich_clients(self, pair_path: Path, activity_map: dict, instance_id: str = '') -> list[dict]:
        clients = identity.list_clients(pair_path)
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
                entry['has_bundle'] = self._find_client_bundle(instance_id, pair_path, c) is not None
            else:
                entry['has_bundle'] = False
            enriched.append(entry)
        return enriched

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
            'clients': self._enrich_clients(pair_path, recent_activity, inst_id) if manifest_ok else [],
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

        return item

    def bootstrap(self) -> dict:
        rows = self.instances.list_managed()
        prefs = self.instances.get_preferences()
        prefs['manager_autostart'] = autostart.manager_enabled(self.autostart_folder)
        instances_payload = [self._build_instance_payload(r) for r in rows]
        with self._lock:
            events = list(reversed(self._guardian_events[-20:]))
        return {
            'schema': 'qmt.manager-ui.v1',
            'state_root': str(self.state_root),
            'preferences': prefs,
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

    # ---- Instance CRUD & Wizard ----

    def create_instance(self, payload: dict) -> dict:
        with self._create_lock:
            role = _safe_str(payload.get('role'))
            if role not in ('business', 'collection'):
                raise ApiError('请选择实例角色（business 或 collection）')
            name = _safe_str(payload.get('name')) or ('全推行情网关' if role == 'collection' else '业务主通道')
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

            try:
                network._validate_hosts(listen, server, port)
            except ValueError as exc:
                raise ApiError(str(exc)) from exc
            self._check_port_available(listen, port)
            self._check_agent_target_unique(qmt_dir, model)

            base = json.loads(BASE_PROFILE.read_bytes())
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
                if {'contracts', 'storage_root', 'work', 'archive', 'archive_time', 'adapters', 'data_helper'} & payload.keys():
                    raise ApiError('全推网关只负责只读推流，请在观衡管理器配置行情采集')
                profile = collection_profile(base)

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
                if owns_pair_dir and pair_path.exists():
                    shutil.rmtree(pair_path, ignore_errors=True)
                if owns_parent and created_parent_to_clean is not None and created_parent_to_clean.exists():
                    shutil.rmtree(created_parent_to_clean, ignore_errors=True)
                if isinstance(exc, ApiError):
                    raise
                raise ApiError(str(exc)) from exc
            finally:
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
            if rt.status().get('state') not in ('stopped', 'faulted'):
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
                with rt.maintain_pair():
                    pending = new_pair / '.manager' / 'pair-refresh-pending'
                    if pending.exists() or pending.is_symlink():
                        raise ApiError('所选配对目录仍有未完成的更新，请选择无待恢复记录的独立配对目录', status=409)
                    updated = self.instances.rebind_managed_pair(instance_id, new_pair, qmt=next_qmt, model=next_model)
                    self._clear_start_request(instance_id)
            except (OSError, RuntimeError, ValueError) as exc:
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

    def _reset_guardian_retry(self, instance_id: str) -> None:
        self._guardian_backoff.pop(instance_id, None)
        self._guardian_ready_since.pop(instance_id, None)
        self._guardian_paused_logged.discard(instance_id)

    def _clear_start_request(self, instance_id: str) -> None:
        self._desired_running[instance_id] = False
        self._reset_guardian_retry(instance_id)

    def start_proxy(self, instance_id: str) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            self._desired_running[instance_id] = True
            self._guardian_backoff.pop(instance_id, None)
            self._guardian_ready_since.pop(instance_id, None)
            self._guardian_paused_logged.discard(instance_id)
            try:
                st = self._runtime_for_row(row).start()
            except Exception as exc:
                if isinstance(exc, PairManifestChanged):
                    self._clear_start_request(instance_id)
                raise ApiError(str(exc)) from exc
            warnings = []
            try:
                self._sync_instance_public_files(row)
            except Exception as exc:
                logging.warning('启动实例 %s 后同步公开配置文件失败: %s', instance_id, exc)
                warnings.append(f'同步公开观察配置失败（不影响 Proxy 启动）: {exc}')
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
            self._reset_guardian_retry(instance_id)
            try:
                st = self._runtime_for_row(row).restart()
            except Exception as exc:
                if isinstance(exc, PairManifestChanged):
                    self._clear_start_request(instance_id)
                raise ApiError(str(exc)) from exc
            warnings = []
            try:
                self._sync_instance_public_files(row)
            except Exception as exc:
                logging.warning('重启实例 %s 后同步公开配置文件失败: %s', instance_id, exc)
                warnings.append(f'同步公开观察配置失败（不影响 Proxy 重启）: {exc}')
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
                if isinstance(exc, PairManifestChanged):
                    self._clear_start_request(instance_id)
                else:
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

    # ---- Agent Install / Verify ----

    def refresh_agent_pair(self, instance_id: str) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            if not row['qmt']:
                raise ApiError('请先保存本实例的 QMT 安装目录')
            pair = Path(row['pair'])
            runtime = self._runtime_for_row(row)
            if self._desired_running.get(instance_id) or runtime.status().get('state') not in ('stopped', 'faulted'):
                raise ApiError('请先停止当前 Proxy 再更新配对', status=409)
            try:
                with runtime.maintain_pair() as control_root:
                    expected = self.instances.registered_manifest(pair)
                    backup, digest = install.refresh_pair(pair, control_root, expected=expected, qmt_dir=row['qmt'],
                                                          sdk_python=row['sdk'] or None, sdk_collector=self.sdk_collector)
                    self.instances.refresh_manifest(pair, expected, digest)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError, sqlite3.Error) as exc:
                raise ApiError(f'原地更新配对失败：{exc}') from exc
            finally:
                self._manifest_cache.pop(str(pair), None)
            return {'updated': backup is not None, 'backup': str(backup) if backup else None,
                    'instance': self._build_instance_payload(row)}

    def install_agent(self, instance_id: str) -> dict:
        with self._inst_lock(instance_id):
            row = self._require_instance(instance_id)
            if not row['qmt'] or not row['model']:
                raise ApiError('请先填写本实例的 QMT 安装目录与模型名称')
            self._check_agent_target_unique(row['qmt'], row['model'], exclude_instance_id=instance_id)
            try:
                qmt_resolved = Path(row['qmt']).resolve()
                target_model = install.model_path(qmt_resolved, row['model'])
                expected = install.digest(install._existing(target_model))
                with self._runtime_for_row(row).checked_pair() as (pair, digest):
                    msg, backup = install.install_agent(pair, qmt_resolved, row['model'], expected,
                                                       expected_pair_digest=digest)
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
                rt = self._runtime_for_row(row)
                with rt.checked_pair() as (pair, _):
                    ca = (pair / 'ca.pem').read_bytes()
                    bundle_paths = [child / 'client.json' for child in self._local_bundle_dirs(instance_id, pair)
                                    if (child / 'ca.pem').is_file() and (child / 'ca.pem').read_bytes() == ca]
                    network.save_settings(pair, listen, server, port, expected_rev, bundle_paths=bundle_paths)
                if payload.get('restart'):
                    self._desired_running[instance_id] = True
                    self._reset_guardian_retry(instance_id)
                    rt.restart()
            except Exception as exc:
                if payload.get('restart') and isinstance(exc, PairManifestChanged):
                    self._clear_start_request(instance_id)
                raise ApiError(str(exc)) from exc
            return {'instance': self._build_instance_payload(row)}

    def _issue_external(self, row, request, destination, download, binding, alias, writes_enabled, pair_digest):
        try:
            pair = Path(row['pair'])
            client_id = identity.issue(pair, request, destination, download=download, binding=binding or None,
                                       alias=alias or None, writes_enabled=writes_enabled,
                                       expected_pair_digest=pair_digest)
            return self._certificate_result(row, client_id, destination) | {'writes_enabled': writes_enabled}
        except Exception as exc:
            raise ApiError(str(exc)) from exc

    def _certificate_result(self, row, client_id, destination):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes

        pair = Path(row['pair'])
        ca = (pair / 'ca.pem').read_bytes()
        fingerprint = x509.load_pem_x509_certificate(ca).fingerprint(hashes.SHA256()).hex()
        net = network.settings(pair)
        return {
            'client_id': client_id, 'certificate': destination.read_text(encoding='ascii'),
            'ca': ca.decode('ascii'), 'ca_sha256': fingerprint,
            'server': net['server'], 'port': net['port'], 'instance': self._build_instance_payload(row),
        }

    @_checked_client_mutation
    def issue_client(self, instance_id: str, payload: dict, *, pair_digest: str) -> dict:
        row = self._require_instance(instance_id)
        pair_path = Path(row['pair'])
        alias = _safe_str(payload.get('alias'))
        download = payload.get('download', True)
        writes_enabled = payload.get('writes_enabled', False)
        if any(type(flag) is not bool for flag in (download, writes_enabled, payload.get('allow_trade', True))):
            raise ApiError('证书权限字段必须为布尔值')
        if writes_enabled and row['role'] != 'business':
            raise ApiError('全推行情实例固定为纯只读，不允许签发可写证书')
        proxy_cfg = json.loads((pair_path / 'proxy.json').read_bytes())
        profile = (proxy_cfg.get('channel') or {}).get('profile') or {}
        binding_id = _safe_str(payload.get('binding_id'))
        allow_account = writes_enabled or bool(payload.get('allow_trade', True))
        if not binding_id and allow_account and profile.get('trade_binding'):
            binding_id = profile['trade_binding']['binding_id']
        if row['role'] == 'collection':
            binding_id = ''

        csr_pem = _safe_str(payload.get('csr'))
        csr_path_raw = _safe_str(payload.get('csr_path'))
        if csr_pem:
            if csr_path_raw or payload.get('destination'):
                raise ApiError('请只提交 CSR 文本或文件路径中的一种')
            with TemporaryDirectory(dir=self.state_root) as folder:
                request = Path(folder) / 'client.csr'
                try:
                    request.write_text(csr_pem + '\n', encoding='ascii')
                except UnicodeError as exc:
                    raise ApiError('请提供 PEM 格式的 CSR') from exc
                return self._issue_external(row, request, request.with_suffix('.pem'),
                                            download, binding_id, alias, writes_enabled, pair_digest)
        if csr_path_raw:
            csr_file = Path(csr_path_raw)
            dest = Path(_safe_str(payload.get('destination')) or str(csr_file.with_name('client.pem')))
            result = self._issue_external(row, csr_file, dest, download, binding_id, alias, writes_enabled, pair_digest)
            return {**result, 'cert_file': str(dest)}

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
                expected_pair_digest=pair_digest,
            )
            identity.activate(target_dir, cert_file, pair_path / 'ca.pem', net_cfg['server'], net_cfg['port'])
        except Exception as exc:
            shutil.rmtree(target_dir, ignore_errors=True)
            raise ApiError(str(exc)) from exc
        return {
            **self._certificate_result(row, client_id, cert_file),
            'bundle_dir': str(target_dir),
            'client_json': str(target_dir / 'client.json'),
            'writes_enabled': writes_enabled,
        }

    @_checked_client_mutation
    def set_client_writes(self, instance_id: str, payload: dict, *, pair_digest: str) -> dict:
        row = self._require_instance(instance_id)
        if row['role'] != 'business':
            raise ApiError('仅业务通道支持调整客户端下单写权限')
        client_id = _safe_str(payload.get('client_id'))
        if type(payload.get('writes_enabled')) is not bool:
            raise ApiError('请指定布尔值 writes_enabled')
        try:
            rights = identity.set_writes(Path(row['pair']), client_id, payload['writes_enabled'],
                                         expected_pair_digest=pair_digest)
        except Exception as exc:
            raise ApiError(str(exc)) from exc
        return {'rights': rights, 'instance': self._build_instance_payload(row)}

    @_serialize_instance_mutation
    def set_client_alias(self, instance_id: str, payload: dict) -> dict:
        row = self._require_instance(instance_id)
        client_id = _safe_str(payload.get('client_id'))
        alias = _safe_str(payload.get('alias'))
        try:
            saved = identity.set_alias(Path(row['pair']), client_id, alias)
        except Exception as exc:
            raise ApiError(str(exc)) from exc
        return {'alias': saved, 'instance': self._build_instance_payload(row)}

    @_checked_client_mutation
    def rotate_client(self, instance_id: str, payload: dict, *, pair_digest: str) -> dict:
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
                expected_pair_digest=pair_digest,
            )
        except Exception as exc:
            raise ApiError(str(exc)) from exc
        return self._certificate_result(row, client_id, dest)

    @_serialize_instance_mutation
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
                'client_json': str(network.client_config(pair_path)),
                'ca_file': str(pair_path / 'ca.pem'),
                'cert_file': str(pair_path / 'client.pem'),
                'key_file': str(pair_path / 'client.key'),
            }
        if client_row:
            found = self._find_client_bundle(instance_id, pair_path, client_row)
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

    @_serialize_instance_mutation
    def build_snippets(self, instance_id: str, client_id: str | None = None) -> dict:
        row = self._require_instance(instance_id)
        enriched = self._build_instance_payload(row)
        pair_path = Path(row['pair'])
        proxy_cfg = json.loads((pair_path / 'proxy.json').read_bytes()) if (pair_path / 'proxy.json').is_file() else {}
        profile = (proxy_cfg.get('channel') or {}).get('profile') or {}
        if row['role'] != 'business':
            raise ApiError('全推网关仅提供行情，请使用观衡管理器的全推只读连接')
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

        wt_online = {
            'client': wt_bundle['client_json'],
            'binding_id': binding_id,
            'enable_execution': False,
        }
        guanheng = {
            'qmt_market_client_config': ro_bundle['client_json'],
            'account_source': 'qmt_proxy',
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
                        self._sync_instance_public_files(self._require_instance(match['instance_id']))
                        updated.append(match['instance_id'])
                    else:
                        pair_raw = _safe_str(item.get('pair'))
                        pair_ok = False
                        if pair_raw:
                            p = Path(pair_raw)
                            try:
                                verify_manifest(p)
                                cfg = json.loads((p / 'proxy.json').read_bytes())
                                scope = collection_symbols(cfg['channel']['profile'])
                                role = 'collection' if scope is not None else 'business'
                                pair_ok = role == (item.get('role') or 'business')
                            except Exception:
                                pair_ok = False
                        if pair_ok:
                            created = self.instances.add_managed(
                                name=item.get('name') or '导入实例',
                                role=item.get('role') or 'business',
                                pair=p,
                                qmt=item.get('qmt') or '',
                                model=item.get('model') or ('WT_QMT_COLLECTION' if role == 'collection' else 'WT_QMT_PROXY'),
                                sdk=item.get('sdk') or '',
                                license_file=item.get('license') or '',
                                start_with_manager=bool(item.get('start_with_manager', True)),
                                auto_restart_guard=bool(item.get('auto_restart_guard', True)),
                            )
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
        self.window = None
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
                data = file_path.read_bytes()
                if fname == 'index.html' and server_ref.window:
                    data = server_ref.window.index(data)
                self._send_bytes(200, data, ctype, extra_headers=headers)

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
                    if parsed.path == '/api/system/wake':
                        token = self.headers.get('X-Qmt-Manager-Token', '')
                        if not secrets.compare_digest(token, server_ref.token):
                            raise ApiError('仅本机启动器可唤醒窗口', status=403)
                        if not server_ref.window or server_ref.controller.exit_notice.is_set():
                            raise ApiError('管理器窗口不可用', status=409)
                        self._send_json(200, {'opened': server_ref.window.open()})
                    elif parsed.path == '/api/system/shutdown':
                        server_ref.controller.stop_managed_proxies()
                        try:
                            self._send_json(200, {'stopping': True})
                        finally:
                            server_ref.controller.request_shutdown()
                    else:
                        with server_ref.controller.changing():
                            self._route_post(parsed.path, body)
                except ApiError as exc:
                    self._send_json(exc.status, {'error': exc.message})
                except Exception as exc:
                    logging.exception('API POST error')
                    self._send_json(500, {'error': str(exc)})

            def _route_get(self, path: str, qs: dict[str, list[str]]):
                if path == '/api/system/exit-notice':
                    self._send_json(200, {'closing': server_ref.controller.exit_notice.wait(5)})
                    return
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
                    'agent/refresh-pair': lambda: ctrl.refresh_agent_pair(inst_id),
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

    def is_alive(self):
        return self._thread.is_alive()

    def close(self):
        if self.is_alive():
            self._httpd.shutdown()
            self._thread.join(timeout=3)
        self._httpd.server_close()
