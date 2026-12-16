"""WT原生signals.csv只读历史；不另建目标日志或调用执行器。"""
import base64
from collections import deque
import csv
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from time import monotonic
from zoneinfo import ZoneInfo

from guanheng_market_client.runtime_status import _open_status_file
from .published_json import contained_path, read_published
from .strategy_runtime_projection import published_identity
from .wt_business_observation import read_business
from .wt_runtime_observation import (
    RuntimeObservationConfig, resolve_runtime_configuration, read_runtime_snapshot, same_execution_reference,
)
from .contracts.strategy_target_history import TargetHistoryResponse

_HEADER = b'code,target,sigprice,gentime,usertag'


class TargetHistoryChanged(ValueError):
    """原日志被替换/截断或分页前缀改变；调用者重新读取最新页。"""




def _check(deadline):
    if monotonic() >= deadline: raise TimeoutError('target history deadline')


def _cursor(value):
    """解析固定文件、长度和行边界的游标。"""
    if value is None:
        return None
    data = json.loads(base64.urlsafe_b64decode(value + '=' * (-len(value) % 4)))
    if (not isinstance(data, dict) or not isinstance(data.get('source'), str)
            or ('prefix' in data and (not isinstance(data['prefix'], str)
                                     or not re.fullmatch('[0-9a-f]{64}', data['prefix'])))
            or any(type(data.get(key)) is not int or data[key] <= 0
                   for key in ('bytes', 'modified', 'before'))):
        raise ValueError('目标记录分页游标无效')
    return data


def _encode_cursor(value):
    return base64.urlsafe_b64encode(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).decode().rstrip('=')


def _number(value, *, quantity=False):
    if not (type(value) is str and len(value) <= 64):
        raise ValueError('WT 目标记录字段无效')
    number = Decimal(value)
    if not (number.is_finite() and 0 <= number <= 9007199254740900):
        raise ValueError('WT 目标记录字段无效')
    if quantity:
        if not (number == number.to_integral_value()):
            raise ValueError('WT 目标记录字段无效')
        return int(number)
    # 原生可写科学记数；展开前先限规模，避免短指数输入膨胀成任意大字符串。
    if not (-126 <= number.as_tuple().exponent <= 126):
        raise ValueError('WT 目标记录字段无效')
    text = format(number, 'f')
    if not (len(text) <= 128):
        raise ValueError('WT 目标记录字段无效')
    return text


def _row(raw, sequence, source_id):
    values = next(csv.reader([raw.decode('utf8')], strict=True))
    if not (len(values) == 5):
        raise ValueError('WT 目标记录字段无效')
    code, target, price, clock, _tag = values
    match = re.fullmatch(r'(SSE|SZSE)\.ETF\.([0-9]{6})', code)
    if not (match is not None and re.fullmatch('[0-9]{17}', clock)):
        raise ValueError('WT 目标记录字段无效')
    stamp = datetime.strptime(clock, '%Y%m%d%H%M%S%f').replace(tzinfo=ZoneInfo('Asia/Shanghai'))
    return dict(id=f'{source_id}:{sequence}', sequence=sequence,
        changed_at=stamp.isoformat(timespec='milliseconds'), symbol=match[2]+{'SSE':'.SH','SZSE':'.SZ'}[match[1]],
        target_quantity=_number(target, quantity=True), reference_price_cny=_number(price),
        target_weight=None, strategy_version=None, reason=None)


