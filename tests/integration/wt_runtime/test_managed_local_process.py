"""三个监督器共用的回归场景，使用独立 Windows Job 和合成子进程。"""
import importlib
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from guanheng_wt_runtime.managed_local_process import ManagedLocalProcess
from guanheng_wt_runtime.strategy_job import ProcessJob


_STDERR_BYTES = 320 * 4096
_LIMIT = 65536
_CHILD = """
from pathlib import Path
import sys
import time

root = Path(sys.argv[1])
stop = root / 'stop.json'
(root / 'ready.json').touch()
while not stop.exists():
    if (root / 'crash').exists():
        sys.exit(7)
    if (root / 'write').exists():
        for _ in range(int(sys.argv[2]) // 4096):
            sys.stderr.buffer.write(b'x' * 4096)
        sys.stderr.buffer.flush()
        (root / 'written').touch()
        (root / 'write').unlink()
    time.sleep(.01)
(root / 'closed.json').touch()
"""


@pytest.fixture(params=['wt_runtime', 'guanheng', 'observer_read_side'])
def supervisor(request, monkeypatch):
    """给读侧安装包单独的模块名，避免和 WT Runtime 的包名冲突。"""
    if request.param == 'wt_runtime':
        return ManagedLocalProcess
    if request.param == 'guanheng':
        from guanheng_app.managed_local_process import ManagedLocalProcess as AppSupervisor
        return AppSupervisor
    package = Path(__file__).resolve().parents[3] / 'packages/observer-read-side/wt_runtime/guanheng_wt_runtime'
    name = '_ws1_observer_read_side'
    spec = spec_from_file_location(name, package / '__init__.py')
    monkeypatch.setitem(sys.modules, name, module_from_spec(spec))
    spec.loader.exec_module(sys.modules[name])
    return importlib.import_module(name + '.managed_local_process').ManagedLocalProcess


def _make_owner(supervisor, tmp_path, read_error=None):
    """替换测试程序及收据内容，保留真实 Job 创建、成员校验和资源回收。"""
    class FixtureJob(ProcessJob):
        def start(self, *args, **kwargs):
            super().start(*args, **kwargs)
            if read_error is not None:
                self.stderr = Mock(wraps=self.stderr)
                self.stderr.read.side_effect = read_error

    class Owner(supervisor):
        def _validate_inputs(self, deadline):
            self._directory.mkdir()

        def _command(self):
            return (self.config.pythonw, '-I', '-B', '-c', _CHILD, str(self._directory), str(_STDERR_BYTES))

        def _receipt(self, name, deadline):
            (self._directory / name).stat()
            return {'pid': self._job.pid}

    return Owner(SimpleNamespace(control_root=tmp_path, pythonw=sys._base_executable,
                                  startup_seconds=10, stop_seconds=5, max_output_bytes=_LIMIT),
                 job_factory=FixtureJob)


def _wait_for(predicate):
    """给合成子进程与监督线程留有限同步时间。"""
    deadline = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(.01)


def test_stderr_overflow_keeps_job_ready_and_drains_to_graceful_close(supervisor, tmp_path):
    owner = _make_owner(supervisor, tmp_path)
    log = getattr(owner, '_diagnostic', None)
    truncated = Mock(side_effect=RuntimeError('诊断回调故障'))
    if log is not None:
        log.output_truncated = truncated
    try:
        assert owner.start(time.monotonic() + 10)
        assert 'warning_codes' not in owner.status()
        (owner._directory / 'write').touch()
        _wait_for((owner._directory / 'written').exists)
        status = owner.status()
        assert status['state'] == 'ready'
        assert status['error_code'] is None
        assert status['warning_codes'] == ['output_truncated']
        assert owner._job.poll() is None
        assert not (owner._directory / 'stop.json').exists()
        assert owner._buffers[1] == b'x' * _LIMIT
        assert owner._output_truncated == [False, True]
        assert owner.close(5)
        assert owner.status()['state'] == 'closed'
        assert not owner.status()['forced']
        if log is not None:
            observed = truncated.call_args.kwargs
            assert _LIMIT < observed['ordinary_bytes'] <= _LIMIT + 4096
            truncated.assert_called_once_with(stream='stderr', ordinary_bytes=observed['ordinary_bytes'],
                                              max_output_bytes=_LIMIT)
            assert log._sizes[1] == _STDERR_BYTES
    finally:
        owner.close(5)
        if log is not None:
            assert log.drain(5)


