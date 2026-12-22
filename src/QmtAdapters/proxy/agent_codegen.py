"""配对/更新模型时从 SDK 的 proto 生成 QMT Python 3.6 可直接执行的编码函数。"""
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from google.protobuf.descriptor_pb2 import FieldDescriptorProto as Field, FileDescriptorSet
from grpc_tools import protoc


def descriptors(root):
    with TemporaryDirectory() as tmp:
        target = Path(tmp) / 'market.pb'
        if protoc.main(['protoc', '-I' + str(root), '-I' + str(files('grpc_tools') / '_proto'),
                        '--include_imports',
                        '--descriptor_set_out=' + str(target),
                        'qmt/proxy/v1/history.proto', 'qmt/proxy/v1/market.proto']):
            raise ValueError('cannot compile QMT market descriptors')
        return FileDescriptorSet.FromString(target.read_bytes())


def _tag(number, wire):
    value = (number << 3) | wire
    data = bytearray()
    while value >= 128:
        data.append((value & 127) | 128)
        value >>= 7
    data.append(value)
    return bytes(data)


# 这些辅助函数随生成代码冻结。QMT 运行时不加载描述符、protoc 或第三方模块。
_RUNTIME = '''
import struct
from types import GeneratorType

_pb_double = struct.Struct('<d').pack


def _pb_int(value, low=0, high=1 << 64):
    if type(value) is not int or not low <= value < high:
        raise ValueError('invalid protobuf integer')
    if value < 0:
        value += 1 << 64
    result = bytearray()
    while value >= 128:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def _pb_bytes(value):
    return _pb_int(len(value)) + value
'''

_INTS = {Field.TYPE_INT32: (-(1 << 31), 1 << 31), Field.TYPE_UINT32: (0, 1 << 32),
         Field.TYPE_INT64: (-(1 << 63), 1 << 63), Field.TYPE_UINT64: (0, 1 << 64)}


def _expression(field, value):
    if field.type in _INTS:
        lo, hi = _INTS[field.type]
        wire, expr = 0, f'_pb_int({value}, {lo}, {hi})'
    elif field.type == Field.TYPE_DOUBLE:
        wire, expr = 1, f'_pb_double({value})'
    elif field.type == Field.TYPE_STRING:
        wire, expr = 2, f"_pb_bytes({value}.encode('utf-8'))"
    elif field.type == Field.TYPE_MESSAGE:
        name = field.type_name.rsplit('.', 1)[1]
        wire, expr = 2, f'_pb_bytes(_pb_{name}({value}))'
    else:
        raise ValueError(f'unsupported Agent field {field.name} type {field.type}')
    return f'{_tag(field.number, wire)!r} + {expr}'


def encoder_source(schema):
    """只生成 Agent 负责的消息。TickBatch 的游标、类型、缺口等由 Proxy 填写。"""
    messages = {m.name: m for file in schema.file if file.package == 'qmt.proxy.v1'
                for m in file.message_type}
    lines = [_RUNTIME]
    seen = set()

    def emit(name):
        if name in seen:
            return
        seen.add(name)
        fields = [f for f in messages[name].field if name != 'TickBatch' or f.name == 'ticks']
        if not fields:
            raise ValueError(f'missing fields for {name}')
        for f in fields:
            if f.type == Field.TYPE_MESSAGE:
                if not f.type_name.startswith('.qmt.proxy.v1.'):
                    raise ValueError(f'unsupported Agent message {f.type_name}')
                emit(f.type_name.rsplit('.', 1)[1])
            if ((f.HasField('oneof_index') and not f.proto3_optional)
                    or (f.label == Field.LABEL_REPEATED and f.type != Field.TYPE_MESSAGE)):
                raise ValueError(f'unsupported Agent field {name}.{f.name}')
        keys = tuple(f.name for f in fields)
        lines.extend(['', f'def _pb_{name}(row):',
                      f'    if not isinstance(row, dict) or not row.keys() <= {set_literal(keys)}:',
                      f"        raise ValueError('invalid {name}')", '    parts = []'])
        for f in fields:
            ref = f'row[{f.name!r}]'
            lines.append(f'    if {f.name!r} in row:')
            if f.label == Field.LABEL_REPEATED:
                lines.extend([f'        if not isinstance({ref}, (list, tuple, GeneratorType)):',
                              f"            raise ValueError('invalid {name}.{f.name}')",
                              f'        for item in {ref}:',
                              f'            parts.append({_expression(f, "item")})'])
            else:
                lines.append(f'        parts.append({_expression(f, ref)})')
        lines.append("    return b''.join(parts)")

    for root in ('QueryBarsResponse', 'QueryBarsBatchResponse', 'TickBatch'):
        emit(root)
    return '\n'.join(lines) + '\n'


def set_literal(keys):
    # 保持描述符顺序，确保不同进程生成完全相同的模型。
    return '{' + ', '.join(map(repr, keys)) + '}'


def market_source():
    return encoder_source(descriptors(Path(__file__).resolve().parents[3] / 'proto'))


def inline_market_codec(source):
    marker = 'from proxy.agent_codegen import market_source\nexec(market_source())'
    if source.count(marker) != 1:
        raise ValueError('missing Agent codec insertion point')
    return source.replace(marker, market_source())
