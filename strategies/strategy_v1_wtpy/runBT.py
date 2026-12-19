"""八 ETF 日线 CTA 回测（薄转发至通用宿主 strategies.host.BacktestRunner）。"""
from datetime import timedelta
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))
for parent in HERE.parents:
    if (parent / 'strategies' / 'host' / '__init__.py').is_file():
        sys.path.insert(0, str(parent))
        break
from strategies.host.__main__ import forward_script_backtest
from strategies.host.runner import BacktestRunner


def replay_calendar(calendar, first_day, start, end):
    """交易日历只限制预热范围，实际回测起止日由调用者指定。"""
    if start < first_day:
        raise ValueError('本地交易日历未覆盖回测起始日')
    warmup = max(first_day, start - timedelta(days=365))
    return warmup, calendar(warmup, end)


def run(start, end, *, capital='1000000', reserve='5', budget=0.8, settings=None, shared=None):
    payload = dict(settings) if isinstance(settings, dict) else dict(
        parameters=dict(capital=float(capital), fee_reserve=float(reserve), budget_fraction=float(budget))
    )
    with TemporaryDirectory() as tmp:
        md_path = None
        if shared is not None:
            md_path = Path(tmp) / 'market-data.json'
            md_path.write_text(json.dumps(shared), encoding='utf-8')
        return BacktestRunner().run(
            'resonance_v1',
            start=start,
            end=end,
            params=payload,
            market_data_config=md_path,
        )


def main():
    print(forward_script_backtest(HERE))


if __name__ == '__main__':
    main()
