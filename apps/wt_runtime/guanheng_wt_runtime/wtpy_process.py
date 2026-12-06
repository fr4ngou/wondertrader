"""用原 WT 进程监督器托管安装包中的 wtpy 执行角色。"""
from pathlib import Path

from .managed_local_process import (
    ManagedLocalProcess, _duration, _inspect, _json, _path, _read, _require, _sha, runtime_control_path,
)

ROLE = 'wtpy_execution'
DESCRIPTOR_SCHEMA = 'guanheng.wtpy-execution.v1'
RECEIPT_PREFIX = 'guanheng.wtpy-execution'
CHANNEL_STATES = ('waiting', 'connected', 'disconnected')


class WtpyExecutionConfig:
    """部署描述。从受控配置解析应用目录、账本入口和时间预算。"""

    def __init__(self, value):
        fields = {'schema', 'installation', 'strategy_config', 'strategy_sha256', 'control_root',
                  'startup_seconds', 'stop_seconds'}
        _require(set(value) == fields and value['schema'] == DESCRIPTOR_SCHEMA)
        # 已安装的 Windows 发行包，提供固定入口和 wtpy 环境。
        self.installation = runtime_control_path(value['installation'])
        # 外部策略 JSON，原相对路径全部沿该文件解析。
        self.strategy_config = runtime_control_path(value['strategy_config'])
        # 本代启动前校验的策略配置摘要。
        self.strategy_sha256 = _sha(value['strategy_sha256'])
        # 独立的原生子进程收据父目录，按控制 UUID 分代。
        self.control_root = runtime_control_path(value['control_root'])
        # 子进程启动和关闭的秒数，共享 Runtime 的较早截止。
        self.startup_seconds = _duration(value['startup_seconds'], 120)
        self.stop_seconds = _duration(value['stop_seconds'], 120)
        # 原监督器保留的每个输出流的最大字节数。
        self.max_output_bytes = 64 * 1024

    @property
    def pythonw(self):
        """Job 在无窗口模式启动 python.exe，并保持可排空的输出管道。"""
        return self.installation / 'installed/wtpy/Scripts/python.exe'

    @classmethod
    def load(cls, path, sha256):
        import hashlib
        raw = _read(_path(path), 65536)
        _require(hashlib.sha256(raw).hexdigest() == _sha(sha256))
        return cls(_json(raw))


def validate_standalone_wtpy(components, control_root):
    """固定卷独立实例只接入登记的 wtpy 角色；QMT Proxy 由外部管理。"""
    _require(len(components) == 1 and components[0][0] == components[0][1].kind == ROLE)
    role = components[0][1]
    cfg = WtpyExecutionConfig.load(role.descriptor, role.sha256)
    drive = control_root.drive.casefold()
    paths = (runtime_control_path(role.descriptor), cfg.control_root, cfg.strategy_config)
    _require(all(path.drive.casefold() == drive for path in paths))


class ManagedWtpyExecution(ManagedLocalProcess):
    """仅拥有本次 wtpy 进程树，其委托恢复仍归策略账本所有。"""

    _status_schema = RECEIPT_PREFIX + '-status.v1'
    _stop_schema = RECEIPT_PREFIX + '-stop.v1'
    _thread_name = 'managed-wtpy-execution'

    def _validate_inputs(self, deadline):
        _inspect(self.config.control_root, directory=True)
        _inspect(self.config.pythonw)
        self._verify_file(self.config.strategy_config, self.config.strategy_sha256, 65536, deadline)
        self._directory.mkdir()
        _inspect(self._directory, directory=True)

    def _command(self):
        cfg = self.config
        root = cfg.installation
        wt, native = root/'wtpy', root/'native'
        return (str(cfg.pythonw), '-I', '-B', str(wt/'src/QmtAdapters/wtpy_windows.py'),
                '--site', str(root/'installed/site'), '--porter', str(native/'WtPorter.dll'),
                '--dll-dir', str(native/'sdk'), '--dll-dir', str(native/'deps'),
                str(wt/'strategies/strategy_v1_wtpy/run_strategy.py'),
                '--config', str(cfg.strategy_config), '--native', str(native),
                '--demo', str(wt/'upstream/demos'),
                '--managed-directory', str(self._directory), '--control-id', self._control_id,
                '--configuration-sha256', cfg.strategy_sha256)

    def _receipt(self, name, deadline):
        value = _json(_read(self._directory/name, 4096, deadline=deadline, clock=self._clock))
        expected = {'schema': RECEIPT_PREFIX + '-' + Path(name).stem + '.v1',
                    'control_id': self._control_id, 'configuration_sha256': self.config.strategy_sha256}
        _require(all(value.get(key) == expected[key] for key in expected)
                 and type(value.get('pid')) is int and 0 < value['pid'] < 2**32)
        if name == 'closed.json':
            _require(value['pid'] == self._host_pid and value.get('closed') is True)
        return value

    def status(self):
        state = super().status()
        if state['ready']:
            channel_state = 'unknown'
            try:
                status = self._receipt('channel.json', self._clock() + .05)
                if status['pid'] == state['pid'] and status.get('channel_state') in CHANNEL_STATES:
                    channel_state = status['channel_state']
            except (OSError, ValueError, TimeoutError):
                pass  # Windows 共享替换冲突时保持当前连接状态未知。
            state['channel_state'] = channel_state
        return state


def create_process(path, sha256):
    return ManagedWtpyExecution(WtpyExecutionConfig.load(path, sha256))
