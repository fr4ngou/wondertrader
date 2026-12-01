"""读取A发布的原分析窗口；事实仍归QNA/原Reader，不维护行情或金融账本。"""
from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from datetime import timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import time

from .managed_local_process import _identity, _inspect, _json, _open_read
from .execution_strategy import CtaBridgeError, _need

_FIELDS = {'schema', 'analysis_ready', 'analysis', 'history', 'current_view', 'units',
           'input_sha256', 'native_output_sha256', 'native_identity', 'references',
           'factor_events', 'native_securities', 'selection', 'qualification'}


class MarketInputDeadline(CtaBridgeError):
    """已耗尽调用者给本次只读行情输入的预算。"""


def check_market_input_deadline(deadline):
    if time.monotonic() >= deadline:
        raise MarketInputDeadline('market_input_deadline')


def bind_market_window(wire, publication):
    """沿现有行情边界绑定三项市场事实；周期、配置和资本继续归调用者。"""
    from guanheng_strategy_v1 import RetainedInput, SYMBOLS
    _need(type(publication) is dict and _FIELDS <= set(publication) <= _FIELDS | {'current_auxiliary'}
          and publication['schema'] == 'guanheng.qmt-native-analysis-window.v1'
          and publication['analysis_ready'] is True
          and publication['units'] == {'price': 'CNY', 'volume': 'lot', 'amount': 'unknown'},
          'market_window_protocol')
    # 证券角色换代后，原价、因子、分析价须来自同一组实际基金；拒绝旧ETF改名复用。
    expected = set(SYMBOLS)
    _need(type(publication['native_securities']) is dict
          and type(publication['factor_events']) is dict
          and set(publication['native_securities']) == set(publication['factor_events']) == expected,
          'market_window_roles')
    updated = dict(wire)
    updated.update({key: publication[key] for key in ('history', 'analysis', 'current_view')})
    # 当前辅助由唯一纯核验证；旧发布明确移除旧请求里的可选视图，避免跨发布残留。
    updated.pop('current_auxiliary', None)
    if 'current_auxiliary' in publication:
        updated['current_auxiliary'] = publication['current_auxiliary']
    request = RetainedInput.from_dict(updated)
    _need({row.symbol for row in request.history.observations} == expected
          and {row.observation.symbol for row in request.analysis.bars} == expected,
          'market_window_roles')
    return request


def _snapshot(path, deadline, cached_identity):
    """发布者原子换名时读取已打开的一代；同一文件原地写入属于协议错误。"""
    maximum = 32*1024*1024
    before = _inspect(path)
    check_market_input_deadline(deadline)
    with _open_read(path) as stream:
        opened = os.fstat(stream.fileno())
        _need(stat.S_ISREG(opened.st_mode) and opened.st_nlink == 1
              and not (getattr(opened, 'st_file_attributes', 0) & 0x400)
              and 0 < opened.st_size <= maximum, 'market_window_file')
        # 查验与打开之间换代时，本轮等待下一次读取，不混用两代字节。
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            return None
        identity = _identity(opened)
        raw = None if identity == cached_identity else stream.read(maximum+1)
        _need(_identity(os.fstat(stream.fileno())) == identity
              and (raw is None or len(raw) == opened.st_size), 'market_window_file')
    check_market_input_deadline(deadline)
    return identity, raw


@dataclass(frozen=True)
class MarketWindowRead:
    request: object | None
    publication: dict | None
    reason: str | None


