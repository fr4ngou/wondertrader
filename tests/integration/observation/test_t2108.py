"""保护 T2108 的均线口径及历史日期增量发布。"""

from datetime import date, timedelta

from guanheng_app.observation.simple_config import ObservationConfig
from guanheng_app.observation.simple_store import SimpleStore
from guanheng_app.observation.task_runner import TaskRunner
from guanheng_app.observation.tasks import ashare_daily


def test_t2108_counts_current_close_and_retains_history(tmp_path, monkeypatch):
    """当日收盘包含在 40 期均线内，等于均线、窗口不足及无价格分别记录。"""
    first = date(2026, 10, 22)
    days = [(first + timedelta(days=i)).isoformat() for i in range(40)]
    last = days[-1]
    history = dict(date=days[-2], above_sma40_pct=30, method_version='t2108.ashare/1')
    store = SimpleStore(tmp_path)
    store.write_dataset('t2108.ashare', [history])

    def local_daily(_, day):
        """提供四十期前复权价格及两种数据缺口。"""
        prices = {'up': 12, 'flat': 10, 'down': 8, 'short': 10, 'missing': None}
        if day != last:
            prices = {code: 10 for code in prices if code != 'short' or day != days[0]}
        return [dict(code=code, qfq_close=price) for code, price in prices.items()]

    monkeypatch.setattr(ashare_daily, 'window', lambda *_, **__: (days, last))
    monkeypatch.setattr(ashare_daily, 'local_daily', local_daily)
    config = ObservationConfig(tmp_path)
    runner = TaskRunner(store, config, [ashare_daily.t2108_spec(store, config)])
    try:
        assert runner.run_one('t2108')['status'] == 'partial'
    finally:
        runner.close()
    old, new = store.read_table('t2108.ashare').to_pylist()
    assert {key: old[key] for key in history} == history
    assert new['date'] == last and new['method_version'] == 't2108.ashare/2'
    assert (new['above_count'], new['equal_count'], new['below_count']) == (1, 1, 1)
    assert (new['market_count'], new['missing_count'], new['insufficient_count']) == (5, 1, 1)
    assert new['coverage_pct'] == 60 and new['market_above_sma40_pct'] is None
