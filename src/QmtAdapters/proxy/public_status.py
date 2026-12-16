"""以 WT 公开状态协议发布本进程实际观测，单向文件发布不参与 QMT 控制。"""
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from uuid import UUID, uuid4


_ROLES = {'qmt_proxy': {'qmt_proxy', 'qmt_agent_link', 'qmt_report_source'},
          'wtpy_channel': {'wtpy_channel'}}
_STATES = {'starting', 'ready', 'stopping', 'closed', 'faulted'}
_REFRESH_SECONDS = 5


def configuration_digest(raw):
    """只发布已经由运行入口读取的配置摘要。"""
    return hashlib.sha256(raw).hexdigest()


def _write(path, value, *, durable=False):
    # 临时文件与目标同目录，读取者只会拿到旧版或整个新版。
    tmp = path.with_name('.' + uuid4().hex + '.tmp')
    try:
        # 公开文件沿目录 ACL 及进程 umask 创建，Web 可用只读账户读新一代文件。
        with tmp.open('x', encoding='ascii') as stream:
            json.dump(value, stream, ensure_ascii=True, separators=(',', ':'))
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class PublicStatus:
    """一个公开目录对应一个服务，CURRENT 指向该实例本次启动的独立状态文件。"""

    def __init__(self, directory, service, *, configuration_sha256, private_dirs=()):
        self.directory = directory
        self.private_dirs = private_dirs  # 拒绝与配对及私有引擎输出重叠的公开目录。
        self.service = service            # 受控的进程角色。
        self.digest = configuration_sha256  # 对应同一代 CURRENT 和 status 的配置摘要。
        self.control = str(uuid4())       # 每次启动新建，较老代只能更新自己的文件。
        self.instance = None             # 首次生成，后续沿此目录上次 CURRENT 的逻辑身份。
        self.owner = None                # 持有目录文件锁的进程负责发布。
        self.current = None              # 五字段稳定公开指针。
        self.installed = False           # 成功写状态之后才原子切换 CURRENT。
        self.lock = threading.Lock()     # 保护生命周期与组件状态，只在内存中更新。
        self.wake = threading.Event()    # 状态变化后立即唤醒定时发布线程。
        self.thread = None               # 磁盘写入与 WT 回调、SHM 队列独立。
        self.state = 'starting'
        self.components = {service: 'starting'}
        self.sample = None               # 仅返回受控角色和有限状态的进程内读函数。
        self.final = False               # 最终快照后退出发布线程。
        self.warned = False              # 避免文件故障在每次刷新时刷屏。

    def _open(self):
        root = Path(self.directory).resolve()
        for entry in self.private_dirs:
            private = Path(entry).resolve()
            if root == private or root in private.parents or private in root.parents:
                raise ValueError('overlapping public and private directories')
        if self.service not in _ROLES or not re.fullmatch('[0-9a-f]{64}', self.digest):
            raise ValueError('invalid public identity')
        root.mkdir(parents=True, exist_ok=True)
        pointer = root/'CURRENT.json'
        if pointer.is_symlink() or (root/'publisher.lock').is_symlink():
            raise ValueError('invalid public status file')
        # 上一进程可能在写完本代状态、尚未安装首个 CURRENT 时退出。
        # 锁文件先于任何代目录建立；无收据的普通非空目录不能被认领。
        if not (root/'publisher.lock').exists() and any(root.iterdir()):
            raise ValueError('public status requires a dedicated directory')
        self.owner = (root/'publisher.lock').open('a+b')
        if os.name == 'nt':
            import msvcrt
            self.owner.seek(0)
            msvcrt.locking(self.owner.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if pointer.exists():
            prior = json.loads(pointer.read_bytes())
            control = str(UUID(prior['wt_control_id']))
            status = root/control/'status.json'
            if (prior['schema'] != 'guanheng.wt-current.v1' or str(status) != prior['wt_status_file']
                    or prior['wt_control_id'] != control or status.resolve() != status
                    or status.is_symlink() or status.parent.is_symlink()):
                raise ValueError('invalid public generation')
            self.instance = str(UUID(prior['wt_instance_id']))
            if self.instance != prior['wt_instance_id']:
                raise ValueError('invalid public instance')
            try:
                previous = json.loads(status.read_bytes())
            except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
                # 异常退出后，旧快照可能只剩 NUL。只在原配对自己的默认目录续用
                # 已核对的实例标识，绝不从损坏的文件中恢复任何组件状态。
                if not (self.service == 'qmt_proxy'
                        and prior.get('wt_configuration_sha256') == self.digest
                        and any(root == Path(p).resolve().with_name(Path(p).name + '-status')
                                for p in self.private_dirs)):
                    raise
                logging.warning('Unreadable previous QMT status snapshot; publishing a new generation')
            else:
                if (previous.get('schema') != 'guanheng.wt-runtime-status.v1' or previous.get('control_id') != control
                        or previous.get('instance_id') != self.instance or self.service not in previous['components']):
                    raise ValueError('public directory belongs to another service')
        else:
            self.instance = str(uuid4())
        generation = root/self.control
        generation.mkdir()
        self.status_file = generation/'status.json'
        self.current = dict(schema='guanheng.wt-current.v1', wt_control_id=self.control,
                            wt_instance_id=self.instance, wt_status_file=str(self.status_file),
                            wt_configuration_sha256=self.digest)
        self.pointer = pointer

    def _warn(self, stage, error):
        if not self.warned:
            logging.warning('Public QMT status publication unavailable (%s, %s, errno=%s); retrying',
                            stage, type(error).__name__, getattr(error, 'errno', None))
            self.warned = True

    def __enter__(self):
        if self.directory is not None:
            self._publish()
            self.thread = threading.Thread(target=self._run, name='qmt-public-status', daemon=True)
            self.thread.start()
        return self

    def update(self, state=None, components=None):
        """实时回调只更新有限状态；不接受源返回内容、标的、凭据或任意诊断。"""
        if self.thread:
            with self.lock:
                if not self.final:
                    if state in _STATES:
                        self.state = state
                    self.components.update(self._filtered(components or {}))
                    self.wake.set()

    def observe(self, sample):
        """注册周期性读取，调用者不需要因观察而触发 QMT 请求。"""
        if self.thread:
            with self.lock:
                self.sample = sample
                self.wake.set()

    def _filtered(self, values):
        return {role: state for role, state in values.items()
                if role in _ROLES[self.service] and isinstance(state, str) and state in _STATES}

    def _publish(self):
        stage = 'sample'
        try:
            with self.lock:
                state, components = self.state, self.components.copy()
                sample = None if self.final else self.sample
            if sample:
                components.update(self._filtered(sample()))
            rows = {role: dict(state=s, ready=s == 'ready', pending=s == 'starting', forced=False)
                    for role,s in components.items()}
            if isinstance(sample, ProxyStatus) and 'qmt_proxy' in rows:
                rows['qmt_proxy']['activity'] = sample.activity(self.control, rows['qmt_agent_link']['state'])
            # 公开目录临时不可用时仍然采样本代私有活动，之后定期重试获取发布锁。
            if self.owner is None:
                if self.final:
                    return
                stage = 'open'
                try:
                    self._open()
                except Exception:
                    if self.owner is not None:
                        self.owner.close()
                        self.owner = None
                    raise
            stage = 'status'
            _write(self.status_file, dict(schema='guanheng.wt-runtime-status.v1', control_id=self.control,
                   instance_id=self.instance, configuration_sha256=self.digest, pid=os.getpid(),
                   state=state, ready=state == 'ready', published_at_ms=time.time_ns()//1_000_000, components=rows),
                   durable=True)
            if not self.installed:
                stage = 'current'
                _write(self.pointer, self.current, durable=True)
                self.installed = True
            self.warned = False
        except Exception as error:
            self._warn(stage, error)

    def _run(self):
        while True:
            self.wake.wait(_REFRESH_SECONDS)
            with self.lock:
                self.wake.clear()
                final = self.final
            self._publish()
            if final:
                return

    def __exit__(self, exc_type, exc, trace):
        if self.thread:
            with self.lock:
                self.state = 'faulted' if exc_type and exc_type is not KeyboardInterrupt else 'closed'
                self.components = {role: self.state if role == self.service else 'closed' for role in self.components}
                self.final = True
                self.wake.set()
            self.thread.join()
            if self.owner is not None:
                self.owner.close()


class ProxyStatus:
    """只读进程内已完成的握手和回报采集，分别表达本地服务与源状态。"""

    def __init__(self, channel, service):
        self.channel, self.service = channel, service
        self.private_warned = False  # 私有发布失败按连续故障段报告。
        self.seen_reports = False  # 已观察到过成功追平，用于区别初次等待与失联。

    def activity(self, control, link):
        """发布私有实例活动和去身份的公开统计；两种发布故障互相隔离。"""
        snapshot = self.service.activity.snapshot()
        directory = getattr(self.service, 'pair_directory', None)
        if directory:
            try:
                _write(Path(directory)/'client-activity.json', dict(snapshot, control_id=control, agent_link=link))
            except OSError:
                # 公共服务与 Agent 生命周期仍应正常刷新，私有侧按时钟提示过期。
                if not self.private_warned:
                    logging.warning('Private client activity publication unavailable')
                self.private_warned = True
            else:
                self.private_warned = False
        return dict(active_streams=sum(row['active_streams'] for row in snapshot['clients'].values()),
                    last_success_ms=snapshot['last_success_ms'])

    def __call__(self):
        channel, service = self.channel, self.service
        generation, linked, running = channel.connection_status()
        link = 'ready' if linked else 'faulted' if generation or not running else 'starting'
        result = {'qmt_agent_link': link}
        if getattr(service,'paper',None) is not None:
            result['qmt_report_source'] = 'ready' if service._reports_ready() else 'faulted'
        elif getattr(service, 'trade_worker', None) is not None:
            with service.trade_lock:
                fresh = (linked and service.trade_observed_generation == generation and service.trade_backlog_at is None
                         and service._reports_ready())
                self.seen_reports |= fresh
                result['qmt_report_source'] = ('ready' if fresh else 'faulted' if self.seen_reports
                                               or not service.trade_worker.is_alive() else 'starting')
        return result
