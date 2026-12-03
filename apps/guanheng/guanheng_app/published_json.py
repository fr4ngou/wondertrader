"""从配置或 WT 发布指定的目录只读打开文档。"""

import json
import os
from pathlib import Path
from time import monotonic

from guanheng_market_client.runtime_status import (
    CollectionStatusPending, StatusSnapshot, _open_status_file,
)


def contained_path(root, path):
    """解析路径，确保引用仍位于调用方允许的目录中。"""
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(Path(root).resolve()):
        raise ValueError('WT 发布路径超出读取目录')
    return resolved


def read_status_snapshot(path, _maximum=None):
    """以共享删除句柄读取一份发布，同时取得该文件的修改时间。"""
    path = Path(path)
    try:
        with _open_status_file(contained_path(path.parent, path)) as stream:
            value = json.load(stream, object_pairs_hook=_object)
            modified = os.fstat(stream.fileno()).st_mtime_ns
    except OSError as error:
        if getattr(error, 'winerror', None) in (32, 33):
            raise CollectionStatusPending() from None
        raise
    if not isinstance(value, dict):
        raise ValueError('WT 发布应为 JSON 对象')
    return StatusSnapshot(value, modified)


def _object(pairs):
    """重复键会令同一个运行开关出现两个值，保持读取结果明确。"""
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError('WT 发布包含重复字段')
        value[key] = item
    return value


def read_published(path, deadline):
    """沿调用方的读取期限取得原始 JSON 对象。"""
    if monotonic() >= deadline:
        raise TimeoutError('WT 发布读取超时')
    value = read_status_snapshot(path).value
    if monotonic() >= deadline:
        raise TimeoutError('WT 发布读取超时')
    return value
