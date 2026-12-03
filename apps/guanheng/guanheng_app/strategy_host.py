"""旧回测归档测试所用的回执、路径与 JSON 读取助手。"""
from __future__ import annotations

from dataclasses import dataclass
import ctypes as C
from functools import lru_cache
import json
import math
from pathlib import Path
import re
import stat
import time

SCHEMA = "nsh-run-v1"
_JSON_STRINGS = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"|("[^"\\]*(?:\\.[^"\\]*)*\\?\Z)', re.DOTALL)
_JSON_STRING_PART = re.compile(rb'[^"\\]*(?:\\.[^"\\]*)*', re.DOTALL)
_JSON_NONSTRUCTURAL = bytes(value for value in range(256) if value not in b'[]{}')

class HostError(ValueError):
    """准入/容量/协议/期限失败；保留本轮目录供处理。"""


def _check(deadline):
    if time.monotonic() >= deadline:
        raise HostError("回测总期限耗尽")


@lru_cache(maxsize=26)
def _fixed_drive(anchor):
    api = C.WinDLL("kernel32", use_last_error=True)
    api.GetDriveTypeW.argtypes, api.GetDriveTypeW.restype = [C.c_wchar_p], C.c_uint
    return api.GetDriveTypeW(anchor) == 3


def _path(value):
    path = Path(value)
    if (not path.is_absolute() or ".." in path.parts or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or any(":" in part or part.endswith((" ", ".")) for part in path.parts[1:])
            or not _fixed_drive(path.anchor)):
        raise HostError("需要本机固定盘上无逃逸、无ADS的绝对受管路径")
    for item in (*reversed(path.parents), path):
        if item.exists() or item.is_symlink():
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise HostError("受管路径包含symlink或Windows重解析点")
    return path


def _json(data, maximum, deadline):
    if type(data) is not bytes or len(data) > maximum:
        raise HostError("JSON输入类型或字节预算不合格")
    # 在解析器递归/分配之前限制结构深度；引号中的括号不计入结构。
    depth, quoted, escaped = 0, False, False
    nodes, previous = 1, b""  # 根节点及前窗最后一个非空白标记。
    for start in range(0, len(data), 65536):
        _check(deadline)
        # 字符串由C扫描整段跳过；窗口尾未闭合的引号/转义沿下一窗口继续。
        # 结构深度仍在json.loads递归或分配前核验，不逐引号执行Python循环。
        end, position = min(start + 65536, len(data)), start
        if escaped:
            position += 1
            escaped = False
        if quoted:
            position = _JSON_STRING_PART.match(data, position, end).end()
            if position == end:
                continue
            if data[position] == 92:
                escaped = True
                continue
            quoted = False
            position += 1
        segment = data[position:end]
        # 字符串换成单个0，保留“此处有子值”；尾部未闭合引号继续沿原状态跨窗。
        # 第二分支仍一次消费窗口尾，避免大量转义引号导致反复回溯。
        structural = _JSON_STRINGS.sub(rb'0\1', segment)
        opening = structural.find(b'"')
        if opening >= 0:
            structural = structural[:opening]
            quoted = True
            escaped = (len(segment)-len(segment.rstrip(b'\\'))) % 2 == 1
        # 合法JSON的每个非空容器贡献首个子值，其余子值对应字符串外的逗号。
        # 因而总节点=根1+逗号+开容器-空容器；语法仍由下方C decoder完整校验。
        # 只删除JSON的四种空白，保留跨窗空{}和[]，字符串标点已替成0。
        compact = structural.translate(None, b' \t\r\n')
        nodes += compact.count(b',') + compact.count(b'[') + compact.count(b'{')
        nodes -= compact.count(b'[]') + compact.count(b'{}')
        if compact:
            if previous + compact[:1] in (b'[]', b'{}'):
                nodes -= 1
            previous = compact[-1:]
        for char in structural.translate(None, _JSON_NONSTRUCTURAL):
            if char in (91, 123):
                depth += 1
                if depth > 24:
                    raise HostError("JSON嵌套超过预算")
            elif char in (93, 125):
                depth -= 1
    # 跨窗空容器在闭合时才扣回，完整扫描后核上限，避免暂记多1误拒精确上限。
    if nodes > 2097152:
        raise HostError("JSON节点超过预算")
    # float沿标准库相同转换；收集全部溢出，省去解码后的第二次全树遍历。
    overflow = False
    def finite(value):
        nonlocal overflow
        number = float(value)
        if not math.isfinite(number):
            overflow = True
        return number
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise HostError("JSON含重复字段")
            result[key] = value
        return result
    def invalid(value):
        raise HostError("JSON含非有限值")
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid, parse_float=finite)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise HostError("JSON格式无效") from exc
    if overflow:
        raise HostError("JSON数值溢出")
    _check(deadline)
    return value


@dataclass(frozen=True, slots=True)
class HostResult:
    run_id: str
    status: str
    reason: str
    request_sha256: str | None
    installation_sha256: str
    directory: str | None
    report_json: str | None
    pid: int | None
    exit_code: int | None
    forced: bool
    pid_reaped: bool
    pipes_joined: bool
    elapsed_ms: int
    scope: str = "isolated-raw-BT; real-source/RT/broker/production-unqualified"
