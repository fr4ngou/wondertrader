"""同机 Proxy 进程的受管启停。实例归配对私有目录，窗口重开可继续读写控制收据。"""
from contextlib import closing, contextmanager
import errno
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from uuid import UUID, uuid4

from proxy.manifest import PairManifestChanged


ENTRY = Path(__file__).resolve().parents[1] / 'qmt_proxy.py'


def _regular(path):
    """已有控制文件必须是本目录的普通文件；Windows 联接同样属于重解析点。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise ValueError('控制文件必须是实例目录中的普通文件')


def _control_root(pair):
    root = pair / '.manager'
    root.mkdir(exist_ok=True, mode=0o700)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise ValueError('控制目录必须位于本配对内')
    return root


@contextmanager
def _lease(path, *, token=None):
    """进程退出即释放的独占锁。带身份的状态锁等待短暂的状态读者。"""
    _regular(path)
    with path.open('a+b') as file:
        try:
            if os.name == 'nt':
                import msvcrt
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_LOCK if token is not None else msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file.fileno(), fcntl.LOCK_EX if token is not None else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            yield False
        else:
            if token is not None:
                # Windows 锁住第一个字节，状态读者可从第二个字节读取本次身份。
                file.truncate(1)
                file.write(token.encode('ascii'))
                file.flush()
            yield True


def _owner_db(root, timeout):
    # 单独的 SQLite 锁文件。状态读者可以同时取共享锁，不会互相误报为活动进程。
    path = root / 'owner.sqlite3'
    _regular(path)
    return sqlite3.connect(path, timeout=timeout, isolation_level=None)


def _busy(error):
    code = getattr(error, 'sqlite_errorcode', None)
    if code is None:  # Python 3.10 尚未提供 sqlite_errorcode。
        return str(error) in ('database is locked', 'database table is locked')
    return code & 0xff in (5, 6)


def _load(path):
    _regular(path)
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}


def _save(path, data, *, private=False):
    _regular(path)
    temp = path.with_name(str(uuid4()) + '.tmp')
    try:
        if private:
            from proxy.identity import new_file
            new_file(temp, json.dumps(data, ensure_ascii=True).encode('utf8'))
        else:
            with temp.open('x', encoding='utf8') as file:
                json.dump(data, file, ensure_ascii=True)
        # Windows 普通读者短时持有未授删除共享的句柄；只重试这种替换冲突。
        deadline = time.monotonic() + 2
        while True:
            try:
                os.replace(temp, path)
                return
            except PermissionError as exc:
                if getattr(exc, 'winerror', None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(.02)
    finally:
        temp.unlink(missing_ok=True)


def _generation(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError('实例启动身份无效')
    return value


def _current_snapshot(path, runtime):
    """只接受本次启动、同一进程在最近 20 秒内发布的观测。"""
    if runtime.get('state') != 'ready' or not runtime.get('pid'):
        return {}
    try:
        control = _generation(runtime.get('public_control'))
        snapshot = _load(path)
        if (isinstance(snapshot, dict) and snapshot.get('control_id') == control
                and snapshot.get('pid') == runtime['pid']
                and type(snapshot.get('published_at_ms')) is int
                and 0 <= time.time_ns() // 1_000_000 - snapshot['published_at_ms'] <= 20_000):
            return snapshot
    except (ValueError, OSError):
        pass
    return {}


def current_activity(pair, runtime):
    return _current_snapshot(Path(pair) / 'client-activity.json', runtime)


class ProxyOwner:
    """serve 在接触 SHM 前持锁，完成 gRPC、回报及 SHM 清理后才交回所有权。"""

    def __init__(self, pair, public_dir, generation=None, *, publish_starting=True):
        self.root = _control_root(pair)                  # 当前私有配对所有的管理目录。
        self.generation = _generation(generation) if generation else str(uuid4())  # 本次启动身份。
        self.run = dict(generation=self.generation, pid=os.getpid(), state='starting',
                        public_dir=str(Path(public_dir).resolve()) if public_dir else None)
        self.receipt = self.root / 'process.json'        # 当前代实际状态；不携带凭据。
        self.stop_request = self.root / ('stop-' + self.generation)
        self.lock = None  # 本配对独占事务；进程异常退出由内核释放。
        self.publish_starting = publish_starting

    def __enter__(self):
        self.lock = _owner_db(self.root, 1)
        try:
            # 短时等待只用于避开 UI 正在读取的状态；整个运行期独占本配对。
            self.lock.execute('BEGIN EXCLUSIVE')
            if self.publish_starting:
                _save(self.receipt, self.run)
        except BaseException as exc:
            self.lock.close()
            if isinstance(exc, sqlite3.OperationalError) and _busy(exc):
                raise RuntimeError('此配对已由另一个 Proxy 持有') from exc
            raise
        return self

    def publish(self, state, **fields):
        self.run.update(state=state, **fields)
        _save(self.receipt, self.run)

    @contextmanager
    def watch_stop(self, shutdown):
        """独立等待私有关闭收据；启动中提交的关闭请求也归原代处理。"""
        end = threading.Event()

        def watch():
            while not end.is_set():
                if self.stop_request.is_file():
                    try:
                        self.publish('stopping')
                    finally:
                        shutdown()
                    return
                end.wait(.5)

        thread = threading.Thread(target=watch, name='proxy-stop-receipt', daemon=True)
        thread.start()
        try:
            yield
        finally:
            end.set()
            thread.join()

    def __exit__(self, exc_type, exc, trace):
        try:
            state = 'faulted' if exc_type and exc_type is not KeyboardInterrupt else 'closed'
            self.publish(state, error=exc_type.__name__ if state == 'faulted' else None)
            self.stop_request.unlink(missing_ok=True)
        finally:
            self.lock.close()


class ProxyRuntime:
    """本机管理端只向持有本配对的具体进程代发送停止请求，从不凭 PID 结束进程。"""

    START_TIMEOUT_SECONDS = 10.0
    START_READY_TIMEOUT_SECONDS = 30.0
    FAILED_SWITCH_RELEASE_SECONDS = 5.0

    def __init__(self, pair_directory, public_status_dir=None, *, registered_manifest=None):
        self.pair = Path(pair_directory).resolve(strict=True)
        self.public_dir = (Path(public_status_dir).resolve() if public_status_dir is not None
                           else self.pair.with_name(self.pair.name + '-status'))
        if self.pair == self.public_dir or self.pair in self.public_dir.parents or self.public_dir in self.pair.parents:
            raise ValueError('公开状态目录须与私有配对目录分开')
        self.root = self.pair / '.manager'             # 生命周期与这一个配对绑定。
        self.log_file = self.root / 'proxy.log'        # 只写本机私有目录。
        self.last_child = None                        # 本窗口启动时可直接观察早退；其他窗口依赖实例锁。
        self._registered_manifest = registered_manifest

    def _snapshot(self):
        file = self.root / 'process.json'
        if not self.root.exists():
            return False, {}
        _control_root(self.pair)
        probe = _owner_db(self.root, 0)
        try:
            probe.execute('BEGIN')
            probe.execute('SELECT count(*) FROM sqlite_master').fetchone()
            return False, _load(file)
        except sqlite3.OperationalError as exc:
            if not _busy(exc):
                raise
            return True, _load(file)
        finally:
            probe.close()

    @contextmanager
    def maintain_pair(self):
        """在修改配对期间阻止受管和独立启动的 Proxy 读取中间状态。"""
        root = _control_root(self.pair)
        with closing(_owner_db(root, 1)) as db:
            try:
                db.execute('BEGIN EXCLUSIVE')
            except sqlite3.OperationalError as exc:
                if _busy(exc):
                    raise RuntimeError('请先停止当前 Proxy 再更新配对') from exc
                raise
            yield root

    def status(self):
        if self.last_child is not None and self.last_child.poll() is not None:
            self.last_child = None
        active, record = self._snapshot()
        state = record.get('state', 'unknown') if active else 'stopped'
        if not active and record and record.get('state') != 'closed':
            state = 'faulted'
        if not active and record.get('state') == 'closed' and self.last_child is not None:
            # Windows venv 启动器可能比服务端晚释放重定向日志句柄。
            state = 'stopping'
        generation = record.get('generation')
        if active and (state == 'closed' or generation and (self.root / ('stop-' + _generation(generation))).is_file()):
            state = 'stopping'
        descriptions = {'ready': 'Proxy 已监听', 'starting': 'Proxy 启动中', 'stopping': '正在等待本代资源关闭',
                        'stopped': 'Proxy 已停止', 'faulted': '上次运行异常结束，请查看私有日志',
                        'unknown': 'Proxy 已持锁，正在核对启动身份', 'closed': '资源已关闭，正在交回实例锁'}
        result = dict(state=state, pid=record.get('pid') if active else None, components={},
                      detail=descriptions.get(state, descriptions['unknown']), generation=generation,
                      public_dir=record.get('public_dir') or str(self.public_dir), log_file=str(self.log_file),
                      trade_mode_scope=record.get('trade_mode_scope') if active else None,
                      active_trade_route=record.get('trade_route') if active else None,
                      last_error=record.get('error'),
                      public_control=record.get('public_control') if active and state == 'ready' else None,
                      endpoint=record.get('endpoint') if active and state == 'ready' else None)
        control = result['public_control']
        if state == 'ready' and record.get('public_dir'):
            published_ms = 0
            try:
                node = Path(record['public_dir']) / _generation(control) / 'status.json'
                publication = _current_snapshot(node, result)
                if (publication.get('schema') == 'guanheng.wt-runtime-status.v1'
                        and publication.get('configuration_sha256') == record.get('digest')
                        and isinstance(publication.get('components'), dict)):
                    result['components'] = publication['components']
                    published_ms = publication['published_at_ms']
            except ValueError:
                pass
            activity = current_activity(self.pair, result)
            link = activity.get('agent_link')
            if (link in ('starting', 'ready', 'faulted')
                    and (activity['published_at_ms'] > published_ms or 'qmt_agent_link' not in result['components'])):
                result['components']['qmt_agent_link'] = dict(
                    state=link, ready=link == 'ready', pending=link == 'starting', forced=False)
                result['detail'] = 'Proxy 已监听，握手状态来自本机进程快照'
            elif 'qmt_agent_link' not in result['components']:
                result['detail'] = 'Proxy 已监听，暂无有效的 Agent 状态快照，请检查 Proxy 日志'
        return result

    def _spawn(self, generation, manifest_digest):
        cmd = [sys.executable, '-I', '-B', str(ENTRY), 'serve', '--pair', str(self.pair),
               '--run-id', generation, '--public-status-dir', str(self.public_dir)]
        if manifest_digest is not None:
            cmd.extend(['--pair-manifest-sha256', manifest_digest])
        _regular(self.log_file)
        with self.log_file.open('ab') as log:
            return subprocess.Popen(cmd, cwd=self.pair, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
                                    start_new_session=os.name != 'nt')

    @contextmanager
    def _command(self):
        _control_root(self.pair)
        deadline = time.monotonic() + 10  # 与新进程确认启动所有权的预算一致。
        while True:
            with _lease(self.root / 'command.lock') as acquired:
                if acquired:
                    yield
                    return
            if time.monotonic() >= deadline:
                raise TimeoutError('本实例正在处理另一项启停操作，请刷新状态')
            time.sleep(.05)

    def _ensure_route_confirmed(self):
        from proxy import trade_route
        cur = trade_route.read_route(self.pair)
        if cur and cur.get('switch_state', 'committed') != 'committed':
            raise RuntimeError('上次交易路由切换未确认完成，请先重新执行路由切换确认目标模式后再启动 Proxy')

    def _verify_start_pair(self):
        from . import install
        from proxy.manifest import verify_manifest
        expected = self._registered_manifest(self.pair) if self._registered_manifest is not None else None
        try:
            (self.root / 'pair-refresh-pending').lstat()
        except FileNotFoundError:
            pass
        else:
            with self.maintain_pair() as root:
                install.recover_pair_refresh(self.pair, root, expected=expected)
        if expected is None:
            digest = install.digest((self.pair / 'pair.json').read_bytes())
            verify_manifest(self.pair, expected_digest=digest)
            return digest
        return install.digest(install.verify_registered_pair(self.pair, self.root, expected))

    @contextmanager
    def checked_pair(self):
        """与启停串行，在操作已登记配对前完成中断恢复和身份核验。"""
        with self._command():
            yield self.pair, self._verify_start_pair()

    def start(self):
        with self._command():
            manifest_digest = self._verify_start_pair()
            self._ensure_route_confirmed()
            return self._start(manifest_digest=manifest_digest)

    def _start(self, *, generation=None, require_ready=False, expected_route=None, timeout_seconds=None,
               manifest_digest=None):
        if not require_ready:
            running, _ = self._snapshot()
            if running:
                return self.status()
        if self.last_child is not None:
            # 旧服务已交回独占锁，还要收回本窗口持有的进程句柄再替换它。
            try:
                self.last_child.wait(timeout=10)
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError('上次启动器仍在退出，请刷新后重试') from exc
            self.last_child = None
        generation = generation or str(uuid4())
        child = self.last_child = self._spawn(generation, manifest_digest)
        # 普通启动等所有权交接（10s）；路由切换需等待冷启动/gRPC/账本初始化及上报目标路由（默认 30s）。
        wait_seconds = (
            float(timeout_seconds) if timeout_seconds is not None
            else float(self.START_READY_TIMEOUT_SECONDS if require_ready else self.START_TIMEOUT_SECONDS)
        )
        deadline = time.monotonic() + wait_seconds
        while True:
            value = self.status()
            exitcode = child.poll()
            if exitcode is not None:
                value = self.status()  # 退出收据可能在上一次读取之后才发布。
            if value['generation'] == generation and value.get('last_error') == 'PairManifestChanged':
                raise PairManifestChanged('Proxy 启动时配对清单已变化，请核对实例配对后重试')
            if not require_ready:
                if value['generation'] == generation and value['pid'] is not None:
                    return value
            else:
                if (value['generation'] == generation
                        and value.get('state') == 'ready'
                        and value['pid'] is not None
                        and (expected_route is None or value.get('active_trade_route') == expected_route)):
                    return value
                if value['generation'] == generation and value.get('state') == 'faulted':
                    raise RuntimeError('Proxy 切换路由启动失败，请查看 ' + str(self.log_file))
            if exitcode is not None:
                if not require_ready and value['pid'] is not None:
                    return value  # 同时直接运行 serve，真正的锁持有人胜出。
                if require_ready:
                    value = self.status()
                    if (value['generation'] == generation
                            and value.get('state') == 'ready'
                            and value['pid'] is not None
                            and (expected_route is None or value.get('active_trade_route') == expected_route)):
                        return value
                    if value['pid'] is None or value['generation'] != generation:
                        raise RuntimeError('Proxy 启动失败，请查看 ' + str(self.log_file))
                elif exitcode or value['generation'] == generation:
                    raise RuntimeError('Proxy 启动失败，请查看 ' + str(self.log_file))
            if time.monotonic() >= deadline:
                msg = 'Proxy 尚未就绪确认目标路由，请刷新状态并查看 ' if require_ready else 'Proxy 尚未确认启动，请刷新状态并查看 '
                raise TimeoutError(msg + str(self.log_file))
            time.sleep(.05)

    def stop(self):
        with self._command():
            return self._stop()

    def _stop(self, expected_generation=None):
        active, record = self._snapshot()
        if not active:
            return self.status()
        generation = _generation(record.get('generation'))
        if expected_generation is not None and generation != expected_generation:
            raise RuntimeError('Proxy 已重新启动，请核对当前实例后重试')
        marker = self.root / ('stop-' + generation)
        _regular(marker)
        marker.touch(exist_ok=True)
        # 停止为异步操作，UI 可继续观察。有在途 RPC 时允许它沿配对预算结束。
        return self.status()

    def _shutdown_budget(self):
        cfg = _load(self.pair / 'proxy.json')
        return cfg['rpc_timeout_seconds'] + max(cfg['channel']['io_seconds'], cfg['channel']['connect_seconds']) + 5

    def stop_and_wait(self, generation):
        """等待已确认的运行代正常结束，超时交回界面，由操作人核实。"""
        expected = _generation(generation)
        with self._command():
            deadline = time.monotonic() + self._shutdown_budget()
            state = self._stop(expected)
            while True:
                if state['generation'] != expected:
                    raise RuntimeError('Proxy 运行身份已变化，请核对当前实例后重试')
                if state['state'] == 'stopped':
                    return state
                if state['state'] == 'faulted' and not state['pid']:
                    raise RuntimeError('Proxy 异常结束，请检查私有日志')
                if time.monotonic() >= deadline:
                    raise TimeoutError('Proxy 仍在释放资源，请查看运行状态或私有日志')
                time.sleep(.1)
                state = self.status()

    def restart(self):
        """只等本次捕获的旧代交还资源；同时从命令行启动的新代不会被停止。"""
        with self._command():
            manifest_digest = self._verify_start_pair()
            self._ensure_route_confirmed()
            old = self._stop()
            if old['state'] in ('stopped', 'faulted') and old['pid'] is None:
                return self._start(manifest_digest=manifest_digest)
            # 停服需允许已有 RPC 排空，再等待 SHM 线程的 I/O 和服务端释放句柄。
            deadline = time.monotonic() + self._shutdown_budget()
            while True:
                active, record = self._snapshot()
                if not active:
                    return self._start(manifest_digest=manifest_digest)
                if record.get('generation') != old['generation']:
                    return self.status()
                if time.monotonic() >= deadline:
                    raise TimeoutError('旧 Proxy 仍在释放资源，请查看私有日志并刷新状态')
                time.sleep(.1)

    def reset_paper_account(self, parameters, expected_generation, verify_selection):
        """只在选中的配对完全停机时归档并重置本地账本，直接启动的 serve 也争用同一实例锁。"""
        from contextlib import closing
        from proxy.manifest import verify_manifest
        from proxy.paper_ledger import reset_offline
        with self._command():
            verify_selection()
            if self.status()['state'] not in ('stopped','faulted'):
                raise ValueError('请先停止策略和 Proxy，再重置仿真账户')
            with closing(_owner_db(self.root, 0)) as owner:
                try:
                    owner.execute('BEGIN EXCLUSIVE')
                except sqlite3.OperationalError as exc:
                    if _busy(exc):
                        raise ValueError('请先停止策略和 Proxy，再重置仿真账户') from exc
                    raise
                verify_manifest(self.pair)
                profile = _load(self.pair/'proxy.json')['channel']['profile']
                return reset_offline(self.pair, profile, parameters, expected_generation, self.root)

    def _wait_stopped(self, expected_generation: str):
        deadline = time.monotonic() + self._shutdown_budget()
        while True:
            active, record = self._snapshot()
            if not active:
                return
            if record.get('generation') != expected_generation:
                raise RuntimeError('旧 Proxy 运行身份已变化，请刷新状态后重试')
            if time.monotonic() >= deadline:
                raise TimeoutError('旧 Proxy 仍在释放资源，请查看私有日志并刷新状态')
            time.sleep(.1)

    def switch_trade_route(self, mode, paper_broker=None):
        """两阶段切换交易路由（local_paper <-> qmt_counter），失败后不自动切入未确认路由。"""
        from proxy import paper_config, trade_route
        from proxy.manifest import verify_manifest
        if mode not in trade_route.ROUTE_MODES:
            raise ValueError(f'不支持的交易路由模式: {mode!r}')
        with self._command():
            manifest_digest = self._verify_start_pair()
            profile = _load(self.pair / 'proxy.json')['channel']['profile']
            if trade_route.is_legacy_paper_only(profile):
                raise ValueError('旧版纯本地仿真配对不支持切换柜台路由，请新建双模式业务实例')
            if not (profile.get('trade_binding') or {}).get('binding_id'):
                raise ValueError('交易路由需要已配置交易绑定')
            current = trade_route.read_route(self.pair)
            if paper_broker is None and current is not None:
                paper_broker = current['paper_broker']
            if paper_broker is not None and not isinstance(paper_broker, dict):
                raise ValueError('仿真账户配置必须为对象')
            paper_broker = trade_route.normalize_paper_broker(paper_broker)
            if mode == 'local_paper':
                paper_config.validate_runtime_paper(profile, paper_broker)
            active, _ = self._snapshot()
            if not active:
                route = trade_route.write_route(
                    self.pair, mode, paper_broker=paper_broker, updated_at_ms=int(time.time() * 1000)
                )
                try:
                    status = self.status()
                except Exception:
                    status = {'state': 'stopped', 'pid': None}
                return {'route': route, 'status': status}

            old = self._stop()
            if old.get('state') not in ('stopped', 'faulted') or old.get('pid') is not None:
                self._wait_stopped(old['generation'])

            verify_manifest(self.pair, expected_digest=manifest_digest)
            next_gen = str(uuid4())
            trade_route.begin_switch(
                self.pair, mode, paper_broker=paper_broker, pending_generation=next_gen,
                updated_at_ms=int(time.time() * 1000),
            )
            try:
                status = self._start(generation=next_gen, require_ready=True, expected_route=mode,
                                     manifest_digest=manifest_digest)
                if status.get('state') != 'ready' or status.get('active_trade_route') != mode:
                    raise TimeoutError(f'Proxy 尚未就绪确认目标路由 {mode}（当前状态: {status.get("state")}）')
                route = trade_route.commit_switch(self.pair, updated_at_ms=int(time.time() * 1000))
                return {'route': route, 'status': status}
            except PairManifestChanged:
                # 旧路由仍受切换栅栏保护。此目录已不是选中的配对，不能向它发停止请求或更新路由。
                raise
            except Exception as exc:
                try:
                    stop_marker = self.root / ('stop-' + next_gen)
                    _regular(stop_marker)
                    stop_marker.touch(exist_ok=True)
                    self._stop()
                except Exception:
                    pass
                if self.last_child is not None and self.last_child.poll() is None:
                    self.last_child.terminate()
                    try:
                        self.last_child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.last_child.kill()
                        self.last_child.wait(timeout=2)
                    self.last_child = None
                # Windows 下 venv 启动器可能派生独立解释器 PID 持锁；短暂轮询等待新代释放独占锁。
                release_deadline = time.monotonic() + float(self.FAILED_SWITCH_RELEASE_SECONDS)
                while time.monotonic() < release_deadline:
                    try:
                        active_rem, rec_rem = self._snapshot()
                    except Exception:
                        break
                    if not active_rem or rec_rem.get('generation') != next_gen:
                        break
                    time.sleep(.05)
                try:
                    trade_route.fail_switch(self.pair, error=str(exc), updated_at_ms=int(time.time() * 1000))
                except Exception:
                    pass
                raise

    def autostart_enabled(self):
        from .autostart import enabled
        return enabled(self.pair, self.public_dir)

    def set_autostart(self, enabled):
        from .autostart import configure
        configure(self.pair, self.public_dir, enabled)


def start_cli():
    import argparse
    parser = argparse.ArgumentParser(description='登录后启动已有 Proxy 实例')
    parser.add_argument('--pair', required=True)
    parser.add_argument('--public-status-dir')
    args = parser.parse_args()
    return ProxyRuntime(args.pair, args.public_status_dir).start()
