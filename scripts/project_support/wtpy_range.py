"""随工程版 wtpy 安装的在线与回测历史回调桥。"""
import ctypes
from contextlib import contextmanager
from datetime import datetime, timedelta
import logging
from threading import get_ident, Lock
from zoneinfo import ZoneInfo

from wtpy.ExtModuleDefs import BaseExtDataLoader
from wtpy.WtCoreDefs import FUNC_LOAD_ADJFACTS, FUNC_LOAD_HISBARS, FUNC_LOAD_HISTICKS, WTSBarStruct


_FEED = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.POINTER(WTSBarStruct), ctypes.c_uint32)
_SUSPENDED = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_uint32)
_RANGE_ARGS = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint64, ctypes.c_uint64, ctypes.c_void_p, _FEED)
_RANGE = ctypes.CFUNCTYPE(ctypes.c_bool, *_RANGE_ARGS)
_BT_RANGE = ctypes.CFUNCTYPE(ctypes.c_bool, *_RANGE_ARGS, _SUSPENDED)
_LEGACY = (FUNC_LOAD_HISBARS, FUNC_LOAD_HISBARS, FUNC_LOAD_ADJFACTS, FUNC_LOAD_HISTICKS)
_configuring = Lock()


@contextmanager
def configuration_guard():
    # 引擎是单例。CDLL 调用释放 GIL，注册与配置提交不能交错或从回调重入。
    if not _configuring.acquire(blocking=False):
        raise RuntimeError('WtEngine 正在注册加载器或提交配置')
    try:
        yield
    finally:
        _configuring.release()


def _range_callback(load, callback_type):
    shanghai = ZoneInfo('Asia/Shanghai')

    def stamp(label):
        return datetime.strptime(str(label), '%Y%m%d%H%M').replace(tzinfo=shanghai)

    @callback_type
    def callback(code, period, first, last, obj, feed, suspended=None):
        thread = get_ident()

        def check_lifetime():
            if feed is None or get_ident() != thread:
                raise RuntimeError('区间 feeder 仅在本次同步回调期间有效')

        def feeder(bars, count):
            check_lifetime()
            if not isinstance(bars, ctypes.Array) or bars._type_ is not WTSBarStruct or not 0 <= count <= len(bars):
                raise ValueError('区间 feeder 需要 WTSBarStruct 数组及有效根数')
            feed(obj, bars, count)

        def feed_suspended_days(days):
            check_lifetime()
            days = tuple(days)
            if any(type(day) is not int or not first // 10000 <= day <= last // 10000 for day in days):
                raise ValueError('停牌日期须为请求区间内的 YYYYMMDD 整数')
            for day in days:
                datetime.strptime(str(day), '%Y%m%d')
            if days:
                suspended(obj, (ctypes.c_uint32 * len(days))(*days), len(days))

        if suspended:
            feeder.suspended_days = feed_suspended_days

        try:
            # Reader 的两个标签均包含在内，Python 侧使用毫秒精度的半开区间。
            return bool(load(code.decode(), period.decode(), stamp(first),
                             stamp(last) + timedelta(milliseconds=1), feeder))
        except Exception:
            logging.getLogger(__name__).exception('WT 区间加载回调失败')
            return False
        finally:
            feed = None  # C++ 的 obj 指向本次查询的临时容器。

    return callback


@configuration_guard()
def register(wrapper, loader, legacy, extended, *, auto_trans=None):
    """注册成功后再替换原回调引用。auto_trans 仅由回测封装传入。"""
    load = getattr(loader, 'load_bars_by_range', None)
    has_range = callable(load) and getattr(load, '__func__', load) is not BaseExtDataLoader.load_bars_by_range
    had_range = getattr(wrapper, '_range_history_enabled', False)
    backtest = auto_trans is not None
    porter = 'WtBtPorter' if backtest else 'WtPorter'
    if (has_range or had_range) and wrapper._engine.__cfg_commited__:
        method = 'WtBtEngine.commitBTConfig' if backtest else 'WtEngine.commitConfig'
        raise RuntimeError(f'请在 {method} 前配置区间加载器')
    callbacks = (FUNC_LOAD_HISBARS(wrapper.on_load_fnl_his_bars),
                 FUNC_LOAD_HISBARS(wrapper.on_load_raw_his_bars),
                 FUNC_LOAD_ADJFACTS(wrapper.on_load_adj_factors),
                 FUNC_LOAD_HISTICKS(wrapper.on_load_his_ticks))
    if has_range:
        callback_type = _BT_RANGE if backtest else _RANGE
        callbacks += (_range_callback(load, callback_type),)
        extended.argtypes = [*_LEGACY, callback_type, ctypes.c_uint32]
        extended.restype = ctypes.c_bool
        if not extended(*callbacks, ctypes.sizeof(WTSBarStruct)):
            raise RuntimeError(f'{porter} 拒绝区间加载器，请在引擎配置前注册并核对 WTSBarStruct 版本')
    else:
        extras = (bool(auto_trans),) if backtest else ()
        legacy.argtypes = [*_LEGACY, *([ctypes.c_bool] if backtest else [])]
        legacy.restype = None
        legacy(*callbacks, *extras)
    wrapper._history_callbacks = callbacks
    wrapper._range_history_enabled = has_range
    wrapper._engine.__ext_data_loader__ = loader