@dataclass(frozen=True)
class MarketWindowFile:
    """部署选定的源位置；只缓存最近一次解析成功的原子发布。"""
    path: Path
    max_age_seconds: float
    _cached: tuple | None = field(default=None, init=False, repr=False, compare=False)  # 当前文件身份、不可变市场输入及发布摘要。

    @classmethod
    def from_dict(cls, value):
        _need(type(value) is dict and set(value) == {'path', 'max_age_seconds'}, 'market_window_configuration')
        path, age = value['path'], value['max_age_seconds']
        _need(type(path) is str and path and Path(path).is_absolute()
              and type(age) in (int, float) and math.isfinite(age) and 1 <= age <= 604800,
              'market_window_configuration')
        return cls(Path(path), age)

    @property
    def configuration_identity(self):
        return (str(self.path), self.max_age_seconds)

    def read(self, request, *, deadline):
        """保留C唯一wire解码；源文件只替换三项市场事实，周期等由原调用者提供。"""
        from guanheng_strategy_core.contracts import canonical_bytes
        from guanheng_strategy_v1 import RetainedInput
        cached = self._cached
        try:
            snapshot = _snapshot(self.path, deadline, None if cached is None else cached[0])
        except OSError:
            return MarketWindowRead(None, None, 'market_window_unavailable')
        if snapshot is None:
            return MarketWindowRead(None, None, 'market_window_unavailable')
        identity, raw = snapshot
        if raw is None:
            _, history, analysis, current_view, auxiliary, publication = cached
            updated = replace(request, history=history, analysis=analysis, current_view=current_view,
                              current_auxiliary=auxiliary)
        else:
            value = _json(raw)
            # 只有原发布提供行情；调用者的周期和截止时间每轮独立绑定。
            small = {field.name: getattr(request, field.name) for field in fields(RetainedInput)
                     if field.name not in ('history', 'analysis', 'current_view', 'current_auxiliary')}
            wire = json.loads(canonical_bytes(small, max_bytes=65536))
            updated = bind_market_window(wire, value)
            # 新旧发布使用相同的调用者对象，避免缓存命中改变非行情字段。
            updated = replace(request, history=updated.history, analysis=updated.analysis,
                              current_view=updated.current_view, current_auxiliary=updated.current_auxiliary)
            publication = dict(schema='guanheng.retained-market-window-observation.v1',
                publication_sha256=hashlib.sha256(raw).hexdigest(),
                source_revision=updated.history.source_revision, factor_revision=updated.history.factor_revision,
                basis_date=updated.analysis.basis_date.isoformat(), known_at=updated.analysis.known_at.isoformat(),
                received_at=updated.current_view.received_at.isoformat(), units=value['units'])
            if updated.current_auxiliary is not None:
                publication['current_auxiliary_sha256'] = updated.current_auxiliary.sha256
        _need(updated.analysis.known_at <= updated.current_view.received_at, 'market_window_future')
        check_market_input_deadline(deadline)
        publication = dict(publication, units=dict(publication['units']))
        # 回调先取 decision_cutoff 后读取窗口文件时，新发布窗口可能略晚于 cutoff；
        # 保持拒用前视输入，本轮转为等待下次可用窗口而非击穿策略回调。
        if updated.current_view.received_at > request.decision_cutoff:
            return MarketWindowRead(None, publication, 'market_window_future')
        if raw is not None:
            object.__setattr__(self, '_cached', (identity, updated.history, updated.analysis,
                updated.current_view, updated.current_auxiliary, dict(publication, units=dict(publication['units']))))
        if request.decision_cutoff >= updated.current_view.received_at+timedelta(seconds=self.max_age_seconds):
            return MarketWindowRead(None, publication, 'market_window_stale')
        return MarketWindowRead(updated, publication, None)


def native_history_matches(request, mapping, context, check):
    """核声明日期窗；一条窗口外在途bar不进入纯核，缺失/冲突交调用者等待。"""
    by_symbol = {symbol: [] for symbol in mapping}
    for row in request.history.observations:
        if row.symbol not in by_symbol:
            return False
        by_symbol[row.symbol].append(row)
    for symbol, code in mapping.items():
        expected = by_symbol[symbol]
        if not expected or len(expected) > 4096:
            return False
        first = int(expected[0].trade_date.strftime('%Y%m%d'))
        last = int(expected[-1].trade_date.strftime('%Y%m%d'))
        try:
            actual = context.bars(code, 'd1', min(4096, len(expected)+1))
        except CtaBridgeError as error:
            if str(error) != 'native_read_failed':
                raise
            # Reader在发布交接或缺数据时返回不可用；沿本轮原D等待，
            # 不推进数量状态或setter，下一回调重新核对同一公开窗口。
            check()
            return False
        check()
        actual = tuple(row for row in actual if first <= row.date <= last)
        if len(actual) != len(expected):
            return False
        for row, bar in zip(actual, expected, strict=True):
            check()
            if ((row.date, row.open, row.high, row.low, row.close, row.volume, row.money)
                    != (int(bar.trade_date.strftime('%Y%m%d')), bar.open, bar.high, bar.low,
                        bar.close, bar.volume, bar.amount)):
                return False
    return True
