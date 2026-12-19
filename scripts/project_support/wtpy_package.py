"""保留官方 wtpy Python 封装，按原生运行包清单重建当前平台的 Wheel。"""
from __future__ import annotations

import argparse
import base64
import csv
from hashlib import sha256
from importlib import metadata
import io
import json
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import sys
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


UPSTREAM = '0.9.9.3'
ABI_REVISION = 7
FILENAME = f'wtpy-{UPSTREAM}-py3-none-any.whl'
URL = ('https://files.pythonhosted.org/packages/b9/2b/'
       '0c9a51019662197ab6eef07e8bea757ea70df56c25c45cd8525ed68589f8/' + FILENAME)
SHA256 = '9234a6e4d8f609fb4e40a243a52c04e2d3ebd516ab1f2f06b3b5bfeeeec6fed4'
CORE = ('WtPorter', 'WtBtPorter', 'WtDataStorage', 'WtDtHelper', 'WtMsgQue', 'WtRiskMonFact',
        'QmtProxySdk', 'ParserQmtProxy', 'TraderQmtProxy', 'executer/WtExeFact')
EXTRA = ('WtShareHelper', 'WtDataStorageAD', 'WtDtPorter', 'WtDtServo', 'WtExecMon', 'TraderDumper',
         'CTPLoader', 'CTPOptLoader', 'WtUftStraFact', 'parsers/ParserCTP', 'parsers/ParserCTPMini',
         'parsers/ParserCTPOpt', 'parsers/ParserFemas', 'parsers/ParserXTP', 'parsers/ParserShm',
         'parsers/ParserXeleSkt', 'parsers/ParserUDP', 'traders/TraderCTP', 'traders/TraderCTPMini',
         'traders/TraderCTPOpt', 'traders/TraderFemas', 'traders/TraderMocker', 'traders/TraderXTP',
         'traders/TraderYD')
PROGRAMS = ('QuoteFactory', 'tests/WtAbiProbe')
EXTRA_PROGRAMS = ('WtRunner', 'WtBtRunner', 'WtLatencyHFT', 'LoaderRunner', 'WtUftRunner', 'WtLatencyUFT',
                  'tests/TestBtPorter', 'tests/TestDtPorter', 'tests/TestExecPorter', 'tests/TestPorter',
                  'tests/TestTrader', 'tests/TestParser', 'tests/TestUnits', 'tests/QmtParserSmoke',
                  'tests/QmtPluginProbe')
WRAPPER = 'wtpy/wrapper/'
RANGE_MODULE = WRAPPER + '_range_loader.py'
RANGE_SOURCE = Path(__file__).with_name('wtpy_range.py')

