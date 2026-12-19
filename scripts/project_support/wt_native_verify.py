"""对已安装的 wtpy 做离线 ABI 和导出检查。不初始化引擎、行情或交易通道。"""
import argparse
import ast
from contextlib import nullcontext
import ctypes
from hashlib import sha256
from importlib import metadata
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys

if not __package__:  # Python -I 不会把脚本目录放在搜索路径中
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import wtpy_package
else:
    from . import wtpy_package


WRAPPERS = {
    'WtPorter': 'WtWrapper', 'WtBtPorter': 'WtBtWrapper',
    'WtDtHelper': 'WtDtHelper', 'WtMsgQue': 'WtMQWrapper',
    'WtDtPorter': 'WtDtWrapper', 'WtDtServo': 'WtDtServoApi', 'WtExecMon': 'WtExecApi',
    'CTPLoader': 'ContractLoader', 'CTPOptLoader': 'ContractLoader', 'TraderDumper': 'TraderDumper',
}
FACTORIES = {
    'WtDataStorage': ['createDataReader', 'createWriter'],
    'WtExeFact': ['createExecFact'], 'WtRiskMonFact': ['createRiskMonFact'],
    'ParserQmtProxy': ['createParser'], 'TraderQmtProxy': ['createTrader'],
}


def required_symbols(source):
    # 仅检查实际的 self.api.<函数> 引用，忽略注释中已经删除的导出。
    return {node.attr for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Attribute) and node.value.attr == 'api'
            and isinstance(node.value.value, ast.Name) and node.value.value.id == 'self'}


def layouts(source):
    """从 WtCoreDefs 的 ctypes 字段声明计算布局，避免导入 numpy 和启动监控模块。"""
    aliases = {}

    def field_type(node):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            return field_type(node.left) * ast.literal_eval(node.right)
        if node.id in aliases:
            return aliases[node.id]
        return getattr(ctypes, node.id)

    result = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and node.targets[0].id.startswith('MAX_'):
            aliases[node.targets[0].id] = field_type(node.value)
        if not isinstance(node, ast.ClassDef) or not node.name.startswith('WTS'):
            continue
        attrs = {a.targets[0].id: a.value for a in node.body if isinstance(a, ast.Assign)}
        if '_fields_' in attrs:
            fields = [(ast.literal_eval(n), field_type(t)) for n, t in
                      (pair.elts for pair in attrs['_fields_'].elts)]
            result[node.name] = type(node.name, (ctypes.Structure,), {
                '_pack_': ast.literal_eval(attrs['_pack_']), '_fields_': fields})
    return result


def check_layouts(runtime, source, files):
    name = 'tests/WtAbiProbe' + ('.exe' if os.name == 'nt' else '')
    probe = runtime / name
    if sha256(probe.read_bytes()).hexdigest() != files.get(name):
        raise ValueError(f'ABI 验证程序与构建清单不符 {probe}')
    env = os.environ.copy()
    if os.name == 'nt':
        env['PATH'] = str(runtime) + os.pathsep + env.get('PATH', '')
    lines = subprocess.check_output([str(probe)], text=True, timeout=15, env=env).splitlines()
    classes = layouts(source)
    aliases = {'add': 'diff', 'bid_prices': 'bid_price_0', 'ask_qty': 'ask_qty_0'}
    sizes = set()
    for line in lines:
        struct, field, size = line.split()
        cls = classes[struct]
        if field == 'sizeof':
            sizes.add(struct)
            expected = ctypes.sizeof(cls)
        else:
            expected = getattr(cls, aliases.get(field, field)).offset
        if int(size) != expected:
            raise ValueError(f'{struct}.{field} C++={size}, wtpy={expected}')
    if sizes != set(classes) or not sizes:
        raise ValueError(f'ABI 检查不完整 {sizes}')
    return len(lines)


def verify(runtime):
    version = wtpy_package.verify_install(runtime)
    wrapper = Path(metadata.distribution('wtpy').locate_file('wtpy/wrapper'))
    spec = find_spec('wtpy')
    if spec is None or not spec.origin or Path(spec.origin).resolve().parent != wrapper.resolve().parent:
        raise ValueError('Python 实际导入的 wtpy 路径与发行包元数据不符')
    native = wrapper / ('x64' if os.name == 'nt' else 'linux')
    files = json.loads((native / 'manifest.json').read_bytes())['files']
    checks = check_layouts(runtime, (wrapper.parent / 'WtCoreDefs.py').read_bytes(), files)
    search = os.add_dll_directory(str(native)) if os.name == 'nt' else nullcontext()
    with search:
        # 两个 QMT 插件须绑定同一份 SDK，先固定绝对位置，避免解析到旧版本。
        sdk = ctypes.CDLL(str(native / ('QmtProxySdk.dll' if os.name == 'nt' else 'libQmtProxySdk.so')))
        exports = check_exports(wrapper, native, files)
    print(f'PASS wtpy {version} | {checks} ABI checks | {exports} exports | {sdk._name}')


def check_exports(wrapper, native, files):
    exports = 0
    for module in (*WRAPPERS, *FACTORIES):
        name = module + '.dll' if os.name == 'nt' else 'lib' + module + '.so'
        if module == 'WtExeFact':
            name = 'executer/' + name
        if name not in files:  # native-core 不包含独立数据服务、执行器和券商工具
            continue
        lib = ctypes.CDLL(str(native / name))
        symbols = (required_symbols((wrapper / (WRAPPERS[module] + '.py')).read_bytes())
                   if module in WRAPPERS else FACTORIES[module])
        missing = sorted(symbol for symbol in symbols if not hasattr(lib, symbol))
        if missing or not symbols:
            raise ValueError(f'{module} 导出检查失败 {missing}')
        if 'get_version' in symbols:
            lib.get_version.argtypes = []
            lib.get_version.restype = ctypes.c_char_p
            if not lib.get_version():
                raise ValueError(f'{module} 缺少版本号')
        exports += len(symbols)
    return exports


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, required=True)
    verify(parser.parse_args().runtime.resolve(strict=True))
