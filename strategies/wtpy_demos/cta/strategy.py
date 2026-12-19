import json
from pathlib import Path

from DualThrust import StraDualThrust

_EXCLUDED = frozenset({'initial_cash', 'allocation_cash'})


def create_strategy(settings=None, *, lot=100):
    manifest = json.loads(Path(__file__).with_name('strategy.json').read_text(encoding='utf-8'))
    values = settings if settings is not None else {
        'instruments': manifest['instruments'],
        'parameters': {
            key: field['default']
            for key, field in manifest['parameters'].items()
            if key not in _EXCLUDED
        },
    }
    code, = values['instruments']
    params = {k: v for k, v in values['parameters'].items() if k not in _EXCLUDED}
    return StraDualThrust(name=values.get('instance_name', manifest['id']), code=code, lot=lot, **params)