# 仅对已锁定的 0.9.9.3 逐行适配，不改变策略调用方式。升级封装时逐条复查。
_SEL_ARGS = 'id, bytes(stdCode, encoding = "utf8"), bytes(period, encoding = "utf8"), count, '
_SEL_CALLBACK = 'CB_STRATEGY_GET_BAR(self.on_stra_get_bar)'
_SERVO_ARGS = 'bytes(cfgfile, encoding = "utf8"), isFile, bytes(logcfg, encoding = "utf8")'
ABI_FIXES = {
    'wtpy/ExtModuleDefs.py': [
        ('class BaseExtDataLoader:', '''class BaseExtDataLoader:

    def load_bars_by_range(self, stdCode, period, start, end, feeder) -> bool:
        """原价 K 线，北京时间 [start, end)，同步调用 feeder(bars, count)。"""
        return False''')],
    'wtpy/WtEngine.py': [
        ('''        self.__ext_data_loader__ = loader
        self.__wrapper__.register_extended_data_loader()''',
         '        self.__wrapper__.register_extended_data_loader(loader)'),
        ('''        self.__wrapper__.config(cfgfile, False)
        self.__cfg_commited__ = True''',
         '''        from wtpy.wrapper._range_loader import configuration_guard
        with configuration_guard():
            if self.__cfg_commited__:
                return
            self.__wrapper__.config(cfgfile, False)
            self.__cfg_commited__ = True''')],
    'wtpy/WtBtEngine.py': [
        ('''        self.__ext_data_loader__ = loader
        self.__wrapper__.register_extended_data_loader(bAutoTrans)''',
         '        self.__wrapper__.register_extended_data_loader(bAutoTrans, loader)'),
        ('''        self.__wrapper__.config_backtest(cfgfile, False)
        self.__cfg_commited__ = True''',
         '''        from wtpy.wrapper._range_loader import configuration_guard
        with configuration_guard():
            if self.__cfg_commited__:
                return
            self.__wrapper__.config_backtest(cfgfile, False)
            self.__cfg_commited__ = True'''),
        ('''        self.__wrapper__.run_backtest(bNeedDump = bNeedDump, bAsync = bAsync)''',
         '''        self.__wrapper__.run_backtest(bNeedDump = bNeedDump, bAsync = bAsync)
        if not bAsync:
            error = self.get_backtest_history_error()
            if error:
                raise RuntimeError(error)

    def get_backtest_history_error(self) -> str:
        """获取原生区间回测的历史数据错误。异步运行可在回放结束后检查。"""
        return self.__wrapper__.get_backtest_history_error()''')],
    'wtpy/CtaContext.py': [
        ('    def stra_sub_ticks(self, stdCode:str):',
         '''    def stra_reload_adjustment_factors(self) -> bool:
        """在在线 CTA 的串行行情回调中更新复权因子及缓存。"""
        return self.__wrapper__.cta_reload_adjustment_factors(self.__id__)

    def stra_sub_ticks(self, stdCode:str):''')],
    'wtpy/WtDataDefs.py': [
        ("NpTypeTrans = np.dtype([('exchg','S16'),('code','S32'),('trading_date','u4'),('action_date','u4'),('action_time','u4'),\\\n"
         "                ('index','i8'),('ttype','i4'),('side','i4'),('price','d'),('volume','u4'),('askorder', np.int64),('bidorder', np.int64)])",
         "NpTypeTrans = np.dtype([('exchg','S16'),('code','S32'),('trading_date','u4'),('action_date','u4'),('action_time','u4'),\\\n"
         "                ('index','i8'),('ttype','i4'),('side','i4'),('price','d'),('volume','u4'),('askorder', np.int64),('bidorder', np.int64)], align=True)"),
        ("NpTypeOrdQue = np.dtype([('exchg','S16'),('code','S32'),('trading_date','u4'),('action_date','u4'),('action_time','u4'),\\\n"
         "                ('side','u4'),('price','d'),('order_items','u4'),('qsize', np.int64),('volumes', np.uint32, 50)])",
         "NpTypeOrdQue = np.dtype([('exchg','S16'),('code','S32'),('trading_date','u4'),('action_date','u4'),('action_time','u4'),\\\n"
         "                ('side','u4'),('price','d'),('order_items','u4'),('qsize','u4'),('volumes', np.uint32, 50)], align=True)"),
        ("NpTypeOrdDtl = np.dtype([('exchg','S16'),('code','S32'),('trading_date','u4'),('action_date','u4'),('action_time','u4'),\\\n"
         "                ('index','i8'),('price','d'),('volume','u4'),('side','u4'),('otype','u4')])",
         "NpTypeOrdDtl = np.dtype([('exchg','S16'),('code','S32'),('trading_date','u4'),('action_date','u4'),('action_time','u4'),\\\n"
         "                ('index','i8'),('price','d'),('volume','u4'),('side','u4'),('otype','u4')], align=True)"),
    ],
    'wtpy/HftContext.py': [
        ('    def stra_sub_ticks(self, stdCode:str):',
         '''    def stra_reload_adjustment_factors(self) -> bool:
        """在在线 HFT 的串行行情回调中更新复权因子及缓存。"""
        reload = getattr(self.__wrapper__, 'hft_reload_adjustment_factors', None)
        return reload(self.__id__) if reload is not None else False

    def stra_sub_ticks(self, stdCode:str):'''),
        ('''        cnt =  self.__wrapper__.hft_get_bars(self.__id__, stdCode, period, count)
        if cnt == 0:
            return None

        return self.__bar_cache__[key]''',
         '''        if not self.is_backtest:
            out = []
            cnt = self.__wrapper__.hft_get_bars(self.__id__, stdCode, period, count, sink=out)
            if cnt == 0 or not out:
                return None
            self.__bar_cache__[key] = out[-1]
            return out[-1]

        cnt =  self.__wrapper__.hft_get_bars(self.__id__, stdCode, period, count)
        if cnt == 0:
            return None

        return self.__bar_cache__[key]'''),
        ('''        cnt = self.__wrapper__.hft_get_ticks(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return self.__tick_cache__[stdCode]''',
         '''        if not self.is_backtest:
            out = []
            cnt = self.__wrapper__.hft_get_ticks(self.__id__, stdCode, count, sink=out)
            if cnt == 0 or not out:
                return None
            self.__tick_cache__[stdCode] = out[-1]
            return out[-1]

        cnt = self.__wrapper__.hft_get_ticks(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return self.__tick_cache__[stdCode]'''),
        ('''        cnt = self.__wrapper__.hft_get_ordque(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return  self.__ordque_cache__[stdCode]''',
         '''        if not self.is_backtest:
            out = []
            cnt = self.__wrapper__.hft_get_ordque(self.__id__, stdCode, count, sink=out)
            if cnt == 0 or not out:
                return None
            self.__ordque_cache__[stdCode] = out[-1]
            return out[-1]

        cnt = self.__wrapper__.hft_get_ordque(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return  self.__ordque_cache__[stdCode]'''),
        ('''        if stdCode in self.__orddtl_cache__:
            #这里做一个数据长度处理
            return self.__orddtl_cache__[stdCode]

        cnt = self.__wrapper__.hft_get_orddtl(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return self.__orddtl_cache__[stdCode]''',
         '''        if not self.is_backtest:
            out = []
            cnt = self.__wrapper__.hft_get_orddtl(self.__id__, stdCode, count, sink=out)
            if cnt == 0 or not out:
                return None
            self.__orddtl_cache__[stdCode] = out[-1]
            return out[-1]

        cnt = self.__wrapper__.hft_get_orddtl(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return self.__orddtl_cache__[stdCode]'''),
        ('''        cnt = self.__wrapper__.hft_get_trans(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return self.__trans_cache__[stdCode]''',
         '''        if not self.is_backtest:
            out = []
            cnt = self.__wrapper__.hft_get_trans(self.__id__, stdCode, count, sink=out)
            if cnt == 0 or not out:
                return None
            self.__trans_cache__[stdCode] = out[-1]
            return out[-1]

        cnt = self.__wrapper__.hft_get_trans(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return self.__trans_cache__[stdCode]'''),
    ],
    # 在线与回测的 SEL 订阅均要求上下文 ID。移动到第五位的回调对应 WtPorter.h。
    'wtpy/SelContext.py': [
        ('        self.__wrapper__.sel_sub_ticks(stdCode)',
         '        self.__wrapper__.sel_sub_ticks(self.__id__, stdCode)')],
    'wtpy/wrapper/WtWrapper.py': [
        ('    def register_extended_data_loader(self):',
         '''    def cta_reload_adjustment_factors(self, id:int) -> bool:
        reload = self.api.cta_reload_adjustment_factors
        reload.argtypes = [c_ulong]
        reload.restype = c_bool
        return reload(id)

    def hft_reload_adjustment_factors(self, id:int) -> bool:
        reload = self.api.hft_reload_adjustment_factors
        reload.argtypes = [c_ulong]
        reload.restype = c_bool
        return reload(id)

    def register_extended_data_loader(self, loader=...):'''),
        ('''        self.cb_load_fnlbars = FUNC_LOAD_HISBARS(self.on_load_fnl_his_bars)
        self.cb_load_rawbars = FUNC_LOAD_HISBARS(self.on_load_raw_his_bars)
        self.cb_load_histicks = FUNC_LOAD_HISTICKS(self.on_load_his_ticks)
        self.cb_load_adjfacts = FUNC_LOAD_ADJFACTS(self.on_load_adj_factors)
        self.api.register_ext_data_loader(self.cb_load_fnlbars, self.cb_load_rawbars, self.cb_load_adjfacts, self.cb_load_histicks)''',
         '''        from ._range_loader import register
        if loader is ...:
            loader = self._engine.get_extended_data_loader()
        register(self, loader, self.api.register_ext_data_loader, self.api.register_ext_data_loader_v2)'''),
        *[(f'        loader.{method}(bytes.decode(stdCode), bytes.decode(period), self.api.feed_raw_bars)',
           f'        return loader.{method}(bytes.decode(stdCode), bytes.decode(period), self.api.feed_raw_bars)')
          for method in ('load_final_his_bars', 'load_raw_his_bars')],
        *[('        npBars = WtNpKline(isDay, forceCopy=False)' if cls == 'WtNpKline' else
           f'        {var} = {cls}(forceCopy=False)',
           f'''        config = getattr(self._engine, "__config__", None) or {{}}
        product = (config.get("env") or {{}}).get("product") or {{}}
        rollover = product.get("rollover", False)
        {var} = {cls}({"isDay, " if cls == "WtNpKline" else ""}forceCopy=rollover)''')
          for var, cls in (
              ('npBars', 'WtNpKline'),
              ('npTicks', 'WtNpTicks'),
          )],
        ('    def on_hftstra_get_transaction(self, d:int, stdCode:str, newTrans:POINTER(WTSTransStruct), count:int, isLast:bool):',
         '    def on_hftstra_get_transaction(self, id:int, stdCode:str, newTrans:POINTER(WTSTransStruct), count:int, isLast:bool):'),
        *[('        npHftData = ' + cls + '(forceCopy=False)',
           '        npHftData = ' + cls + '(forceCopy=True)')
          for cls in ('WtNpOrdQueues', 'WtNpOrdDetails', 'WtNpTransactions')],
        ('''    def hft_get_bars(self, id:int, stdCode:str, period:str, count:int):
        \'\'\'
        读取K线
        @id         策略id
        @stdCode    合约代码
        @period     周期, 如m1/m3/d1等
        @count      条数
        \'\'\'
        return self.api.hft_get_bars(id, bytes(stdCode, encoding = "utf8"), bytes(period, encoding = "utf8"), count, CB_STRATEGY_GET_BAR(self.on_stra_get_bar))''',
         '''    def hft_get_bars(self, id:int, stdCode:str, period:str, count:int, sink=None):
        \'\'\'
        读取K线
        @id         策略id
        @stdCode    合约代码
        @period     周期, 如m1/m3/d1等
        @count      条数
        \'\'\'
        np_bars = WtNpKline(bool(period) and period[0] == 'd', forceCopy=True)
        def on_bar(_id, _code, _period, firstBar, cnt, isLast):
            if cnt > 0 and firstBar:
                np_bars.set_data(firstBar, cnt)
            if isLast:
                if sink is not None:
                    sink.append(np_bars)
                else:
                    ctx = self._engine.get_context(_id)
                    if ctx is not None:
                        ctx.on_getbars(bytes.decode(_code), bytes.decode(_period), np_bars)
        return self.api.hft_get_bars(id, bytes(stdCode, encoding = "utf8"), bytes(period, encoding = "utf8"), count, CB_STRATEGY_GET_BAR(on_bar))'''),
        ('''    def hft_get_ticks(self, id:int, stdCode:str, count:int):
        \'\'\'
        读取Tick
        @id         策略id
        @stdCode    合约代码
        @count      条数
        \'\'\'
        return self.api.hft_get_ticks(id, bytes(stdCode, encoding = "utf8"), count, CB_STRATEGY_GET_TICK(self.on_stra_get_tick))''',
         '''    def hft_get_ticks(self, id:int, stdCode:str, count:int, sink=None):
        \'\'\'
        读取Tick
        @id         策略id
        @stdCode    合约代码
        @count      条数
        \'\'\'
        np_ticks = WtNpTicks(forceCopy=True)
        def on_tick(_id, _code, firstTick, cnt, isLast):
            if cnt > 0 and firstTick:
                np_ticks.set_data(firstTick, cnt)
            if isLast:
                if sink is not None:
                    sink.append(np_ticks)
                else:
                    ctx = self._engine.get_context(_id)
                    if ctx is not None:
                        ctx.on_getticks(bytes.decode(_code), np_ticks)
        return self.api.hft_get_ticks(id, bytes(stdCode, encoding = "utf8"), count, CB_STRATEGY_GET_TICK(on_tick))'''),
        ('''    def hft_get_ordque(self, id:int, stdCode:str, count:int):
        \'\'\'
        读取委托队列
        @id        策略id
        @stdCode   合约代码
        @count     条数
        \'\'\'
        return self.api.hft_get_ordque(id, bytes(stdCode, encoding = "utf8"), count, CB_HFTSTRA_GET_ORDQUE(self.on_hftstra_get_order_queue))''',
         '''    def hft_get_ordque(self, id:int, stdCode:str, count:int, sink=None):
        \'\'\'
        读取委托队列
        @id        策略id
        @stdCode   合约代码
        @count     条数
        \'\'\'
        local_ordque = WtNpOrdQueues(forceCopy=True)
        def on_ordque(_id, _code, firstItem, cnt, isLast):
            if cnt > 0 and firstItem:
                local_ordque.set_data(firstItem, cnt)
            if isLast:
                if sink is not None:
                    sink.append(local_ordque)
                else:
                    ctx = self._engine.get_context(_id)
                    if ctx is not None:
                        ctx.on_get_order_queue(bytes.decode(_code), local_ordque)
        return self.api.hft_get_ordque(id, bytes(stdCode, encoding = "utf8"), count, CB_HFTSTRA_GET_ORDQUE(on_ordque))'''),
        ('''    def hft_get_orddtl(self, id:int, stdCode:str, count:int):
        \'\'\'
        读取逐笔委托
        @id        策略id
        @stdCode   合约代码
        @count     条数
        \'\'\'
        return self.api.hft_get_orddtl(id, bytes(stdCode, encoding = "utf8"), count, CB_HFTSTRA_GET_ORDDTL(self.on_hftstra_get_order_detail))''',
         '''    def hft_get_orddtl(self, id:int, stdCode:str, count:int, sink=None):
        \'\'\'
        读取逐笔委托
        @id        策略id
        @stdCode   合约代码
        @count     条数
        \'\'\'
        local_orddtl = WtNpOrdDetails(forceCopy=True)
        def on_orddtl(_id, _code, firstItem, cnt, isLast):
            if cnt > 0 and firstItem:
                local_orddtl.set_data(firstItem, cnt)
            if isLast:
                if sink is not None:
                    sink.append(local_orddtl)
                else:
                    ctx = self._engine.get_context(_id)
                    if ctx is not None:
                        ctx.on_get_order_detail(bytes.decode(_code), local_orddtl)
        return self.api.hft_get_orddtl(id, bytes(stdCode, encoding = "utf8"), count, CB_HFTSTRA_GET_ORDDTL(on_orddtl))'''),
        ('''    def hft_get_trans(self, id:int, stdCode:str, count:int):
        \'\'\'
        读取逐笔成交
        @id        策略id
        @stdCode   合约代码
        @count     条数
        \'\'\'
        return self.api.hft_get_trans(id, bytes(stdCode, encoding = "utf8"), count, CB_HFTSTRA_GET_TRANS(self.on_hftstra_get_transaction))''',
         '''    def hft_get_trans(self, id:int, stdCode:str, count:int, sink=None):
        \'\'\'
        读取逐笔成交
        @id        策略id
        @stdCode   合约代码
        @count     条数
        \'\'\'
        local_trans = WtNpTransactions(forceCopy=True)
        def on_trans(_id, _code, firstItem, cnt, isLast):
            if cnt > 0 and firstItem:
                local_trans.set_data(firstItem, cnt)
            if isLast:
                if sink is not None:
                    sink.append(local_trans)
                else:
                    ctx = self._engine.get_context(_id)
                    if ctx is not None:
                        ctx.on_get_transaction(bytes.decode(_code), local_trans)
        return self.api.hft_get_trans(id, bytes(stdCode, encoding = "utf8"), count, CB_HFTSTRA_GET_TRANS(on_trans))'''),
        ('    def sel_get_bars(self, id:int, stdCode:str, period:str, count:int, isMain:bool):',
         '    def sel_get_bars(self, id:int, stdCode:str, period:str, count:int, isMain:bool=False):'),
        (f'        return self.api.sel_get_bars({_SEL_ARGS}isMain, {_SEL_CALLBACK})',
         f'        return self.api.sel_get_bars({_SEL_ARGS}{_SEL_CALLBACK})')],
    'wtpy/wrapper/WtBtWrapper.py': [
        ('    def register_extended_data_loader(self, bAutoTrans:bool = True):',
         '    def register_extended_data_loader(self, bAutoTrans:bool = True, loader=...):'),
        ('''        self.cb_load_fnlbars = FUNC_LOAD_HISBARS(self.on_load_fnl_his_bars)
        self.cb_load_rawbars = FUNC_LOAD_HISBARS(self.on_load_raw_his_bars)
        self.cb_load_histicks = FUNC_LOAD_HISTICKS(self.on_load_his_ticks)
        self.cb_load_adjfacts = FUNC_LOAD_ADJFACTS(self.on_load_adj_factors)
        self.api.register_ext_data_loader(self.cb_load_fnlbars, self.cb_load_rawbars, self.cb_load_adjfacts, self.cb_load_histicks, bAutoTrans)''',
         '''        from ._range_loader import register
        if loader is ...:
            loader = self._engine.get_extended_data_loader()
        register(self, loader, self.api.register_ext_data_loader, self.api.register_ext_data_loader_v2,
                 auto_trans=bool(bAutoTrans))

    def get_backtest_history_error(self) -> str:
        getter = self.api.get_backtest_history_error
        getter.argtypes = []
        getter.restype = c_char_p
        return (getter() or b"").decode("utf-8", errors="replace")'''),
        ('        npBars = WtNpKline(isDay)',
         '''        # 区间回测扩窗可能释放原生缓存，已经返回给策略的 K 线须持有副本。
        npBars = WtNpKline(isDay, forceCopy=getattr(self, "_range_history_enabled", False))''')],
    # WtDtServo.h 的两个事件回调在同步查询模式下均为空。
    'wtpy/wrapper/WtDtServoApi.py': [
        (f'        self.api.initialize({_SERVO_ARGS})',
         f'        self.api.initialize({_SERVO_ARGS}, None, None)')],
    # WtMsgQue.h 要求传入 bool confirm。保持原封装的普通发布方式。
    'wtpy/wrapper/WtMQWrapper.py': [
        ('        self.api.create_server.argtypes = [c_char_p]',
         '        self.api.create_server.argtypes = [c_char_p, c_bool]'),
        ("        return self.api.create_server(bytes(url, 'utf-8'))",
         "        return self.api.create_server(bytes(url, 'utf-8'), False)")],
}


