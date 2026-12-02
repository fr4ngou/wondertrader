"""独立受管采集子服务：直接WinSHM→原生DataKit，控制文件仅在QMT外使用。"""
from __future__ import annotations

# 原生发行包包含同一源码闭包；-I启动不依赖工作目录或PYTHONPATH。
import sys
from pathlib import Path
_PACKAGE_ROOT = Path(__file__).resolve().parents[1]
_RELEASE_ROOT = _PACKAGE_ROOT.parent
if not __package__:
    # 直接脚本才装配独立发行路径；按包导入helper保留宿主的SDK解析及模块身份。
    for _root in (_RELEASE_ROOT, _PACKAGE_ROOT, _RELEASE_ROOT/'connectors/qmt_shm/agent', _RELEASE_ROOT/'connectors/qmt_shm/host'):
        if str(_root) not in sys.path:
            sys.path.insert(0, str(_root))

import argparse
import base64
import hashlib
import json
import math
import os
import re
import stat
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import partial
from traceback import extract_tb
from uuid import UUID
from integrations.guanheng.quote_collection import QuoteCollection
from integrations.guanheng.collection_coverage import CollectionCoverage
from integrations.guanheng.collection_projection import publish_projection

# 配置/启动失败进入新的服务收尾阶段；外层原启动/停止D仍有最终Job终止权。
# 正常控制停止只使用父进程发来的原绝对D，不使用此回退预算。
_FAILED_SERVICE_CLOSE_SECONDS = 5.0
_ACTIVE_SERVICE = None
_MINUTE_TIMING = ContextVar('minute_recovery_timing', default=None)