@pytest.mark.parametrize('crash', [False, True], ids=['graceful-close', 'real-crash'])
def test_pipe_read_error_only_degrades_output(supervisor, tmp_path, crash):
    error = OSError('合成读取失败')
    owner = _make_owner(supervisor, tmp_path, read_error=error)
    log = getattr(owner, '_diagnostic', None)
    degraded = Mock(side_effect=RuntimeError('诊断回调故障'))
    if log is not None:
        log.pipe_read_degraded = degraded
    try:
        assert owner.start(time.monotonic() + 10)
        _wait_for(lambda: owner._eof[1])
        assert owner._pipe_read_degraded == [False, True]
        status = owner.status()
        assert status['state'] == 'ready'
        assert status['error_code'] is None
        assert status['warning_codes'] == ['pipe_read_degraded']
        assert owner._job.poll() is None
        assert not (owner._directory / 'stop.json').exists()
        if log is not None:
            degraded.assert_called_once_with(stream='stderr', error=error)
        if crash:
            (owner._directory / 'crash').touch()
            _wait_for(lambda: owner.status()['error_code'] == 'unexpected_exit')
            assert owner._monitor.join_until(time.monotonic() + 5)
            assert owner.status()['state'] == 'faulted'
            assert owner._exit_code == 7
            assert not owner.status()['forced']
        else:
            assert owner.close(5)
            assert owner.status()['state'] == 'closed'
    finally:
        owner.close(5)
        if log is not None:
            assert log.drain(5)


def test_truncation_discovered_only_at_eof_is_reported_once(tmp_path):
    """可能是结构化诊断的尾部字节，在 EOF 才确认为普通输出。"""
    owner = ManagedLocalProcess(SimpleNamespace(control_root=tmp_path, max_output_bytes=32))
    owner._diagnostic = Mock(feed=Mock(return_value=32), finish=Mock(return_value=33))
    owner._reader(0, BytesIO(b'x' * 33))
    owner._diagnostic.output_truncated.assert_called_once_with(stream='stdout',
                                                              ordinary_bytes=33, max_output_bytes=32)
    assert len(owner._buffers[0]) == 32
    assert owner._eof == [True, False]
    assert not owner._stop.is_set()


def test_diagnostic_parser_failure_does_not_interrupt_pipe_drain(tmp_path):
    owner = ManagedLocalProcess(SimpleNamespace(control_root=tmp_path, max_output_bytes=32))
    owner._diagnostic = Mock(feed=Mock(side_effect=ValueError), finish=Mock(side_effect=ValueError))
    stream = BytesIO(b'x' * (3 * 4096))
    owner._reader(1, stream)
    owner._diagnostic.output_truncated.assert_called_once_with(stream='stderr',
                                                              ordinary_bytes=4096, max_output_bytes=32)
    assert stream.tell() == 3 * 4096
    assert len(owner._buffers[1]) == 32
    assert owner._eof[1] and not owner._pipe_read_degraded[1]


def test_status_exposes_unrecognized_structured_line_warning(tmp_path):
    owner = ManagedLocalProcess(SimpleNamespace(control_root=tmp_path, startup_seconds=5, stop_seconds=5,
                                                max_output_bytes=1024, pythonw=sys._base_executable))
    try:
        assert 'warning_codes' not in owner.status()
        owner._diagnostic.feed(1, b'GH_MINUTE_TIMING bad PRIVATE\n')
        assert owner.status()['warning_codes'] == ['unrecognized_structured_line']
    finally:
        assert owner._diagnostic.drain(5)