def _adapt(path, raw, *, verify=False):
    newline = b'\r\n' if b'\r\n' in raw else b'\n'
    for old, new in ABI_FIXES[path]:
        before, after = (newline.join(text.encode().splitlines()) + newline for text in (old, new))
        if verify:
            before, after = after, before
        # 匹配完整行块，兼容上游不同文件使用的 LF 和 CRLF。
        if ((newline + raw).count(newline + before) != 1 or raw.count(before) != 1
                or (newline + raw).count(newline + after) != (newline + before).count(newline + after)):
            raise ValueError(f'wtpy {UPSTREAM} 接口发生变化，请核对 {path} 的 {old.strip()}')
        if not verify:
            raw = raw.replace(before, after, 1)
    return raw


def _target():
    if sys.maxsize > 2**32 and platform.machine().lower() in ('amd64', 'x86_64'):
        if sys.platform == 'win32':
            return 'x64', 'win_amd64'
        if sys.platform == 'linux':
            return 'linux', 'linux_x86_64'
    raise ValueError('仅支持在 Windows 或 Linux x64 构建和验证 wtpy')


def _upstream(output, source, offline):
    archive = Path(source) if source is not None else output / 'upstream' / FILENAME
    if not archive.exists() and source is None and not offline:
        archive.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=archive.parent) as work:
            part = Path(work) / FILENAME
            with urlopen(URL, timeout=120) as response, part.open('wb') as target:
                shutil.copyfileobj(response, target)
            if sha256(part.read_bytes()).hexdigest() != SHA256:
                raise ValueError('官方 wtpy 下载文件 SHA256 校验失败')
            part.replace(archive)
    raw = archive.read_bytes()
    if sha256(raw).hexdigest() != SHA256:
        raise ValueError(f'官方 wtpy 源文件 SHA256 校验失败 {archive}')
    return ZipFile(io.BytesIO(raw))


