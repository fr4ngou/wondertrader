"""观察 Worker 的单轮调度、落盘及前台退出。"""

import json
import signal
import sys
from pathlib import Path

import pytest

from guanheng_app.observation import worker
from guanheng_app.observation.simple_store import SimpleStore
from guanheng_app.observation.task_runner import TaskSpec


@pytest.mark.parametrize('task', [None, 'etf_flow'])
def test_worker_once(tmp_path, monkeypatch, capsys, task):
    """真实入口只调度所选任务，回执与 Parquet 写入配置指定的数据根。"""
    config = tmp_path / 'observation.json'
    config.write_text(json.dumps({'data_root': 'market'}), encoding='utf8')
    tasks = [
        TaskSpec('etf_flow', 'ETF 流向', ('flow',), 30, 5, lambda: {'flow': [{'value': 17}]}),
        TaskSpec('other', '另一个来源', ('other',), 30, 5, lambda: {'other': [{'value': 21}]}),
    ]
    monkeypatch.setattr(worker, 'build_tasks', lambda _store, _config: tasks)
    args = ['--config', str(config), '--once']
    if task:
        args.extend(['--task', task])
    monkeypatch.setattr(sys, 'argv', ['worker', *args])
    assert worker.main() == 0
    runs = json.loads(capsys.readouterr().out)
    assert [run['task_id'] for run in runs] == (['etf_flow'] if task else ['etf_flow', 'other'])
    store = SimpleStore(tmp_path / 'market')
    assert store.read_table('flow').to_pylist() == [{'value': 17}]
    assert {run['status'] for run in store.task_runs()} == {'ok'}


@pytest.mark.parametrize('signum', [signal.SIGINT, signal.SIGTERM])
def test_worker_daemon_drains_started_task(tmp_path, monkeypatch, signum):
    """通过 Worker 注册的信号处理器停止调度，已开始的采集收尾并释放写入权。"""
    config = tmp_path / 'observation.json'
    config.write_text(json.dumps({'data_root': 'market'}), encoding='utf8')

    def collect():
        signal.raise_signal(signum)
        return {'flow': [{'value': 17}]}

    spec = TaskSpec('etf_flow', 'ETF 流向', ('flow',), 30, 5, collect)
    monkeypatch.setattr(worker, 'build_tasks', lambda _store, _config: [spec])
    previous = signal.getsignal(signum)
    assert worker.main(['--config', str(config), '--daemon']) == 0
    assert signal.getsignal(signum) == previous
    store = SimpleStore(tmp_path / 'market')
    with store.refresh_owner():
        assert store.task_runs()[0]['status'] == 'ok'


def test_update_template_uses_same_process(tmp_path, monkeypatch):
    """部署模板把配置交给 Worker main。"""
    import runpy

    template = Path(__file__).resolve().parents[3] / 'scripts/runtime_templates/observation-update-owner.py'
    config = tmp_path / 'observation.json'
    seen = []
    monkeypatch.setattr(worker, 'main', lambda args: seen.append(args) or 0)
    assert runpy.run_path(str(template))['main'](['--config', str(config)]) == 0
    assert seen == [['--config', str(config), '--daemon']]
