"""离线覆盖原生组件失配和默认路径迁移，测试文件均为临时字节串。"""
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'src/QmtAdapters'))
import native_runtime as native


@pytest.fixture
def installation(tmp_path, monkeypatch):
    runtime, wheel = tmp_path / 'runtime', tmp_path / 'wheel'
    monkeypatch.setattr(native, 'wheel_dir', lambda: wheel)
    names = [native.library(name) for name in (
        'WtPorter', 'WtBtPorter', 'WtDataStorage', 'WtDtHelper', 'WtMsgQue',
        'ParserQmtProxy', 'TraderQmtProxy', 'QmtProxySdk')]
    names.extend(['executer/' + native.library('WtExeFact'), 'QuoteFactory.exe' if os.name == 'nt' else 'QuoteFactory'])
    for base in (wheel, runtime):
        (base / 'executer').mkdir(parents=True)
        for name in names:
            (base / name).write_bytes(name.encode())
        files = {name: sha256(name.encode()).hexdigest() for name in names}
        (base / 'manifest.json').write_text(json.dumps(dict(files=files, schema=1, wtpy_abi_revision=7)))
    return runtime, wheel


@pytest.mark.parametrize('revision', [1, 2, 3, 4, 5, 6])
def test_old_range_build_requires_upgrade(installation, revision):
    runtime, wheel = installation
    for directory in (runtime, wheel):
        path = directory / 'manifest.json'
        path.write_text(json.dumps(dict(json.loads(path.read_bytes()), wtpy_abi_revision=revision)))
    with pytest.raises(ValueError, match='接口版本不一致'):
        native.check_wheel('WtPorter', 'WtDataStorage', runtime=runtime)


def test_reader_uses_porter_neighbour_and_rejects_other_builds(installation):
    runtime, wheel = installation
    reader = runtime / native.library('WtDataStorage')
    engine = SimpleNamespace(__wrapper__=SimpleNamespace(api=SimpleNamespace(_name=wheel / native.library('WtPorter'))))
    digest = native.checked_reader_digest(engine, runtime)
    assert digest == sha256(reader.read_bytes()).hexdigest()
    engine.__wrapper__.api._name = runtime / native.library('WtPorter')
    with pytest.raises(ValueError, match='路径不符'):
        native.checked_reader_digest(engine, runtime)
    (runtime / 'manifest.json').write_text('{"files":{}}')
    with pytest.raises(ValueError, match='版本不一致'):
        native.checked_reader_digest(engine, runtime)


def test_strategy_checks_configured_plugin_and_backtest_rejects_official_wheel(installation, tmp_path):
    runtime, wheel = installation
    paths = {key: runtime / native.library(name) for key, name in (
        ('sdk_library', 'QmtProxySdk'), ('parser_library', 'ParserQmtProxy'), ('trader_library', 'TraderQmtProxy'))}
    native.check_strategy(paths.__getitem__)
    paths['trader_library'] = tmp_path / native.library('TraderQmtProxy')
    paths['trader_library'].write_bytes(b'old')
    with pytest.raises(ValueError, match='TraderQmtProxy'):
        native.check_strategy(paths.__getitem__)
    native.check_wheel('WtBtPorter', 'WtDtHelper')
    (wheel / 'manifest.json').unlink()
    with pytest.raises(ValueError, match='构建清单'):
        native.check_wheel('WtBtPorter')


def test_factory_and_helper_checked_before_archive(installation):
    runtime, wheel = installation
    cfg = dict(binaries=runtime, data_helper=wheel / native.library('WtDtHelper'))
    native.check_collection(cfg)
    storage = runtime / native.library('WtDataStorage')
    original = storage.read_bytes()
    storage.write_bytes(b'other')
    with pytest.raises(ValueError, match='WtDataStorage'):
        native.check_collection(cfg)
    storage.write_bytes(original)
    cfg['data_helper'].write_bytes(b'other')
    with pytest.raises(ValueError, match='WtDtHelper'):
        native.check_collection(cfg)


def test_old_default_paths_migrate_without_changing_custom_paths(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'strategies'))
    import online_runtime
    monkeypatch.setattr(online_runtime, '__file__', str(tmp_path / 'strategies/online_runtime.py'))
    new = tmp_path / 'build/wt-native/runtime'
    new.mkdir(parents=True)
    (new / 'sdk.dll').touch()
    external = tmp_path / 'custom/build/qmt-adapters/runtime'
    external.mkdir(parents=True)
    (external / 'trader.dll').touch()
    mock = SimpleNamespace(folder=tmp_path, cfg={'sdk_library': 'build/qmt-adapters/runtime/sdk.dll',
                                                  'trader_library': str(external / 'trader.dll')})
    assert online_runtime.Launch.locate(mock, 'sdk_library') == new / 'sdk.dll'
    assert online_runtime.Launch.locate(mock, 'trader_library') == external / 'trader.dll'