def _version(manifest):
    return f'{UPSTREAM}+gh.{sha256(manifest).hexdigest()[:16]}'


def _libraries(manifest, folder):
    """只发布运行库，Runner、测试程序和独立的券商 SDK 目录不进入 Wheel。"""
    windows = folder == 'x64'
    details = json.loads(manifest)
    if (details.get('profile') not in ('core', 'full') or details.get('wtpy') != UPSTREAM
            or details.get('system') != ('Windows' if windows else 'Linux')
            or details.get('architecture') != 'x86_64' or details.get('schema') != 1
            or details.get('wtpy_abi_revision') != ABI_REVISION):
        raise ValueError('原生运行包平台、版本或构建模式不符')
    files = details['files']
    libraries = {}
    for name, digest in files.items():
        path = PurePosixPath(name)
        if (path.is_absolute() or '..' in path.parts or '\\' in name or ':' in name
                or str(path) != name):
            raise ValueError(f'无效的原生组件相对路径 {name}')
        if str(path.parent) not in ('.', 'executer', 'parsers', 'traders'):
            continue
        if windows and path.suffix.lower() != '.dll':
            continue
        if not windows and not re.search(r'\.so(?:\.\d+)*$', name):
            continue
        libraries[name] = digest
    full = details['profile'] == 'full'
    required = CORE + EXTRA if full else CORE
    programs = PROGRAMS + EXTRA_PROGRAMS if full else PROGRAMS
    names = {name + '.dll' if windows else str(PurePosixPath(name).with_name('lib' + PurePosixPath(name).name + '.so'))
             for name in required}
    missing = names.difference(libraries)
    missing.update({name + ('.exe' if windows else '') for name in programs}.difference(files))
    if missing:
        raise ValueError(f'原生运行包不完整 {sorted(missing)}')
    return libraries