class MinuteRecoveryTiming:
    """在线程内收集一次补数的阶段，完成后合成一条受管日志。"""
    def __init__(self, clock=time.monotonic, wall_clock=time.time):
        self.clock = clock  # 单调时钟用于相对时间，不因校时改变业务。
        self.start = clock()  # 本轮单调起点，秒。
        self.utc_ms = round(wall_clock() * 1000)  # 本轮 UTC epoch 毫秒，用于与来源流水对时。
        self.stages = []  # 本轮固定数量的阶段及相对毫秒，不保留历史。
        self.symbol = '-'  # 已派发证券，未派发为 -。
        self.day = '-'  # 已派发证券的北京时间交易日，未派发为 -。
        self.outcome = 'idle'  # 处理结果或等待原因。
        self.reason = '-'  # 失败的固定原因，无异常时为 -。
        self.retry_ms = 0  # 再次允许补数前的毫秒数，0 表示没有登记等待。
        self.ready_delay_ms = 0  # 重试到期到真正派发的毫秒数，新任务为 0。

    @contextmanager
    def phase(self, name):
        start = self.clock()
        index = len(self.stages)
        self.stages.append(None)
        try:
            yield
        except Exception as error:
            if self.reason == '-':
                kind = type(error).__name__
                if kind == 'SourcePending':
                    message = str(error)
                    if message.endswith(' deadline') or 'after deadline' in message:
                        self.reason = 'deadline'
                    elif message in ('retained original history observation pending', 'original source request pending'):
                        self.reason = 'reply_pending'
                    else:
                        self.reason = 'source_pending'
                elif kind == 'SourcePreparationBudget':
                    self.reason = 'source_budget'
                else:
                    self.reason = 'operation_failed'
            raise
        finally:
            offset = round((start - self.start) * 1000)
            elapsed = round((self.clock() - start) * 1000)
            self.stages[index] = f'{name}:{offset}:{elapsed}'

    @contextmanager
    def active(self):
        token = _MINUTE_TIMING.set(self)
        try:
            yield
        finally:
            _MINUTE_TIMING.reset(token)

    @staticmethod
    def detail(phase):
        timing = _MINUTE_TIMING.get()
        return timing.phase(phase) if timing is not None else nullcontext()

    def emit(self, *, queued=0, retries=0, always=False, slow_seconds=0.):
        elapsed = round((self.clock() - self.start) * 1000)
        if not always and elapsed < slow_seconds * 1000:
            return
        # 父进程解析固定字段并有界落盘，子进程不直接写诊断文件。
        try:
            print(f'GH_MINUTE_TIMING {self.utc_ms} {elapsed} {self.symbol} {self.day} {self.outcome} {self.reason} '
                  f'{queued} {retries} {self.retry_ms} {self.ready_delay_ms} '
                  f'{",".join(self.stages) or "-"}', file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # 诊断管道故障不改变补齐或实时采集。

    @classmethod
    @contextmanager
    def operation(cls, phase, *, symbol='-', day='-', slow_seconds=0.):
        timing = cls()
        timing.symbol, timing.day = symbol, day
        timing.outcome = 'complete'
        try:
            with timing.phase(phase):
                yield
        except BaseException as error:
            timing.outcome = 'pending' if type(error).__name__ == 'SourcePending' else 'failed'
            raise
        finally:
            timing.emit(always=timing.outcome != 'complete', slow_seconds=slow_seconds)


class _ServiceResources:
    """进程内持有整个未收束实例，Writer存活期间目录锁始终存活。"""
    def __init__(self):
        self.collection = None
        self.ownership = None
        self.maintenance = None  # 与原管理线程同寿命，保留未确认关闭的原生Reader/补缺owner。


def _need(value):
    if not value:
        raise ValueError('invalid quote collection service input')


def _sha(value):
    _need(type(value) is str and re.fullmatch(r'[0-9a-f]{64}', value) is not None)
    return value


def _path(value):
    _need(type(value) is str and 0 < len(value) <= 8192 and '\x00' not in value)
    path = Path(value)
    _need(path.is_absolute() and '..' not in path.parts)
    return path


def _inspect(path, directory=False):
    for item in reversed((path, *path.parents)):
        info = item.lstat()
        _need(not stat.S_ISLNK(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400)
        _need(stat.S_ISDIR(info.st_mode) if item != path or directory else stat.S_ISREG(info.st_mode))
    return info


def _read(path, maximum, expected=None):
    before = _inspect(path)
    _need(0 < before.st_size <= maximum)
    with path.open('rb') as stream:
        opened = os.fstat(stream.fileno())
        _need((opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) ==
              (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns))
        # 按观察到的文件长度加一字节分配读取缓冲，避免小收据按max_bytes预分配8MiB。
        raw = stream.read(min(before.st_size + 1, maximum + 1))
        after = os.fstat(stream.fileno())
    final = _inspect(path)
    identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    _need(len(raw) == before.st_size and identity(after) == identity(opened) == identity(final))
    if expected is not None:
        _need(hashlib.sha256(raw).hexdigest() == _sha(expected))
    return raw


def _json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            _need(key not in result)
            result[key] = value
        return result
    def invalid(_value):
        raise ValueError('nonfinite collection input')
    value = json.loads(raw.decode('utf8'), object_pairs_hook=unique, parse_constant=invalid)
    _need(type(value) is dict)
    return value


def _fields(value, names):
    _need(type(value) is dict and set(value) == set(names.split()))


def _configuration(path, expected):
    value = _json(_read(path, 65536, expected))
    _need(type(value) is dict and set(value)-{'maintenance','publish_current_day'} == set('schema connection native archive_session status_interval_seconds'.split()))
    _need(type(value.get('publish_current_day',False)) is bool)
    if 'maintenance' in value:
        _fields(value['maintenance'], 'path sha256')
        _read(_path(value['maintenance']['path']), 16777216, value['maintenance']['sha256'])
    _need(value['schema'] == 'qmt.quote-collector.v1')
    connection, native = value['connection'], value['native']
    _need(type(connection) is dict and set(connection) in (
        {'path', 'sha256', 'secret_env'},
        {'path', 'sha256', 'secret_env', 'secret_encoding'}))
    _fields(native, 'configuration configuration_sha256 directory session_library_sha256')
    _need(type(connection['secret_env']) is str and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}', connection['secret_env']))
    settings = _json(_read(_path(connection['path']), 2097152, connection['sha256']))
    _need('secret' not in settings)
    # 唯一的秘密注入发生在子进程；argv、状态和控制收据均不含秘密。
    encoding = connection.get('secret_encoding', 'utf8')
    _need(encoding in ('utf8', 'base64'))
    encoded_secret = os.environ[connection['secret_env']]
    settings['secret'] = (base64.b64decode(encoded_secret.encode('ascii'), validate=True)
                          if encoding == 'base64' else encoded_secret.encode('utf8'))
    from guanheng_qmt_shm_agent.quote_stream_contract import validate_settings
    settings = validate_settings(settings)
    config_path = _path(native['configuration'])
    native_raw = _read(config_path, 2097152, native['configuration_sha256'])
    config = _json(native_raw)
    writer = config.get('writer')
    _need(type(writer) is dict and writer.get('module') == 'WtDataStorageLifecycle')
    # 薄宿主工作目录由托管器决定，基础资料和数据根必须显式绝对定位。
    root = _path(writer.get('path'))
    files = config.get('basefiles')
    _need(type(files) is dict and {'session', 'commodity', 'contract'} <= set(files))
    for entry in files.values():
        _path(entry)
    if config.get('allday') is not True:
        _path(config.get('statemonitor'))
    directory = _path(native['directory']); _inspect(directory, True)
    _read(directory/'GuanhengDataKitSession.dll', 67108864, native['session_library_sha256'])
    interval = value['status_interval_seconds']
    _need(type(interval) in (int, float) and .1 <= interval <= 60 and math.isfinite(interval))
    sid = value['archive_session']
    _need(sid is None or type(sid) is str and re.fullmatch(r'[A-Za-z0-9_-]{1,15}', sid))
    return value, settings, native_raw, directory, root


class _WriterOwnership:
    """同一受管采集入口的协作单写者锁；导入及其他Writer另按部署交接。"""
    def __init__(self, root):
        self.stream = None
        root.mkdir(parents=True, exist_ok=True)
        _inspect(root, True)
        target = root/'.qmt-collection-owner.lock'
        if target.exists():
            _inspect(target)
        stream = target.open('a+b')
        try:
            if os.fstat(stream.fileno()).st_size == 0:
                stream.write(b'0'); stream.flush()
            stream.seek(0)
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            self.stream = stream
        except BaseException:
            stream.close()
            raise
    def close(self):
        if self.stream is not None:
            # 关闭句柄释放同一byte-range lock，保留锁文件供下次实例使用。
            self.stream.close(); self.stream = None


def _stop(path, control_id):
    try:
        value = _json(_read(path/'stop.json', 4096))
    except FileNotFoundError:
        return None
    _fields(value, 'schema control_id deadline')
    _need(value['schema'] == 'qmt.quote-collector-stop.v1' and value['control_id'] == control_id)
    deadline = value['deadline']
    _need(type(deadline) in (int, float) and math.isfinite(deadline))
    return float(deadline)


def _diagnostic_error(error):
    """采集协议使用固定异常类别和 0–99999 的错误号，缺失值编码为 -。"""
    kind = next(kind.__name__ for kind in (
        PermissionError, FileNotFoundError, FileExistsError, TimeoutError, BrokenPipeError,
        ConnectionError, OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError,
        KeyError, TypeError, RuntimeError, Exception) if isinstance(error, kind))
    try:
        codes = (getattr(error, 'errno', None), getattr(error, 'winerror', None))
    except Exception:
        codes = (None, None)
    errno, winerror = (str(code) if type(code) is int and 0 <= code <= 99999 else '-' for code in codes)
    return kind, errno, winerror


def _maintenance_diagnostic(stage, error=None):
    try:
        reason = ''
        if error is not None:
            kind, errno, winerror = _diagnostic_error(error)
            reason = f' {kind} {errno} {winerror}'
        print(f'GH_MINUTE_MAINTENANCE {stage}{reason}', file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def serve(configuration, configuration_sha256, control_directory, control_id):
    """管理线程独占collection；没有默认业务寿命，停止由原父控制D驱动。"""
    global _ACTIVE_SERVICE
    _need(str(UUID(control_id)) == control_id and control_directory.name == control_id)
    _sha(configuration_sha256)
    from guanheng_qmt_shm.private_files import create_private_directory, write_private_new
    # 全局强引用覆盖失败返回至父Job最终收口的窗口，避免仍有Writer时释放目录锁。
    _need(_ACTIVE_SERVICE is None)
    resources = _ServiceResources()
    _ACTIVE_SERVICE = resources
    collection = ownership = maintenance = None
    directory_created = False
    stop_deadline = None
    stage, error = 'configuration', None
    failures = []
    failure_snapshot = None
    def startup_phase(code):
        try:
            publish('startup.json', dict(schema='qmt.quote-collector-startup.v1', control_id=control_id,
                configuration_sha256=configuration_sha256, pid=os.getpid(), stage=code,
                observed_wall_time=time.time()), True)
        except (OSError, ValueError) as exception:
            print(f'quote collection startup diagnostic failed stage={code} type={type(exception).__name__}',
                  file=sys.stderr, flush=True)

    def remember_failure(code, exception):
        nonlocal error
        error = error or code
        winerror = getattr(exception, 'winerror', None)
        failures.append(dict(
            stage=code, exception_kind=type(exception).__name__,
            winerror=winerror if type(winerror) is int and 0 <= winerror <= 65535 else None,
            frames=[dict(file=Path(frame.filename).name, function=frame.name, line=frame.lineno)
                    for frame in extract_tb(exception.__traceback__, limit=-8)]))
    publish = partial(publish_projection, control_directory)
    projection_errors = {}
    last_maintenance_content = None

    def publish_observation(name, snapshot):
        nonlocal last_maintenance_content
        # 状态文件可重建。写失败保留旧快照，采集和其余文件继续，下一周期自然重试。
        try:
            value = snapshot()
            content = None
            if name == 'minute-maintenance.json':
                # 只忽略顶层发布时间。逐证券观测时间和所有进度字段仍参与比较。
                content = {key: item for key, item in value.items() if key != 'observed_at'}
                if (content == last_maintenance_content and name not in projection_errors
                        and (control_directory / name).is_file()):
                    return
            publish(name, value, True)
            if content is not None:
                last_maintenance_content = content
        except Exception as exception:
            failure = _diagnostic_error(exception)
            if projection_errors.get(name) == failure:
                return
            projection_errors[name] = failure
            kind, errno, winerror = failure
            message = f'{name} failed {kind} {winerror} {errno}'
        else:
            if projection_errors.pop(name, None) is None:
                return
            message = f'{name} recovered'
        try:
            print(f'GH_COLLECTION_PROJECTION {message}', file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # 诊断输出不可写时仍由采集循环继续交付原行情。

    try:
        value, settings, native_raw, native_directory, data_root = _configuration(configuration, configuration_sha256)
        create_private_directory(control_directory); directory_created = True
        # Native读取本实例已验证的字节副本，部署文件随后被替换不会改变Writer模式/根。
        config_path = control_directory/'native-input.json'
        write_private_new(config_path, native_raw)
        stage = 'writer_ownership'
        startup_phase(stage)
        ownership = _WriterOwnership(data_root)
        resources.ownership = ownership
        stage = 'native_start'
        startup_phase(stage)
        config = _json(native_raw)
        contracts = _json(_read(_path(config['basefiles']['contract']), 16777216))
        products = {'STK': 'stock', 'ETF': 'etf', 'IDX': 'index'}
        native_types = {}
        for symbol in settings['symbols']:
            code, suffix = symbol.split('.')
            exchange = {'SH': 'SSE', 'SZ': 'SZSE', 'BJ': 'BSE'}[suffix]
            native_types[symbol] = products.get(contracts.get(exchange, {}).get(code, {}).get('product'), 'unknown')
        coverage = CollectionCoverage(settings['symbols'], native_types=native_types)
        collection = QuoteCollection(settings, config_path, native_directory, value['archive_session'], coverage=coverage)
        resources.collection = collection
        collection.start()
        descriptor = value.get('maintenance')
        maintenance_error = None
        stage = 'ready_publish'
        startup_phase(stage)
        publish('ready.json', dict(schema='qmt.quote-collector-ready.v1', control_id=control_id,
                pid=os.getpid(), configuration_sha256=configuration_sha256, listener_ready=True))
        stage = 'collection'
        next_status = 0.
        while True:
            stop_deadline = _stop(control_directory, control_id)
            if stop_deadline is not None:
                break
            collection.check_health()
            snapshot = collection.status()
            if (snapshot['error'] is not None or snapshot['receiver_failure'] == 'consumer_failed'
                    or snapshot['receiver_cleanup_failure'] is not None):
                failure_snapshot = snapshot
                raise RuntimeError('collection stopped on source consumer failure')
            now = time.monotonic()
            if now >= next_status:
                if descriptor is not None and maintenance is None:
                    from integrations.guanheng.collection_maintenance import MinuteCollectionMaintenance
                    try:
                        maintenance = MinuteCollectionMaintenance(_json(_read(_path(descriptor['path']), 16777216,
                            descriptor['sha256'])), coverage)
                        resources.maintenance = maintenance
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exception:
                        kind = type(exception).__name__
                        if maintenance_error != kind:
                            _maintenance_diagnostic('start_failed', exception)
                        maintenance_error = kind
                    else:
                        if maintenance_error is not None:
                            _maintenance_diagnostic('start_recovered')
                        maintenance_error = None
                stage = 'status_publish'
                with MinuteRecoveryTiming.operation('publish_status',
                                                    slow_seconds=value['status_interval_seconds']):
                    if value.get('publish_current_day',False):
                        from integrations.guanheng.current_day import publish_current_day_observation
                        publish_current_day_observation(collection,data_root,control_directory,
                            control_id=control_id,configuration_sha256=configuration_sha256)
                    publish_observation('status.json', lambda: dict(schema='qmt.quote-collector-status.v1', control_id=control_id,
                            pid=os.getpid(), configuration_sha256=configuration_sha256,
                            observed_wall_time=time.time(), collection=snapshot))
                    # 独立有界投影不改变原status/ready合同；源、接收和发布时刻分别保留。
                    publish_observation('coverage.json', lambda: dict(
                        schema='qmt.quote-collector-coverage.v1',  # 本代旁路只读投影，原状态格式保持。
                        control_id=control_id, pid=os.getpid(),  # 原采集子代身份，不是额外owner。
                        configuration_sha256=configuration_sha256,  # 固定本次原配置。
                        coverage=coverage.snapshot(time.time())))  # 每证券纯时间/计数，总8MiB。
                    if maintenance is not None:
                        publish_observation('minute-maintenance.json', maintenance.snapshot)
                stage = 'collection'
                next_status = now + value['status_interval_seconds']
            if maintenance is not None:
                stage = 'minute_maintenance'
                try:
                    # 历史请求已有独立认证与重试；实时行情断线期间仍可补其缺口。
                    progressed = maintenance.step(source_time_ms=snapshot['latest_source_time_ms'])
                    if progressed and maintenance.last_error_type:
                        _maintenance_diagnostic('step_recovered')
                        maintenance.last_error_type = None
                except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exception:
                    # 维护Reader失效仅影响维护；原Writer有独立的生命期检查。
                    kind = type(exception).__name__
                    if maintenance.last_error_type != kind:
                        _maintenance_diagnostic('step_failed', exception)
                    maintenance.last_error_type = kind
                    maintenance.next_step = time.monotonic() + maintenance.c['retry_seconds']
                stage = 'collection'
            next_step = getattr(maintenance, 'next_step', None)
            wait_seconds = 0. if (type(next_step) in (int, float) and next_step <= time.monotonic()) else .05
            if wait_seconds > 0.:
                if maintenance is not None and maintenance.completion is not None:
                    maintenance.completion.event.wait(wait_seconds)
                else:
                    time.sleep(wait_seconds)
    except BaseException as exception:
        remember_failure(stage, exception)
        if collection is not None and failure_snapshot is None:
            try:
                failure_snapshot = collection.status()
            except Exception as status_error:
                remember_failure('status_publish', status_error)
    finally:
        # 正常停止不另起预算；失败收尾保持强引用，外层Job拥有最终原截止。
        if maintenance is not None:
            try:
                maintenance.close()
                resources.maintenance = None
            except BaseException as exception:
                remember_failure('maintenance_close_unconfirmed', exception)
        if collection is not None:
            deadline = stop_deadline if stop_deadline is not None else time.monotonic() + _FAILED_SERVICE_CLOSE_SECONDS
            try:
                collection.close(deadline)
                if not collection.closed_complete or time.monotonic() >= deadline:
                    error = error or 'close_unconfirmed'
                if collection.status()['error'] is not None:
                    error = error or 'collection'
            except BaseException as exception:
                remember_failure('close_unconfirmed', exception)
        if ownership is not None and (collection is None or collection.closed_complete):
            try:
                ownership.close()
                resources.ownership = None
            except BaseException as exception:
                remember_failure('writer_ownership', exception)
        if (collection is None or collection.closed_complete) and resources.maintenance is None:
            _ACTIVE_SERVICE = None
        if directory_created and error is not None:
            try:
                primary = failures[0] if failures and failures[0]['stage'] == error else {}
                publish('failure.json', dict(schema='qmt.quote-collector-failure.v1',
                    control_id=control_id, pid=os.getpid(), configuration_sha256=configuration_sha256,
                    stage=error, exception_kind=primary.get('exception_kind'),
                    winerror=primary.get('winerror'), failures=failures,
                    source=None if failure_snapshot is None else {
                        key: failure_snapshot[key] for key in ('phase', 'error', 'generation', 'connected',
                            'receiver_failure', 'receiver_cleanup_failure', 'latest_source_time_ms', 'observed_wall_time',
                            'recent_disconnects')},
                    components_closed=collection is None or collection.closed_complete))
            except BaseException:
                pass  # 原业务/资源失败保持；诊断写入失败不能替换其返回结果。
        if directory_created and error is None and collection is not None and collection.closed_complete:
            publish('closed.json', dict(schema='qmt.quote-collector-closed.v1', control_id=control_id,
                    pid=os.getpid(), configuration_sha256=configuration_sha256, status='stopped',
                    receiver_closed=True, native_closed=True, error_code=None))
    return 0 if error is None else 2


def main():
    parser = argparse.ArgumentParser(description='Managed native QMT quote collection')
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--config-sha256', required=True)
    parser.add_argument('--control-directory', type=Path, required=True)
    parser.add_argument('--control-id', required=True)
    args = parser.parse_args()
    return serve(_path(str(args.config)), args.config_sha256,
                 _path(str(args.control_directory)), args.control_id)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception:
        # 供应商/配置异常仅保留在本owner；stderr不输出私有路径和原始异常文本。
        raise SystemExit('quote collection service failed') from None
