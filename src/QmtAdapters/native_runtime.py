"""校验 WT Python 封装、策略插件和采集程序来自同一个原生运行包。"""
from hashlib import file_digest
from importlib.util import find_spec
import json
import os
from pathlib import Path


def library(name):
    return name + '.dll' if os.name == 'nt' else 'lib' + name + '.so'


def wheel_dir():
    # 在 wtpy.monitor 导入时加载 WtMsgQue 之前检查，不触发 wtpy 初始化。
    spec = find_spec('wtpy')
    if spec is None or not spec.origin:
        raise RuntimeError('未安装工程版 wtpy，请先构建 native')
    return Path(spec.origin).resolve().parent / 'wrapper' / ('x64' if os.name == 'nt' else 'linux')


def _manifest(folder):
    path = folder / 'manifest.json'
    try:
        manifest = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f'未找到有效的 WT 原生构建清单 {path}，请重新构建 native 并安装配套 wheel') from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get('files'), dict):
        raise ValueError(f'无效的 WT 原生构建清单 {path}')
    return manifest


def _verify(files, path, relative=None):
    expected = files.get(relative or path.name)
    if not expected or not path.is_file():
        raise ValueError(f'缺少 WT 原生组件或清单记录 {path}')
    with path.open('rb') as stream:
        digest = file_digest(stream, 'sha256').hexdigest()
    if digest != expected:
        raise ValueError(f'WT 原生组件与构建清单不符 {path}，请重新构建 native')
    return digest


def check_wheel(*modules, runtime=None):
    folder = wheel_dir()
    manifest = _manifest(folder)
    if runtime is not None and _manifest(runtime) != manifest:
        raise ValueError(f'wtpy 与 {runtime} 的原生构建版本不一致，请安装该运行包对应的 wheel')
    if manifest.get('schema') != 1 or manifest.get('wtpy_abi_revision') != 11:
        raise ValueError('WT 原生封装接口版本不一致，请重新构建 native')
    files = manifest['files']
    for module in modules:
        name = library(module)
        sub = 'executer/' if module == 'WtExeFact' else ''
        _verify(files, folder / sub / name, sub + name)
    return files


def check_strategy(locate):
    """加载 SDK 前核对组件，保留自定义插件路径，按配置中实际使用的文件校验。"""
    directory = locate('parser_library').parent
    files = check_wheel('WtPorter', 'WtDataStorage', 'WtExeFact', 'WtMsgQue', runtime=directory)
    for key, name in (('sdk_library', 'QmtProxySdk'), ('parser_library', 'ParserQmtProxy'),
                      ('trader_library', 'TraderQmtProxy')):
        path = locate(key)
        if path.name != library(name):
            raise ValueError(f'WT 原生插件名称不符 {path}，应为 {library(name)}')
        _verify(files, path)


def check_collection(native):
    folder = native['binaries']
    files = check_wheel('WtDtHelper', runtime=folder)
    _verify(files, native['data_helper'], library('WtDtHelper'))
    _verify(files, folder / ('QuoteFactory.exe' if os.name == 'nt' else 'QuoteFactory'))
    for name in ('WtDataStorage', 'ParserQmtProxy', 'QmtProxySdk'):
        _verify(files, folder / library(name))


def checked_reader_digest(engine, runtime):
    files = check_wheel('WtPorter', 'WtDataStorage', runtime=runtime)
    folder = wheel_dir()
    if Path(engine.__wrapper__.api._name).resolve() != (folder / library('WtPorter')).resolve():
        raise ValueError('当前引擎与已安装的 WtPorter 路径不符')
    name = library('WtDataStorage')
    return _verify(files, Path(runtime) / name)