def build_wheel(runtime: Path, output: Path, *, source: Path | None = None, offline=False) -> Path:
    folder, target = _target()
    manifest = (runtime / 'manifest.json').read_bytes()
    libraries = _libraries(manifest, folder)
    version = _version(manifest)
    tag = f'py3-none-{target}'
    destination = output / f'wtpy-{version}-{tag}.whl'
    info = f'wtpy-{version}.dist-info/'
    native = f'{WRAPPER}{folder}/'
    output.mkdir(parents=True, exist_ok=True)
    with _upstream(output, source, offline) as original, TemporaryDirectory(dir=output) as temp:
        if not ABI_FIXES.keys() <= set(original.namelist()) or RANGE_MODULE in original.namelist():
            raise ValueError('wtpy 缺少待核对的封装文件')
        pending = Path(temp) / destination.name
        with ZipFile(pending, 'w') as wheel:
            record = io.StringIO(newline='')
            rows = csv.writer(record, lineterminator='\n')

            def add(name, content):
                wheel.writestr(ZipInfo(name), content, compress_type=ZIP_DEFLATED, compresslevel=1)
                digest = sha256(content).digest()
                value = base64.urlsafe_b64encode(digest).decode('ascii').rstrip('=')
                rows.writerow((name, 'sha256=' + value, len(content)))

            # Python 封装、监控前端资源、原许可证均保留。丢弃所有平台的旧原生文件。
            for path in original.namelist():
                if not path.startswith('wtpy/') or path.endswith('/'):
                    continue
                if path.startswith((WRAPPER + 'x86/', WRAPPER + 'x64/', WRAPPER + 'linux/')):
                    if not (path.startswith(native) and path.endswith('.py')):
                        continue
                raw = original.read(path)
                add(path, _adapt(path, raw) if path in ABI_FIXES else raw)
            add(RANGE_MODULE, RANGE_SOURCE.read_bytes())
            for name, expected in sorted(libraries.items()):
                data = (runtime / name).read_bytes()
                if sha256(data).hexdigest() != expected:
                    raise ValueError(f'原生组件 SHA256 校验失败 {name}')
                add(native + name, data)
            add(native + 'manifest.json', manifest)
            old = f'wtpy-{UPSTREAM}.dist-info/'
            for path in ('LICENSE', 'top_level.txt'):
                add(info + path, original.read(old + path))
            meta = original.read(old + 'METADATA').decode('utf-8')
            meta = meta.replace(f'Version: {UPSTREAM}\n', f'Version: {version}\n', 1)
            # 与 wtpy-overrides.txt 保持一致，官方的 pandas 1.3.5 不支持 Python 3.12。
            meta = meta.replace('Requires-Dist: pandas (==1.3.5)', 'Requires-Dist: pandas (==2.2.3)', 1)
            add(info + 'METADATA', meta.encode())
            add(info + 'WHEEL', ('Wheel-Version: 1.0\nGenerator: guanheng\n'
                                 f'Root-Is-Purelib: false\nTag: {tag}\n').encode())
            rows.writerow((info + 'RECORD', '', ''))
            wheel.writestr(ZipInfo(info + 'RECORD'), record.getvalue().encode())
        pending.replace(destination)
    return destination


