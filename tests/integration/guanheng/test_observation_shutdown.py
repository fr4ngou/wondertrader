from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import MagicMock

import pytest

from guanheng_app.observation.tasks import stock_pool


def test_shutdown_stops_baostock_worker_and_rejects_new_dispatch(monkeypatch):
    started, killed = Event(), Event()
    child = MagicMock(returncode=-9)
    child.kill.side_effect = killed.set

    def communicate(*args, **kwargs):
        started.set()
        assert killed.wait(2)
        return '', ''

    child.communicate.side_effect = communicate
    popen = MagicMock(return_value=child)
    monkeypatch.setattr(stock_pool.subprocess, 'Popen', popen)
    monkeypatch.setattr(stock_pool, '_BS_STOPPING', False)
    monkeypatch.setattr(stock_pool, '_BS_CHILDREN', set())
    with ThreadPoolExecutor() as pool:
        request = pool.submit(stock_pool.bs_batch, [], 2)
        assert started.wait(2)
        stock_pool.stop_baostock_workers()
        with pytest.raises(ValueError, match='BaoStock 子进程退出'):
            request.result(2)
    assert not stock_pool._BS_CHILDREN
    with pytest.raises(RuntimeError, match='正在停止'):
        stock_pool.bs_batch([], 2)
    popen.assert_called_once()
