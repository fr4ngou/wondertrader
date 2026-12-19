import json
from math import isfinite
from pathlib import Path

HERE = Path(__file__).resolve().parent
_CORE_KEYS = frozenset({'capital', 'fee_reserve', 'budget_fraction'})


def effective_settings(path=None, overrides=None):
    spec = json.loads((HERE / 'strategy.json').read_bytes())
    values = json.loads(path.read_bytes()) if path else dict(
        strategy=spec['id'],
        instruments=spec['instruments'],
        benchmarks=spec['benchmarks'],
        parameters={
            key: field['default']
            for key, field in spec['parameters'].items()
            if key in _CORE_KEYS
        },
    )
    params = values['parameters']
    params.update({k: v for k, v in (overrides or {}).items() if v is not None})
    if 'use_allocation' in params and type(params['use_allocation']) is not bool:
        raise ValueError('分账选项无效')
    if (
        values['strategy'] != spec['id']
        or values['instruments'] != spec['instruments']
        or set(params) - {'use_allocation'} != _CORE_KEYS
        or any(type(x) not in (int, float) or not isfinite(x) for k, x in params.items() if k != 'use_allocation')
        or not params['capital'] > params['fee_reserve'] >= 0
        or not 0 < params['budget_fraction'] <= 0.95
    ):
        raise ValueError('八 ETF 运行参数或固定标的无效')
    return values
