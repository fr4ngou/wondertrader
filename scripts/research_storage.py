"""当前普通研究的配置入口；冻结源码/报告原字节保持，原生框架沿既有入口。"""
import importlib.util
import os
from pathlib import Path
import sys

from research_inputs import ResearchInputs, _sha
from storage import StorageLayout
from research_flow import flow_588000, flow_510300


layout = StorageLayout.load()
inputs = ResearchInputs(layout)
sys.path.insert(0, str(inputs.directory('research_dependencies')))


def load_json_proof(path):
    return inputs.proof(path)


def _load(name, path, *, logical=None):
    """实际编译文件用于来源证明；相对资源仍沿已批准的研究目录拓扑。"""
    path = Path(path)
    existing = sys.modules.get(name)
    if existing is not None:
        if Path(existing.__spec__.origin).resolve() != path.resolve():
            raise ValueError('research_import_identity_conflict')
        return existing
    specification = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(specification)
    if logical:
        module.__file__ = str(logical)
    sys.modules[name] = module
    try:
        exec(compile(path.read_bytes(), str(path), 'exec'), module.__dict__)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def prepare_native_imports():
    """旧run.py在导入时引用replay；先按同一冻结身份载入其原模块。"""
    native = _load('replay', inputs.named_path('legacy_replay'),
                   logical=inputs.directory('legacy_replay') / Path(inputs.named['legacy_replay']['old']).name)
    native.SOURCE = inputs.named_path('minute_588170')
    native.NATIVE = inputs.directory('native_backtest')
    for name, expected in (('native_library', native.DLL_SHA), ('native_abi', native.ABI_SHA)):
        if _sha(inputs.named_path(name)) != expected:
            raise ValueError('research_native_identity_changed')
    daily = inputs.directory('legacy_daily')
    sys.path[:0] = [str(daily), str(inputs.directory('research_dependencies'))]
    return _load('run', inputs.named_path('legacy_daily'), logical=daily / Path(inputs.named['legacy_daily']['old']).name)


def load_signals(path):
    prepare_native_imports()
    selected = inputs.unique_path(path)
    logical = inputs.directory('signals') / Path(inputs.named['signals']['old']).name
    module = _load('manual_pool_signals', selected, logical=logical)
    original = inputs.named_path('flow_original_input')
    module.trade.flow_series = lambda trace=None: flow_588000(module.trade, original, trace)
    module.funding.flow_series = lambda trace=None, accumulation_days=5, half_life=None: flow_510300(
        module.funding, original, trace, accumulation_days=accumulation_days, half_life=half_life)
    return module