def verify_install(runtime: Path) -> str:
    """检查当前 Python 安装的原生文件，不导入待验证的二进制。"""
    folder, _ = _target()
    manifest = (runtime / 'manifest.json').read_bytes()
    expected = _version(manifest)
    dist = metadata.distribution('wtpy')
    native = Path(dist.locate_file(f'{WRAPPER}{folder}'))
    if dist.version != expected or (native / 'manifest.json').read_bytes() != manifest:
        raise ValueError('wtpy 版本与本次原生构建不一致')
    for path in ABI_FIXES:
        _adapt(path, Path(dist.locate_file(path)).read_bytes(), verify=True)
    if Path(dist.locate_file(RANGE_MODULE)).read_bytes() != RANGE_SOURCE.read_bytes():
        raise ValueError('wtpy 在线区间回调桥与工程版本不一致')
    libraries = _libraries(manifest, folder)
    for root, files in [(runtime, json.loads(manifest)['files']), (native, libraries)]:
        for name, digest in files.items():
            if sha256((root / name).read_bytes()).hexdigest() != digest:
                raise ValueError(f'原生组件 SHA256 校验失败 {root / name}')
    for path in native.rglob('*'):
        name = path.relative_to(native).as_posix()
        if name not in libraries and re.search(r'(?i)\.(dll|so(?:\.\d+)*)$', name):
            raise ValueError(f'wtpy 存在未登记的原生库 {name}')
    return expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    tasks = parser.add_subparsers(dest='task', required=True)
    build = tasks.add_parser('build')
    build.add_argument('--runtime', type=Path, required=True)
    build.add_argument('--output', type=Path, required=True)
    build.add_argument('--source', type=Path)
    build.add_argument('--offline', action='store_true')
    tasks.add_parser('verify').add_argument('--runtime', type=Path, required=True)
    args = parser.parse_args()
    if args.task == 'verify':
        print(verify_install(args.runtime))
        return
    wheel = build_wheel(args.runtime, args.output, source=args.source, offline=args.offline)
    print(wheel)


if __name__ == '__main__':
    main()
