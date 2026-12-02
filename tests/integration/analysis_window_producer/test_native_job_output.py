"""原生工作进程的管道退化仅写收据，使用隔离 Windows Job 验证回收。"""
import json
import sys
import time
from unittest.mock import Mock

import pytest

from guanheng_analysis_window_producer.runtime import NativeRefreshJob
from guanheng_wt_runtime import strategy_job


@pytest.mark.parametrize('read_error', [False, True], ids=['large-stderr', 'read-degraded'])
def test_native_job_succeeds_with_bounded_output_or_read_degradation(tmp_path, monkeypatch, read_error):
    request = tmp_path / 'JOB-REQUEST.json'
    original = strategy_job.ProcessJob
    live_stop_requests = []

    class FixtureJob(original):
        """保留真实 Windows Job 和管道，仅替换工作进程的内容。"""
        def start(self, argv, cwd, *, deadline):
            if read_error:
                # 等待读取故障已注入，再保持存活给监督循环观察。
                marker = tmp_path / 'read-failed'
                child = ('from pathlib import Path; import sys, time\n'
                         'while not Path(sys.argv[1]).exists(): time.sleep(.01)\n'
                         'time.sleep(.15)\n')
                super().start((argv[0], '-I', '-B', '-c', child, str(marker)), cwd, deadline=deadline)
                self.stderr = Mock(wraps=self.stderr)

                def broken_read(size):
                    marker.touch()
                    raise OSError('合成管道读取异常')

                self.stderr.read.side_effect = broken_read
            else:
                child = 'import sys\nfor _ in range(320): sys.stderr.buffer.write(b"x" * 4096)\n'
                super().start((argv[0], '-I', '-B', '-c', child), cwd, deadline=deadline)

        def close_job(self):
            # close_reaped 也会关闭 Job，只有在整树仍存活时才属于强制停止。
            if self.active_processes():
                live_stop_requests.append(True)
            super().close_job()

    monkeypatch.setattr(strategy_job, 'ProcessJob', FixtureJob)
    runner = NativeRefreshJob(sys._base_executable, tmp_path)
    runner.run(request, deadline=time.monotonic() + 10, closing_deadline=lambda: None)
    receipt = runner.receipt
    assert json.loads(request.with_suffix('.JOB.json').read_bytes()) == receipt
    assert receipt['exit_code'] == 0
    assert receipt['forced'] is False
    assert not live_stop_requests
    assert receipt['tree_zero'] and receipt['readers_joined'] and receipt['resources_closed']
    assert receipt['pipe_eof'] == [True, not read_error]
    assert receipt['pipe_read_degraded'] == [False, read_error]
    assert receipt['output_bytes'] == [0, 0 if read_error else 320 * 4096]
    assert receipt['output_limit'] is not read_error
    size = 0 if read_error else 1024 * 1024
    assert request.with_suffix('.stderr').read_bytes() == b'x' * size


def test_native_job_cancelled_during_reap_does_not_report_success(tmp_path, monkeypatch):
    runner = NativeRefreshJob(sys._base_executable, tmp_path)
    job = Mock(stdout=Mock(), stderr=Mock())
    job.stdout.read.return_value = job.stderr.read.return_value = b''
    job.poll.return_value = job.wait.return_value = job.active_processes.return_value = 0
    # 子进程在监督循环看到取消前已退出，最终资格仍须检查取消信号。
    job.close_reaped.side_effect = runner.cancel.set
    monkeypatch.setattr(strategy_job, 'ProcessJob', lambda: job)
    with pytest.raises(ValueError, match='analysis_native_job_failed'):
        runner.run(tmp_path / 'JOB-REQUEST.json', deadline=time.monotonic() + 5, closing_deadline=lambda: None)
    assert runner.receipt['exit_code'] == 0
    assert runner.receipt['resources_closed']
    job.close_job.assert_not_called()
