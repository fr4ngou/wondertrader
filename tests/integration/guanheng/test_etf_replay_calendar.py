"""核对配对日历覆盖晚于预热起点时的回测行为。"""
from datetime import date
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import grpc
import pytest


def test_replay_keeps_requested_dates_and_only_shortens_warmup():
    spec = spec_from_file_location('etf_runbt', Path(__file__).resolve().parents[3]
                                   / 'strategies/strategy_v1_wtpy/runBT.py')
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    floor = date(2024, 1, 1)
    start, end = date(2024, 9, 9), date(2024, 9, 13)
    class OutsideCalendar(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.FAILED_PRECONDITION
    def calendar(first, last):
        assert last == end
        if first < floor:
            raise OutsideCalendar()
        return [day for day in (floor, start, end) if day >= first]
    assert module.replay_calendar(calendar, start, end) == (floor, [floor, start, end])
    with pytest.raises(OutsideCalendar):
        module.replay_calendar(calendar, date(2023, 12, 29), end)