def read_signal_history(path, logical_instance, strategy_id, limit, cursor, deadline, *, summary_symbols=()):
    """固定打开时的字节区间，正常追加留在下一次刷新。"""
    _check(deadline)
    token = _cursor(cursor)
    try:
        stream_context = _open_status_file(path)
        with stream_context as stream:
            opened = os.fstat(stream.fileno())
            source_id = f'{logical_instance}:{strategy_id}:{opened.st_dev}:{opened.st_ino}'
            # 新游标为来源身份使用定长摘要，避免长实例名超过 HTTP 游标边界。
            source_key = sha256(source_id.encode()).hexdigest()
            if token and ('prefix' not in token or token['source'] != source_key or opened.st_size < token['bytes']
                          or (opened.st_size == token['bytes'] and opened.st_mtime_ns != token['modified'])):
                raise TargetHistoryChanged()
            size = token['bytes'] if token else opened.st_size
            modified = token['modified'] if token else opened.st_mtime_ns
            remaining, sequence, changed, initial, unchanged = size, 0, 0, 0, 0
            previous, selected = {}, deque(maxlen=limit + 1)
            latest_targets = {}
            first_at = last_at = None
            incomplete = False
            prefix = sha256()

            def verify_file():
                """文件替换、缩短或原地覆盖时，旧分页需要重新读取。"""
                current = path.stat()
                if ((current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
                        or current.st_size < size
                        or current.st_size == opened.st_size and current.st_mtime_ns != opened.st_mtime_ns):
                    raise TargetHistoryChanged()

            try:
                header = stream.readline(remaining) if remaining else b''
                remaining -= len(header)
                prefix.update(header)
                if header and (header.rstrip(b'\r\n') != _HEADER or not header.endswith(b'\n')):
                    raise ValueError('目标记录表头无效')
                while remaining:
                    _check(deadline)
                    raw = stream.readline(remaining)
                    if not raw:
                        raise TargetHistoryChanged()
                    remaining -= len(raw)
                    prefix.update(raw)
                    if not raw.endswith(b'\n'):
                        incomplete = True
                        break
                    sequence += 1
                    row = _row(raw, sequence, source_id)
                    first_at = first_at or row['changed_at']
                    last_at = row['changed_at']
                    prior = previous.get(row['symbol'])
                    previous[row['symbol']] = row['target_quantity']
                    if prior == row['target_quantity']:
                        unchanged += 1
                        continue
                    if prior is None:
                        initial += 1
                    else:
                        changed += 1
                    row.update(previous_target_quantity=prior,
                        change_quantity=None if prior is None else row['target_quantity'] - prior,
                        kind='initial' if prior is None else 'changed')
                    if row['symbol'] in summary_symbols:
                        latest_targets[row['symbol']] = row
                    if token is None or sequence < token['before']:
                        selected.append(row)
            except (ValueError, UnicodeError, csv.Error, DecimalException):
                verify_file()
                # 前一页已经解析过同一字节范围；现在不能解析时应让调用方刷新游标。
                if token:
                    raise TargetHistoryChanged() from None
                raise
            verify_file()
            prefix_id = prefix.hexdigest()
            if token and token['prefix'] != prefix_id:
                raise TargetHistoryChanged()
    except FileNotFoundError:
        if token:
            raise TargetHistoryChanged() from None
        raise
    items = list(reversed(selected))[:limit]
    next_cursor = None
    if len(selected) > limit:
        next_cursor = _encode_cursor(dict(source=source_key, bytes=size, modified=modified,
                                          prefix=prefix_id, before=items[-1]['sequence']))
    _check(deadline)
    return dict(kind='wt-native-signals', source_id=source_id, snapshot_id=f'{source_id}:{size}:{modified}:{prefix_id}', raw_count=sequence,
        changed_count=changed, initial_count=initial, unchanged_count=unchanged, incomplete_tail=incomplete,
        first_at=first_at, last_at=last_at, latest_targets=sorted(latest_targets.values(), key=lambda row: row['sequence'], reverse=True)), items, next_cursor


def read_target_history(settings, strategy_id, strategy_version, limit=20, cursor=None, *, deadline) -> TargetHistoryResponse:
    """读取所选策略同代配置声明的原生目标文件。"""
    if not (type(strategy_id) is str and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}', strategy_id)
            and type(strategy_version) is str and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}', strategy_version)
            and type(limit) is int and 1 <= limit <= 100):
        raise ValueError('WT 目标记录字段无效')
    requested = dict(strategy_id=strategy_id, strategy_version=strategy_version)
    response = dict(schema_version='guanheng.strategy-target-history.v1', read_only=True,
        observed_at=datetime.now(timezone.utc).isoformat(), state='waiting', reason='WT尚未发布目标记录来源。',
        requested=requested, source=None, items=[], next_cursor=None)
    selection = RuntimeObservationConfig.from_settings(settings)
    configuration = resolve_runtime_configuration(selection, deadline)
    if configuration is None: return response
    strategies, reference, unused_state = read_business(configuration, deadline)
    if not strategies: return response
    report = strategies.get(strategy_id)
    if report is None:
        response.update(state='not_current', reason='当前所选策略没有同身份的线上目标记录。'); return response
    definition, symbols = published_identity(strategy_id, report)
    if definition['strategy_version'] != strategy_version:
        response.update(state='not_current', reason='所选版本与WT本轮发布版本不同，目标记录按精确身份读取。'); return response
    native_path = Path(reference['path']).with_name('execution.json')
    native = read_published(native_path, deadline)
    if not any(isinstance(item, dict) and item.get('id') == strategy_id
               for item in native.get('strategies', ())):
        raise ValueError('WT 配置没有所选策略')
    output = Path(native['output_directory'])
    if not output.is_absolute():
        raise ValueError('WT 输出根须为绝对路径')
    path = contained_path(output, output / 'outputs' / strategy_id / 'signals.csv')
    try: source, items, next_cursor = read_signal_history(path, configuration.instance_id, strategy_id, limit, cursor, deadline, summary_symbols=symbols)
    except FileNotFoundError:
        if cursor: raise TargetHistoryChanged() from None
        source, items, next_cursor = None, [], None
    after = read_runtime_snapshot(configuration, deadline).value
    if (not same_execution_reference(after['components'].get('execution', {}).get('business_observation'), reference)
            or resolve_runtime_configuration(selection, deadline) != configuration):
        raise ValueError('WT 目标记录字段无效')
    _check(deadline)
    if source is not None:
        response.update(state='available', source=source, items=items, next_cursor=next_cursor,
            reason='原生目标份数设置历史；重复同目标已归并。目标权重、历史算法版本和细分调整原因未记录。目标设置与实际成交分别查看。')
    return response
