"""调度相互独立的观察采集任务，只有及时返回的结果可以发布。"""

from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from threading import Event, Lock, Timer
from time import monotonic
from typing import Callable
from uuid import uuid4

from .simple_config import TaskConfig
from .simple_store import utc_now


@dataclass(frozen=True)
class TaskResult:
    """同一次来源刷新中可独立发布的有效数据与缺失说明。"""

    datasets: dict  # 本次可发布的完整数据集，以数据集 ID 为键。
    error_summary: str | None = None  # 局部缺失或失败原因，无异常时为空。


@dataclass(frozen=True)
class TaskSpec:
    """任务声明。采集函数返回完整数据集，写盘权归调度器。"""

    task_id: str  # 配置与最近回执使用的任务 ID。
    description: str  # 面向维护者的采集职责。
    dataset_ids: tuple[str, ...]  # 此任务负责更新的数据集 ID。
    interval_sec: float  # 自动触发间隔，单位秒。
    timeout_sec: float  # 采集函数从进入线程到交付结果的秒数。
    run_fn: Callable  # 无参采集函数，返回数据集 ID 到 Arrow 表或行序列的映射。


class TaskRunner:
    """应用拥有线程池，任务到期后丢弃迟到结果。"""

    def __init__(self, store, config, tasks):
        """应用显式传入任务；同一数据集由一个任务负责发布。"""
        self.store = store
        self.tasks = {}
        self.options = {}
        self.lock = Lock()
        self.active = {}
        self.due = {}
        self.repair = None
        self.daemon_running = Event()
        owned = set()
        for spec in tasks:
            if spec.task_id in self.tasks or owned.intersection(spec.dataset_ids):
                raise ValueError('任务 ID 与数据集发布职责须唯一')
            override = config.tasks.get(spec.task_id, TaskConfig())
            self.tasks[spec.task_id] = spec
            self.options[spec.task_id] = TaskConfig(
                enabled=override.enabled,
                interval_sec=override.interval_sec if override.interval_sec is not None else spec.interval_sec,
                timeout_sec=override.timeout_sec if override.timeout_sec is not None else spec.timeout_sec)
            owned.update(spec.dataset_ids)
        self.pool = ThreadPoolExecutor(max_workers=config.max_workers, thread_name_prefix='observation-task')

    @property
    def available(self):
        """存在启用任务时可手动受理补齐。"""
        return any(options.enabled for options in self.options.values())

    def _execute(self, spec, seconds, receipt, decision):
        """先决出超时或采集完成，再允许唯一的回执与数据提交。"""
        started_at, start = utc_now(), monotonic()

        def finish(status, summary=None, data=None):
            """迟到返回只释放线程，不再改变回执和 Parquet。"""
            with decision:
                if receipt.done():
                    return
                elapsed = monotonic() - start
                if elapsed >= seconds:
                    status, summary = 'timeout', '采集超过配置的时间'
                elif status in ('ok', 'partial'):
                    try:
                        self.store.write_datasets(data)
                    except Exception as error:
                        status, summary = 'error', f'{type(error).__name__}: {error}'
                finished_at = utc_now()
                try:
                    self.store.record_run(spec.task_id, status, started_at, finished_at,
                                          monotonic() - start, spec.dataset_ids, summary)
                except Exception as error:
                    receipt.set_exception(error)
                else:
                    receipt.set_result(dict(task_id=spec.task_id, status=status, started_at=started_at,
                        finished_at=finished_at, dataset_ids=list(spec.dataset_ids), error_summary=summary))

        timer = Timer(seconds, finish, args=('timeout', '采集超过配置的时间'))
        timer.daemon = True
        timer.start()
        try:
            result = spec.run_fn()
            if isinstance(result, TaskResult):
                data, summary = result.datasets, result.error_summary
            else:
                data, summary = result, None
            if set(data) - set(spec.dataset_ids) or (not summary and set(data) != set(spec.dataset_ids)):
                raise ValueError('采集结果与任务声明的数据集不一致')
        except BaseException as error:
            finish('error', f'{type(error).__name__}: {error}')
        else:
            finish(('partial' if data else 'error') if summary else 'ok', summary, data)
        finally:
            timer.cancel()

    def _submit(self, task_id):
        """持调度锁调用。实际工作线程退出前，同一任务复用原回执。"""
        existing = self.active.get(task_id)
        if existing and not existing[0].done():
            return existing[1]
        task = self.tasks[task_id]
        options = self.options[task_id]
        receipt = Future()
        decision = Lock()
        worker = self.pool.submit(self._execute, task, options.timeout_sec, receipt, decision)
        self.active[task_id] = (worker, receipt, decision)
        self.due[task_id] = monotonic() + options.interval_sec
        return receipt

    def run_one(self, task_id):
        """等待一个启用任务的回执，采集超时会先于迟到线程结束。"""
        with self.lock:
            if not self.options[task_id].enabled:
                raise ValueError('任务已停用')
            receipt = self._submit(task_id)
        return receipt.result()

    def _submit_all(self):
        """持调度锁提交所有启用任务。"""
        return [self._submit(key) for key, options in self.options.items() if options.enabled]

    def run_all(self):
        """一次提交所有启用任务，返回各任务独立回执。"""
        with self.lock:
            receipts = self._submit_all()
        return [receipt.result() for receipt in receipts]

    def list_status(self):
        """查询持久化的最近任务回执。"""
        return self.store.task_runs()

    def run_daemon(self, stop_event):
        """按各任务设置的间隔触发，停止信号结束派发循环。"""
        self.daemon_running.set()
        try:
            while not stop_event.is_set():
                with self.lock:
                    now = monotonic()
                    for key, options in self.options.items():
                        if options.enabled and now >= self.due.get(key, 0):
                            self._submit(key)
                stop_event.wait(0.1)
        finally:
            self.daemon_running.clear()

    def trigger_repair(self):
        """异步受理一批任务，复用仍在执行的补齐批次。"""
        with self.lock:
            job = self._repair_status()
            if job and job['state'] == 'running':
                return job
            self.repair = (str(uuid4()), utc_now(),
                           {key: self._submit(key) for key, options in self.options.items() if options.enabled})
            return self._repair_status()

    def _repair_status(self):
        """持调度锁读取最近一批回执的公开进度。"""
        if self.repair is None:
            return None
        identity, start, receipts = self.repair
        items = []
        for task_id, receipt in receipts.items():
            if not receipt.done():
                state, reason = 'repairing', None
            elif receipt.exception() is not None:
                state, reason = 'missing', type(receipt.exception()).__name__
            else:
                result = receipt.result()
                state = 'complete' if result['status'] == 'ok' else 'missing'
                reason = result['error_summary']
            items.append(dict(source_id=task_id, state=state, reason=reason, missing_count=None))
        states = {item['state'] for item in items}
        state = ('running' if 'repairing' in states
                 else 'complete' if states == {'complete'}
                 else 'partial' if 'complete' in states else 'failed')
        return dict(id=identity, state=state, trigger='manual', requested_at=start, items=items)

    def repair_status(self):
        """并发安全地读取最近一次补齐进度。"""
        with self.lock:
            return self._repair_status()

    def close(self, *, cancel_pending=False, grace=None):
        """关停时等在途写盘提交，禁止迟到请求和超时定时器继续发布。"""
        if not cancel_pending:
            self.pool.shutdown()
            return True
        with self.lock:
            pending = []
            for worker, receipt, decision in self.active.values():
                if not worker.cancel():
                    pending.append(worker)
                with decision:
                    receipt.cancel()
        self.pool.shutdown(wait=False)
        return not wait(pending, timeout=grace).not_done
