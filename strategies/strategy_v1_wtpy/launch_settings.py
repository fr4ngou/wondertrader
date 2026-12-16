import json
from math import isfinite
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent


def native_config(source, work):
    """Windows WT 以窄字符路径读取配置。中文源码目录下将公共配置放在运行目录。"""
    if sys.platform != 'win32' or str(source).isascii():
        return source
    target = work / 'wt-config' / source.name
    if not str(target).isascii():
        raise ValueError('请将 WT 运行和回测目录设置为纯英文路径')
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        target.mkdir(exist_ok=True)
        for name in ('sessions.json', 'commodities.json', 'contracts.json', 'fees.json'):
            shutil.copyfile(source / name, target / name)
    else:
        shutil.copyfile(source, target)
    return target


def effective_settings(path=None, overrides=None):
    spec = json.loads((HERE/'strategy.json').read_bytes())
    values = json.loads(path.read_bytes()) if path else dict(
        strategy=spec['id'], instruments=spec['instruments'], benchmarks=spec['benchmarks'],
        parameters={key: field['default'] for key, field in spec['parameters'].items()})
    params = values['parameters']
    params.update({k: v for k, v in (overrides or {}).items() if v is not None})
    if "use_allocation" in params and type(params["use_allocation"]) is not bool:
        raise ValueError("分账选项无效")
    if (values['strategy'] != spec['id'] or values['instruments'] != spec['instruments']
            or set(params) - {'use_allocation'} != set(spec['parameters'])
            or any(type(x) not in (int, float) or not isfinite(x) for k,x in params.items() if k != 'use_allocation')
            or not params['capital'] > params['fee_reserve'] >= 0 or not 0 < params['budget_fraction'] <= .95):
        raise ValueError('八 ETF 运行参数或固定标的无效')
    return values
