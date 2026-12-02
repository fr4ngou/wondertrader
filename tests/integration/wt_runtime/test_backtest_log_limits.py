"""真实 Windows Job 与双管道回归，业务产物由隔离子进程生成。"""
from errno import ENOSPC
import hashlib
import importlib.util
from pathlib import Path
import sys

import pytest

from guanheng_app import strategy_host as app_host
from guanheng_wt_runtime import strategy_host as wt_host


@pytest.fixture(params=['wt', 'app', 'observer'])
def host_module(request, monkeypatch):
    if request.param == 'wt':
        return wt_host
    if request.param == 'app':
        return app_host
    root = Path(__file__).resolve().parents[3]
    source = root / 'packages/observer-read-side/wt_runtime/guanheng_wt_runtime/strategy_host.py'
    spec = importlib.util.spec_from_file_location('guanheng_wt_runtime.observer_strategy_host_test', source)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_backtest_drains_both_pipes_and_accepts_result_after_log_failure(host_module, tmp_path, monkeypatch):
    module = host_module
    manifest = tmp_path / 'installation.json'
    raw = b'{}'
    manifest.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    binding = module.InstallationBinding(manifest, digest)
    report_schema = 'synthetic-report'
    installation = dict(report_schema=report_schema, python={'path': sys.executable},
                        basefiles={name: {'sha256': digest} for name in module._BASES})
    contract = importlib.import_module(module.__package__ + '.backtest_reports')
    monkeypatch.setattr(module, 'verify_install', lambda *unused: installation)
    monkeypatch.setattr(module, '_artifact', lambda *unused: raw)
    monkeypatch.setattr(contract, 'normalize_session', lambda value: value)
    monkeypatch.setattr(contract, 'report_schema_for_input', lambda _value: report_schema)
    monkeypatch.setattr(module.StrategyHost, '_payload_shape', staticmethod(lambda _value: None))
    monkeypatch.setattr(module.StrategyHost, '_result', lambda _self, result, *unused: result['report'])

    class ChildJob(module.ProcessJob):
        def start(self, _argv, cwd, *, deadline):
            # 先写超过管道缓冲的两路日志，之后才交付独立结果。
            child = ('import os, pathlib, shutil; '
                     'os.write(1,b"x"*524288); os.write(2,b"y"*524288); '
                     'shutil.copytree("basefiles","session-basefiles"); '
                     'pathlib.Path("result.json").write_bytes(b\'{"report":"complete"}\')')
            super().start((sys.executable, '-I', '-B', '-c', child), cwd, deadline=deadline)

    monkeypatch.setattr(module, 'ProcessJob', ChildJob)
    original_open = Path.open

    def open_with_failed_log(path, mode='r', *args, **kwargs):
        if path.name == 'stderr.log' and mode == 'xb':
            raise OSError(ENOSPC, 'synthetic log open failure')
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', open_with_failed_log)
    work = tmp_path / 'runs'
    work.mkdir()
    budgets = module.HostBudgets(stdout_bytes=1024, stderr_bytes=1024, max_seconds=20)
    reply = module.StrategyHost(binding, work, budgets=budgets).run(
        b'{"schema":"guanheng.retained-replay-input.v1"}', start=20261201, end=20261202)
    assert reply.status == 'completed', reply.reason
    assert reply.report_json == 'complete'
    assert reply.exit_code == 0 and reply.pid_reaped and reply.pipes_joined
    assert not reply.forced
    directory = Path(reply.directory)
    assert (directory / 'stdout.log').read_bytes() == b'x' * budgets.stdout_bytes
    assert not (directory / 'stderr.log').exists()
