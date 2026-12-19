"""用小型发行包验证离线组装，不依赖编译器、网络或已安装的 wtpy。"""
import base64
from concurrent.futures import ThreadPoolExecutor
import csv
import ctypes
from ctypes import c_bool, c_char_p, c_ulong
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from importlib.metadata import PathDistribution
import io
import json
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
from project_support import wtpy_package as pack


# 保持最小片段的原始调用形态，替换与验证均使用合成的本地测试包。
FIXTURES = {
    'wtpy/ExtModuleDefs.py': '''class BaseExtDataLoader:
    def load_adj_factors(self, *args):
        return False
''',
    'wtpy/WtEngine.py': '''class WtEngine:
    __cfg_commited__ = False

    def set_extended_data_loader(self, loader):
        self.__ext_data_loader__ = loader
        self.__wrapper__.register_extended_data_loader()

    def get_extended_data_loader(self):
        return self.__ext_data_loader__

    def commitConfig(self):
        cfgfile = '{}'
        self.__wrapper__.config(cfgfile, False)
        self.__cfg_commited__ = True
''',
    'wtpy/WtBtEngine.py': '''class WtBtEngine:
    __cfg_commited__ = False

    def set_extended_data_loader(self, loader, bAutoTrans:bool = True):
        self.__ext_data_loader__ = loader
        self.__wrapper__.register_extended_data_loader(bAutoTrans)

    def get_extended_data_loader(self):
        return self.__ext_data_loader__

    def commitBTConfig(self):
        cfgfile = '{}'
        self.__wrapper__.config_backtest(cfgfile, False)
        self.__cfg_commited__ = True

    def run_backtest(self, bAsync:bool = False, bNeedDump:bool = True):
        self.__wrapper__.run_backtest(bNeedDump = bNeedDump, bAsync = bAsync)
''',
    'wtpy/wrapper/WtBtWrapper.py': '''class WtBtWrapper:
    def on_stra_get_bar(self, isDay, curBar, count):
        npBars = WtNpKline(isDay)
        npBars.set_data(curBar, count)
        return npBars

    def register_extended_data_loader(self, bAutoTrans:bool = True):
        self.cb_load_fnlbars = FUNC_LOAD_HISBARS(self.on_load_fnl_his_bars)
        self.cb_load_rawbars = FUNC_LOAD_HISBARS(self.on_load_raw_his_bars)
        self.cb_load_histicks = FUNC_LOAD_HISTICKS(self.on_load_his_ticks)
        self.cb_load_adjfacts = FUNC_LOAD_ADJFACTS(self.on_load_adj_factors)
        self.api.register_ext_data_loader(self.cb_load_fnlbars, self.cb_load_rawbars, self.cb_load_adjfacts, self.cb_load_histicks, bAutoTrans)
''',
    'wtpy/WtDataDefs.py': '''NpTypeTrans = np.dtype([('exchg','S16'),('code','S32'),('trading_date','u4'),('action_date','u4'),('action_time','u4'),\\
                ('index','i8'),('ttype','i4'),('side','i4'),('price','d'),('volume','u4'),('askorder', np.int64),('bidorder', np.int64)])

NpTypeOrdQue = np.dtype([('exchg','S16'),('code','S32'),('trading_date','u4'),('action_date','u4'),('action_time','u4'),\\
                ('side','u4'),('price','d'),('order_items','u4'),('qsize', np.int64),('volumes', np.uint32, 50)])

NpTypeOrdDtl = np.dtype([('exchg','S16'),('code','S32'),('trading_date','u4'),('action_date','u4'),('action_time','u4'),\\
                ('index','i8'),('price','d'),('volume','u4'),('side','u4'),('otype','u4')])
''',
    'wtpy/wrapper/WtWrapper.py': '''class WtWrapper:
    def on_stra_get_bar(self, isDay, curBar, count):
        npBars = WtNpKline(isDay, forceCopy=False)
        npBars.set_data(curBar, count)
        return npBars

    def on_stra_get_tick(self, curTick, count):
        npTicks = WtNpTicks(forceCopy=False)
        npTicks.set_data(curTick, count)
        return npTicks

    def on_hftstra_get_order_queue(self, id:int, stdCode:str, newOrdQue:POINTER(WTSOrdQueStruct), count:int, isLast:bool):
        engine = self._engine
        ctx = engine.get_context(id)
        npHftData = WtNpOrdQueues(forceCopy=False)
        npHftData.set_data(newOrdQue, count)
        if ctx is not None:
            ctx.on_get_order_queue(bytes.decode(stdCode), npHftData)

    def on_hftstra_get_order_detail(self, id:int, stdCode:str, newOrdDtl:POINTER(WTSOrdDtlStruct), count:int, isLast:bool):
        engine = self._engine
        ctx = engine.get_context(id)
        npHftData = WtNpOrdDetails(forceCopy=False)
        npHftData.set_data(newOrdDtl, count)
        if ctx is not None:
            ctx.on_get_order_detail(bytes.decode(stdCode), npHftData)

    def on_hftstra_get_transaction(self, d:int, stdCode:str, newTrans:POINTER(WTSTransStruct), count:int, isLast:bool):
        engine = self._engine
        ctx = engine.get_context(id)
        npHftData = WtNpTransactions(forceCopy=False)
        npHftData.set_data(newTrans, count)
        if ctx is not None:
            ctx.on_get_transaction(bytes.decode(stdCode), npHftData)

    def hft_get_bars(self, id:int, stdCode:str, period:str, count:int):
        \'\'\'
        读取K线
        @id         策略id
        @stdCode    合约代码
        @period     周期, 如m1/m3/d1等
        @count      条数
        \'\'\'
        return self.api.hft_get_bars(id, bytes(stdCode, encoding = "utf8"), bytes(period, encoding = "utf8"), count, CB_STRATEGY_GET_BAR(self.on_stra_get_bar))

    def hft_get_ticks(self, id:int, stdCode:str, count:int):
        \'\'\'
        读取Tick
        @id         策略id
        @stdCode    合约代码
        @count      条数
        \'\'\'
        return self.api.hft_get_ticks(id, bytes(stdCode, encoding = "utf8"), count, CB_STRATEGY_GET_TICK(self.on_stra_get_tick))

    def hft_get_ordque(self, id:int, stdCode:str, count:int):
        \'\'\'
        读取委托队列
        @id        策略id
        @stdCode   合约代码
        @count     条数
        \'\'\'
        return self.api.hft_get_ordque(id, bytes(stdCode, encoding = "utf8"), count, CB_HFTSTRA_GET_ORDQUE(self.on_hftstra_get_order_queue))

    def hft_get_orddtl(self, id:int, stdCode:str, count:int):
        \'\'\'
        读取逐笔委托
        @id        策略id
        @stdCode   合约代码
        @count     条数
        \'\'\'
        return self.api.hft_get_orddtl(id, bytes(stdCode, encoding = "utf8"), count, CB_HFTSTRA_GET_ORDDTL(self.on_hftstra_get_order_detail))

    def hft_get_trans(self, id:int, stdCode:str, count:int):
        \'\'\'
        读取逐笔成交
        @id        策略id
        @stdCode   合约代码
        @count     条数
        \'\'\'
        return self.api.hft_get_trans(id, bytes(stdCode, encoding = "utf8"), count, CB_HFTSTRA_GET_TRANS(self.on_hftstra_get_transaction))

    def register_extended_data_loader(self):
        self.cb_load_fnlbars = FUNC_LOAD_HISBARS(self.on_load_fnl_his_bars)
        self.cb_load_rawbars = FUNC_LOAD_HISBARS(self.on_load_raw_his_bars)
        self.cb_load_histicks = FUNC_LOAD_HISTICKS(self.on_load_his_ticks)
        self.cb_load_adjfacts = FUNC_LOAD_ADJFACTS(self.on_load_adj_factors)
        self.api.register_ext_data_loader(self.cb_load_fnlbars, self.cb_load_rawbars, self.cb_load_adjfacts, self.cb_load_histicks)

    def on_load_fnl_his_bars(self, stdCode, period):
        loader = self._engine.get_extended_data_loader()
        loader.load_final_his_bars(bytes.decode(stdCode), bytes.decode(period), self.api.feed_raw_bars)

    def on_load_raw_his_bars(self, stdCode, period):
        loader = self._engine.get_extended_data_loader()
        loader.load_raw_his_bars(bytes.decode(stdCode), bytes.decode(period), self.api.feed_raw_bars)

    def sel_get_bars(self, id:int, stdCode:str, period:str, count:int, isMain:bool):
        return self.api.sel_get_bars(id, bytes(stdCode, encoding = "utf8"), bytes(period, encoding = "utf8"), count, isMain, CB_STRATEGY_GET_BAR(self.on_stra_get_bar))
''',
    'wtpy/CtaContext.py': '''class CtaContext:
    def stra_sub_ticks(self, stdCode:str):
        self.__wrapper__.cta_sub_ticks(self.__id__, stdCode)
''',
    'wtpy/HftContext.py': '''class HftContext:
    def stra_get_bars(self, stdCode:str, period:str, count:int) -> WtNpKline:
        key = "%s#%s" % (stdCode, period)
        cnt =  self.__wrapper__.hft_get_bars(self.__id__, stdCode, period, count)
        if cnt == 0:
            return None

        return self.__bar_cache__[key]

    def stra_get_ticks(self, stdCode:str, count:int) -> WtNpTicks:
        cnt = self.__wrapper__.hft_get_ticks(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return self.__tick_cache__[stdCode]

    def stra_get_order_queue(self, stdCode:str, count:int) -> WtNpOrdQueues:
        cnt = self.__wrapper__.hft_get_ordque(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return  self.__ordque_cache__[stdCode]

    def stra_get_order_detail(self, stdCode:str, count:int) -> WtNpOrdDetails:
        if stdCode in self.__orddtl_cache__:
            #这里做一个数据长度处理
            return self.__orddtl_cache__[stdCode]

        cnt = self.__wrapper__.hft_get_orddtl(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return self.__orddtl_cache__[stdCode]

    def stra_get_transaction(self, stdCode:str, count:int) -> WtNpTransactions:
        cnt = self.__wrapper__.hft_get_trans(self.__id__, stdCode, count)
        if cnt == 0:
            return None
        
        return self.__trans_cache__[stdCode]

    def stra_sub_ticks(self, stdCode:str):
        self.__wrapper__.hft_sub_ticks(self.__id__, stdCode)
''',
    'wtpy/SelContext.py': '''class SelContext:
    def stra_sub_ticks(self, stdCode:str):
        self.__wrapper__.sel_sub_ticks(stdCode)
''',
    'wtpy/wrapper/WtDtServoApi.py': '''class WtDtServoApi:
    def initialize(self, cfgfile:str, isFile:bool, logcfg:str = 'logcfg.yaml'):
        self.api.initialize(bytes(cfgfile, encoding = "utf8"), isFile, bytes(logcfg, encoding = "utf8"))
''',
    'wtpy/wrapper/WtMQWrapper.py': '''class WtMQWrapper:
    def __init__(self, api):
        self.api = api
        self.api.create_server.argtypes = [c_char_p]

    def create_server(self, url:str):
        return self.api.create_server(bytes(url, 'utf-8'))
''',
}


class WheelTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.output = Path(home.name)
        self.runtime = self.output / 'runtime'
        self.source = self.output / 'input.whl'
        with ZipFile(self.source, 'w') as z:
            z.writestr('wtpy/__init__.py', 'from .wrapper import WtWrapper')
            for path, text in FIXTURES.items():
                z.writestr(path, text.replace('\n', '\r\n'))
            z.writestr('wtpy/monitor/static/index.html', '<html/>')
            for path in ('x64/WtPorter.dll', 'x86/TraderDumper.dll', 'linux/libWtPorter.so',
                         'linux/traders/libxtptraderapi.so', 'x64/parsers/xtpquoteapi.dll'):
                z.writestr('wtpy/wrapper/' + path, 'old binary')
            info = 'wtpy-0.9.9.3.dist-info/'
            z.writestr(info + 'LICENSE', 'original license')
            z.writestr(info + 'top_level.txt', 'wtpy\n')
            z.writestr(info + 'METADATA', 'Name: wtpy\nVersion: 0.9.9.3\nRequires-Dist: pandas (==1.3.5)\n')
        self.enterContext(patch.object(pack, 'SHA256', sha256(self.source.read_bytes()).hexdigest()))

    def stage(self, windows=False, full=False):
        names = pack.CORE + pack.EXTRA if full else pack.CORE
        libraries = [f'{name}.dll' if windows else
                     str(Path(name).with_name('lib' + Path(name).name + '.so')).replace('\\', '/')
                     for name in names]
        libraries.append('boost.dll' if windows else 'libboost.so.1')
        manifest = {}
        programs = pack.PROGRAMS + pack.EXTRA_PROGRAMS if full else pack.PROGRAMS
        exes = [name + ('.exe' if windows else '') for name in programs]
        for name in libraries + exes + ['tests/no.dll', 'sdk/unused.so']:
            path = self.runtime / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(name.encode())
            manifest[name] = sha256(path.read_bytes()).hexdigest()
        (self.runtime / 'manifest.json').write_text(json.dumps(dict(
            schema=1, wtpy=pack.UPSTREAM, wtpy_abi_revision=pack.ABI_REVISION,
            architecture='x86_64', system='Windows' if windows else 'Linux',
            profile='full' if full else 'core', files=manifest)), encoding='utf8')
        return libraries

    def build(self):
        return pack.build_wheel(self.runtime, self.output, source=self.source, offline=True)

    def test_pack_preserves_python_and_uses_only_project_native_files(self):
        for folder, target in [('x64', 'win_amd64'), ('linux', 'linux_x86_64')]:
            with self.subTest(target=target), patch.object(pack, '_target', return_value=(folder, target)):
                expected = self.stage(windows=folder == 'x64', full=True)
                wheel = self.build()
                original = wheel.read_bytes()
                self.assertTrue(wheel.name.endswith(f'-py3-none-{target}.whl'))
                self.assertEqual(self.build().read_bytes(), original)
                with ZipFile(wheel) as z:
                    self.assertEqual(z.read('wtpy/monitor/static/index.html'), b'<html/>')
                    self.assertIn(b'register_ext_data_loader_v2', z.read('wtpy/wrapper/WtBtWrapper.py'))
                    self.assertNotIn(b'old binary', [z.read(n) for n in z.namelist()])
                    native = f'wtpy/wrapper/{folder}/'
                    self.assertEqual({n.removeprefix(native) for n in z.namelist() if n.startswith(native)},
                                     {*expected, 'manifest.json'})
                    info = next(n for n in z.namelist() if n.endswith('/WHEEL')).removesuffix('WHEEL')
                    self.assertIn(f'Tag: py3-none-{target}', z.read(info + 'WHEEL').decode())
                    self.assertIn(b'Root-Is-Purelib: false', z.read(info + 'WHEEL'))
                    self.assertIn(b'Version: 0.9.9.3+gh.', z.read(info + 'METADATA'))
                    self.assertIn(b'pandas (==2.2.3)', z.read(info + 'METADATA'))
                    self.assertEqual(z.read(info + 'LICENSE'), b'original license')
                    rows = list(csv.reader(io.StringIO(z.read(info + 'RECORD').decode())))
                    self.assertEqual([r[0] for r in rows], z.namelist())
                    for name, digest, size in rows[:-1]:
                        data = z.read(name)
                        self.assertEqual(int(size), len(data))
                        actual = base64.urlsafe_b64encode(sha256(data).digest()).decode().rstrip('=')
                        self.assertEqual(digest, 'sha256=' + actual)
                    self.assertEqual(rows[-1], [info + 'RECORD', '', ''])
                    site = self.output / target
                    z.extractall(site)
                with patch.object(pack.metadata, 'distribution', return_value=PathDistribution(site / info)):
                    self.assertIn(pack.verify_install(self.runtime), wheel.name)
                    bridge = site / pack.RANGE_MODULE
                    original = bridge.read_bytes()
                    bridge.write_bytes(b'old bridge')
                    with self.assertRaisesRegex(ValueError, '回调桥'):
                        pack.verify_install(self.runtime)
                    bridge.write_bytes(original)
                    context = site / 'wtpy/SelContext.py'
                    adapted = context.read_bytes()
                    context.write_bytes(FIXTURES['wtpy/SelContext.py'].encode())
                    with self.assertRaisesRegex(ValueError, 'SelContext'):
                        pack.verify_install(self.runtime)
                    context.write_bytes(adapted)
                    (site / native / expected[0]).write_bytes(b'stale')
                    with self.assertRaisesRegex(ValueError, 'SHA256'):
                        pack.verify_install(self.runtime)

    @patch.object(pack, '_target', return_value=('linux', 'linux_x86_64'))
    def test_packaged_wrapper_calls_match_native_arguments(self, _):
        self.stage()
        api = Mock()
        class _DummyStruct(ctypes.Structure):
            pass
        scope = dict(
            c_bool=c_bool, c_char_p=c_char_p, c_ulong=c_ulong,
            POINTER=ctypes.POINTER,
            WTSOrdQueStruct=_DummyStruct, WTSOrdDtlStruct=_DummyStruct, WTSTransStruct=_DummyStruct,
            WtNpKline=object, WtNpTicks=object, WtNpOrdQueues=object, WtNpOrdDetails=object, WtNpTransactions=object,
            CB_STRATEGY_GET_BAR=lambda f: f, CB_STRATEGY_GET_TICK=lambda f: f,
            CB_HFTSTRA_GET_ORDQUE=lambda f: f, CB_HFTSTRA_GET_ORDDTL=lambda f: f, CB_HFTSTRA_GET_TRANS=lambda f: f,
        )
        try:
            import numpy as np
        except ImportError:
            class _FakeNp:
                int64 = 'i8'
                uint32 = 'u4'
                @staticmethod
                def dtype(fields, align=False):
                    sizes = {'S16': (16, 1), 'S32': (32, 1), 'u4': (4, 4), 'i4': (4, 4), 'i8': (8, 8), 'u8': (8, 8), 'd': (8, 8)}
                    offset, max_align, out = 0, 1, {}
                    for item in fields:
                        name, code = item[0], item[1]
                        count = item[2] if len(item) == 3 else 1
                        sz, al = sizes[code]
                        if align:
                            offset = (offset + al - 1) // al * al
                            max_align = max(max_align, al)
                        out[name] = (code, offset)
                        offset += sz * count
                    if align:
                        offset = (offset + max_align - 1) // max_align * max_align
                    return type('FakeDtype', (), {'itemsize': offset, 'fields': out})()
            np = _FakeNp
        scope['np'] = np
        with ZipFile(self.build()) as wheel:
            for path in pack.ABI_FIXES:
                exec(wheel.read(path), scope)
        for name, expected_size, expected_offsets in (
            ('NpTypeOrdQue', 280, {
                'exchg': 0, 'code': 16, 'trading_date': 48, 'action_date': 52, 'action_time': 56,
                'side': 60, 'price': 64, 'order_items': 72, 'qsize': 76, 'volumes': 80,
            }),
            ('NpTypeOrdDtl', 96, {
                'exchg': 0, 'code': 16, 'trading_date': 48, 'action_date': 52, 'action_time': 56,
                'index': 64, 'price': 72, 'volume': 80, 'side': 84, 'otype': 88,
            }),
            ('NpTypeTrans', 112, {
                'exchg': 0, 'code': 16, 'trading_date': 48, 'action_date': 52, 'action_time': 56,
                'index': 64, 'ttype': 72, 'side': 76, 'price': 80, 'volume': 88, 'askorder': 96, 'bidorder': 104,
            }),
        ):
            dt = scope[name]
            self.assertEqual(dt.itemsize, expected_size)
            self.assertEqual({k: v[1] for k, v in dt.fields.items()}, expected_offsets)
        online = scope['WtWrapper']()
        online.api = api
        hft = scope['HftContext']()
        hft.__id__ = 7
        hft.__wrapper__ = online
        api.hft_reload_adjustment_factors.return_value = True
        self.assertTrue(hft.stra_reload_adjustment_factors())
        api.hft_reload_adjustment_factors.assert_called_once_with(7)
        self.assertEqual(api.hft_reload_adjustment_factors.argtypes, [c_ulong])
        self.assertIs(api.hft_reload_adjustment_factors.restype, c_bool)
        hft.__wrapper__ = scope['WtBtWrapper']()
        self.assertFalse(hft.stra_reload_adjustment_factors())
        online.on_stra_get_bar = Mock()
        for args in ((), (True,)):
            online.sel_get_bars(9, 'SSE.ETF.510300', 'm5', 60, *args)
            api.sel_get_bars.assert_called_with(9, b'SSE.ETF.510300', b'm5', 60, online.on_stra_get_bar)
        context = scope['SelContext']()
        context.__id__ = 9
        context.__wrapper__ = api
        context.stra_sub_ticks('SSE.ETF.510300')
        api.sel_sub_ticks.assert_called_once_with(9, 'SSE.ETF.510300')
        servo = scope['WtDtServoApi']()
        servo.api = api
        servo.initialize('wt.yaml', True)
        api.initialize.assert_called_once_with(b'wt.yaml', True, b'logcfg.yaml', None, None)
        scope['WtMQWrapper'](api).create_server('inproc://sample')
        self.assertEqual(api.create_server.argtypes, [c_char_p, c_bool])
        api.create_server.assert_called_once_with(b'inproc://sample', False)

    def test_adaptation_requires_exactly_one_upstream_match(self):
        path = 'wtpy/SelContext.py'
        raw = FIXTURES['wtpy/SelContext.py'].encode()
        for broken in (raw + raw, raw.replace(b'stdCode)', b'other)')):
            with self.assertRaisesRegex(ValueError, 'SelContext'):
                pack._adapt(path, broken)

    @patch.object(pack, '_target', return_value=('linux', 'linux_x86_64'))
    def test_live_loader_registration_and_range_lifetime(self, _):
        from project_support.wt_native_verify import required_symbols

        class Bar(ctypes.Structure):
            _fields_ = [('close', ctypes.c_double)]

        # 只在内存中加载本次打包的 Python 代码，C 侧通过真实 ctypes 函数指针调用。
        core = ModuleType('wtpy.WtCoreDefs')
        core.WTSBarStruct = Bar
        core.FUNC_LOAD_HISBARS = ctypes.CFUNCTYPE(c_bool, c_char_p, c_char_p)
        core.FUNC_LOAD_HISTICKS = ctypes.CFUNCTYPE(c_bool, c_char_p, ctypes.c_ulong)
        core.FUNC_LOAD_ADJFACTS = ctypes.CFUNCTYPE(c_bool, c_char_p)
        defs = ModuleType('wtpy.ExtModuleDefs')
        bridge = ModuleType('wtpy.wrapper._range_loader')
        class _DummyStruct(ctypes.Structure):
            pass
        scope = {
            '__package__': 'wtpy.wrapper',
            'POINTER': ctypes.POINTER,
            'WTSOrdQueStruct': _DummyStruct,
            'WTSOrdDtlStruct': _DummyStruct,
            'WTSTransStruct': _DummyStruct,
            'CB_STRATEGY_GET_BAR': lambda f: f,
            'CB_STRATEGY_GET_TICK': lambda f: f,
            'CB_HFTSTRA_GET_ORDQUE': lambda f: f,
            'CB_HFTSTRA_GET_ORDDTL': lambda f: f,
            'CB_HFTSTRA_GET_TRANS': lambda f: f,
            'WtNpKline': object,
            'WtNpTicks': object,
            'WtNpOrdQueues': object,
            'WtNpOrdDetails': object,
            'WtNpTransactions': object,
        }
        self.enterContext(patch.dict(sys.modules, {m.__name__: m for m in (core, defs, bridge)}))
        self.stage()
        with ZipFile(self.build()) as wheel:
            exec(wheel.read('wtpy/ExtModuleDefs.py'), vars(defs))
            exec(wheel.read(pack.RANGE_MODULE), vars(bridge))
            exec(wheel.read('wtpy/WtEngine.py'), scope)
            wrapper = wheel.read('wtpy/wrapper/WtWrapper.py')
            exec(wrapper, scope)
            exec(wheel.read('wtpy/HftContext.py'), scope)
        self.assertTrue({'register_ext_data_loader', 'register_ext_data_loader_v2'} <= required_symbols(wrapper))
        engine = scope['WtEngine']()
        online = engine.__wrapper__ = scope['WtWrapper']()
        online._engine = engine
        bar_buffer = scope['WtNpKline'] = Mock()
        tick_buffer = scope['WtNpTicks'] = Mock()
        ordque_buffer = scope['WtNpOrdQueues'] = Mock()
        orddtl_buffer = scope['WtNpOrdDetails'] = Mock()
        trans_buffer = scope['WtNpTransactions'] = Mock()
        ctx_mock = Mock()
        engine.get_context = Mock(return_value=ctx_mock)
        for config, enabled in (({'env': None}, False), ({'env': {'product': None}}, False),
                                ({'env': {'product': {'rollover': False}}}, False),
                                ({'env': {'product': {'rollover': True}}}, True)):
            engine.__config__ = config
            online.on_stra_get_bar(False, None, 0)
            online.on_stra_get_tick(None, 0)
            bar_buffer.assert_called_with(False, forceCopy=enabled)
            tick_buffer.assert_called_with(forceCopy=enabled)
            online.on_hftstra_get_order_queue(7, b'SSE.ETF.510300', None, 0, True)
            online.on_hftstra_get_order_detail(7, b'SSE.ETF.510300', None, 0, True)
            online.on_hftstra_get_transaction(7, b'SSE.ETF.510300', None, 0, True)
            ordque_buffer.assert_called_with(forceCopy=True)
            orddtl_buffer.assert_called_with(forceCopy=True)
            trans_buffer.assert_called_with(forceCopy=True)
            engine.get_context.assert_called_with(7)
        # 在线 HFT 五个查询无论 rollover 开关均应强制复制，且结果绑定到单次调用 sink。
        class _LocalBuf:
            def __init__(self, *args, forceCopy=False):
                self.args = args
                self.forceCopy = forceCopy
                self.items = []
            def set_data(self, ptr, cnt):
                self.items.append((ptr, cnt))
        for name in ('WtNpKline', 'WtNpTicks', 'WtNpOrdQueues', 'WtNpOrdDetails', 'WtNpTransactions'):
            scope[name] = _LocalBuf
        engine.__config__ = {'env': {'product': {'rollover': False}}}
        api = online.api = Mock()
        def _fake_hft_bar(_id, code, period, count, cb):
            cb(_id, code, period, f'bar:{count}', count, True)
            return count
        def _fake_hft_tick(_id, code, count, cb):
            cb(_id, code, f'tick:{count}', count, True)
            return count
        def _fake_hft_l2(tag):
            def _fn(_id, code, count, cb):
                cb(_id, code, f'{tag}:{count}', count, True)
                return count
            return _fn
        api.hft_get_bars.side_effect = _fake_hft_bar
        api.hft_get_ticks.side_effect = _fake_hft_tick
        api.hft_get_ordque.side_effect = _fake_hft_l2('ordque')
        api.hft_get_orddtl.side_effect = _fake_hft_l2('orddtl')
        api.hft_get_trans.side_effect = _fake_hft_l2('trans')
        def _make_hft(is_backtest):
            ctx = scope['HftContext']()
            ctx.__id__ = 7
            ctx.__wrapper__ = online
            ctx.is_backtest = is_backtest
            ctx.__bar_cache__ = {}
            ctx.__tick_cache__ = {}
            ctx.__ordque_cache__ = {}
            ctx.__orddtl_cache__ = {}
            ctx.__trans_cache__ = {}
            return ctx
        live = _make_hft(False)
        for result, expected_tag in (
            (live.stra_get_bars('SSE.ETF.510300', 'm1', 2), 'bar:2'),
            (live.stra_get_ticks('SSE.ETF.510300', 3), 'tick:3'),
            (live.stra_get_order_queue('SSE.ETF.510300', 4), 'ordque:4'),
            (live.stra_get_order_detail('SSE.ETF.510300', 5), 'orddtl:5'),
            (live.stra_get_transaction('SSE.ETF.510300', 6), 'trans:6'),
        ):
            self.assertTrue(result.forceCopy)
            self.assertEqual(result.items[0][0], expected_tag)
        self.assertIn('SSE.ETF.510300#m1', live.__bar_cache__)
        # 逐笔委托不应直接返回旧缓存。
        live.__orddtl_cache__['SSE.ETF.510300'] = 'stale'
        self.assertEqual(live.stra_get_order_detail('SSE.ETF.510300', 8).items[0][0], 'orddtl:8')
        # 同上下文并发交错查询不同 count，结果不得串线。
        import threading
        entered = threading.Barrier(2)
        results = {}
        def _interleaved_bar(_id, code, period, count, cb):
            entered.wait(timeout=2)
            cb(_id, code, period, f'bar:{count}', count, True)
            if count == 1:
                entered.wait(timeout=2)
            else:
                entered.wait(timeout=2)
            return count
        api.hft_get_bars.side_effect = _interleaved_bar
        def _worker(cnt):
            results[cnt] = live.stra_get_bars('SSE.ETF.510300', 'm1', cnt)
        t1 = threading.Thread(target=_worker, args=(1,))
        t2 = threading.Thread(target=_worker, args=(2,))
        t1.start(); t2.start()
        t1.join(timeout=3); t2.join(timeout=3)
        self.assertEqual(results[1].items, [('bar:1', 1)])
        self.assertEqual(results[2].items, [('bar:2', 2)])
        # 同线程嵌套查询不应互相覆盖。
        nested = {}
        def _nested_bar(_id, code, period, count, cb):
            if count == 2:
                nested['inner'] = live.stra_get_bars('SSE.ETF.510300', 'm1', 1)
            cb(_id, code, period, f'bar:{count}', count, True)
            return count
        api.hft_get_bars.side_effect = _nested_bar
        nested['outer'] = live.stra_get_bars('SSE.ETF.510300', 'm1', 2)
        self.assertEqual(nested['inner'].items, [('bar:1', 1)])
        self.assertEqual(nested['outer'].items, [('bar:2', 2)])
        # 回测 HftContext 仍走不带 sink 的原有 wrapper 签名。
        bt = _make_hft(True)
        bt_wrapper = Mock()
        bt.__wrapper__ = bt_wrapper
        bt.__bar_cache__['SSE.ETF.510300#m1'] = 'bt_bar'
        bt_wrapper.hft_get_bars.return_value = 1
        self.assertEqual(bt.stra_get_bars('SSE.ETF.510300', 'm1', 1), 'bt_bar')
        bt_wrapper.hft_get_bars.assert_called_once_with(7, 'SSE.ETF.510300', 'm1', 1)
        bt.__orddtl_cache__['SSE.ETF.510300'] = 'bt_orddtl'
        bt_wrapper.hft_get_orddtl.return_value = 1
        self.assertEqual(bt.stra_get_order_detail('SSE.ETF.510300', 2), 'bt_orddtl')
        bt_wrapper.hft_get_orddtl.assert_called_once_with(7, 'SSE.ETF.510300', 2)
        online.on_load_adj_factors = online.on_load_his_ticks = lambda *args: False
        api = online.api = Mock()
        old = defs.BaseExtDataLoader()
        old.load_final_his_bars = Mock(return_value=True)
        old.load_raw_his_bars = Mock(return_value=False)
        engine.set_extended_data_loader(old)
        final, raw, _, _ = api.register_ext_data_loader.call_args.args
        self.assertTrue(final(b'X', b'm1'))
        self.assertFalse(raw(b'X', b'm1'))
        api.register_ext_data_loader_v2.assert_not_called()

        class RangeLoader(defs.BaseExtDataLoader):
            def load_bars_by_range(self, code, period, start, end, feeder):
                self.received = code, period, start, end
                self.feeder = feeder
                bars = (Bar * 1)(Bar(19.5))
                with ThreadPoolExecutor(1) as thread:
                    self.error = thread.submit(feeder, bars, 1).exception()
                feeder(bars, 1)
                return True

        loader = RangeLoader()
        def nested_registration(*args):
            # 模拟 C 注册函数释放 GIL 后另一线程尝试注册，或重入配置提交。
            with ThreadPoolExecutor(1) as thread:
                with self.assertRaisesRegex(RuntimeError, '正在注册'):
                    thread.submit(engine.set_extended_data_loader, old).result(timeout=2)
            with self.assertRaisesRegex(RuntimeError, '正在注册'):
                engine.commitConfig()
            return True

        api.register_ext_data_loader_v2.side_effect = nested_registration
        engine.set_extended_data_loader(loader)
        api.register_ext_data_loader_v2.side_effect = None
        callback, size = api.register_ext_data_loader_v2.call_args.args[-2:]
        self.assertEqual(size, ctypes.sizeof(Bar))
        results = []
        feed = bridge._FEED(lambda obj, rows, n: results.append((obj, rows[0].close, n)))
        self.assertTrue(callback(b'SSE.ETF.510300', b'm1', 202612170931, 202612181500, 77, feed))
        self.assertEqual(results, [(77, 19.5, 1)])
        self.assertIsInstance(loader.error, RuntimeError)
        zone = timezone(timedelta(hours=8))
        self.assertEqual(loader.received, ('SSE.ETF.510300', 'm1', datetime(2026, 12, 17, 9, 31, tzinfo=zone),
                                           datetime(2026, 12, 18, 15, 0, 0, 1000, tzinfo=zone)))
        with self.assertRaises(RuntimeError):
            loader.feeder((Bar * 1)(), 1)
        with self.assertLogs(bridge.__name__, level='ERROR'):
            self.assertFalse(callback(b'X', b'm1', 0, 0, 77, feed))
        retained = online._history_callbacks
        api.register_ext_data_loader_v2.return_value = False
        with self.assertRaisesRegex(RuntimeError, 'WtPorter'):
            engine.set_extended_data_loader(RangeLoader())
        def config(*args):
            with self.assertRaisesRegex(RuntimeError, '正在注册'):
                engine.set_extended_data_loader(old)
        online.config = config
        engine.commitConfig()
        with self.assertRaisesRegex(RuntimeError, 'commitConfig'):
            engine.set_extended_data_loader(old)
        self.assertIs(engine.get_extended_data_loader(), loader)
        self.assertIs(online._history_callbacks, retained)
        self.assertEqual(api.register_ext_data_loader.call_count, 1)

    @patch.object(pack, '_target', return_value=('linux', 'linux_x86_64'))
    def test_offline_never_downloads_and_rejects_corrupt_input(self, _):
        self.stage()
        with patch.object(pack, 'urlopen') as fetch:
            with self.assertRaises(FileNotFoundError):
                pack.build_wheel(self.runtime, self.output, offline=True)
            fetch.assert_not_called()
        self.source.write_bytes(b'incorrect')
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            self.build()

    @patch.object(pack, '_target', return_value=('linux', 'linux_x86_64'))
    def test_backtest_loader_routes_legacy_and_range_callbacks_and_surfaces_errors(self, _):
        from project_support.wt_native_verify import required_symbols

        class Bar(ctypes.Structure):
            _fields_ = [('close', ctypes.c_double)]

        core = ModuleType('wtpy.WtCoreDefs')
        core.WTSBarStruct = Bar
        core.FUNC_LOAD_HISBARS = ctypes.CFUNCTYPE(c_bool, c_char_p, c_char_p)
        core.FUNC_LOAD_HISTICKS = ctypes.CFUNCTYPE(c_bool, c_char_p, ctypes.c_uint32)
        core.FUNC_LOAD_ADJFACTS = ctypes.CFUNCTYPE(c_bool, c_char_p)
        defs = ModuleType('wtpy.ExtModuleDefs')
        bridge = ModuleType('wtpy.wrapper._range_loader')
        self.enterContext(patch.dict(sys.modules, {m.__name__: m for m in (core, defs, bridge)}))
        klines = Mock()
        scope = {'__package__': 'wtpy.wrapper', 'c_char_p': c_char_p, 'WtNpKline': klines}
        self.stage()
        with ZipFile(self.build()) as wheel:
            exec(wheel.read('wtpy/ExtModuleDefs.py'), vars(defs))
            exec(wheel.read(pack.RANGE_MODULE), vars(bridge))
            exec(wheel.read('wtpy/WtBtEngine.py'), scope)
            wrapper = wheel.read('wtpy/wrapper/WtBtWrapper.py')
            exec(wrapper, scope)
        self.assertTrue({'register_ext_data_loader', 'register_ext_data_loader_v2',
                         'get_backtest_history_error'} <= required_symbols(wrapper))
        engine = scope['WtBtEngine']()
        backtest = engine.__wrapper__ = scope['WtBtWrapper']()
        backtest._engine = engine
        backtest.on_load_fnl_his_bars = backtest.on_load_raw_his_bars = lambda *args: False
        backtest.on_load_adj_factors = backtest.on_load_his_ticks = lambda *args: False
        backtest.config_backtest = backtest.run_backtest = Mock()
        api = backtest.api = Mock()
        old = defs.BaseExtDataLoader()
        engine.set_extended_data_loader(old)
        self.assertIs(api.register_ext_data_loader.call_args.args[-1], True)
        engine.set_extended_data_loader(old, bAutoTrans=False)
        self.assertIs(api.register_ext_data_loader.call_args.args[-1], False)
        api.register_ext_data_loader_v2.assert_not_called()
        backtest.on_stra_get_bar(True, object(), 1)
        klines.assert_called_once_with(True, forceCopy=False)

        class RangeLoader(defs.BaseExtDataLoader):
            def load_bars_by_range(self, code, period, start, end, feeder):
                self.report = feeder.suspended_days
                feeder.suspended_days([20261217])
                feeder((Bar * 1)(Bar(99)), 1)
                return True

        loader = RangeLoader()
        api.register_ext_data_loader_v2.return_value = True
        engine.set_extended_data_loader(loader, bAutoTrans=True)
        backtest.on_stra_get_bar(False, object(), 1)
        klines.assert_called_with(False, forceCopy=True)
        callback, size = api.register_ext_data_loader_v2.call_args.args[-2:]
        self.assertEqual(size, ctypes.sizeof(Bar))
        self.assertEqual(len(api.register_ext_data_loader_v2.call_args.args), 6)
        results = []
        feed = bridge._FEED(lambda obj, rows, n: results.append((obj, rows[0].close, n)))
        suspended = bridge._SUSPENDED(lambda obj, rows, n: results.append((obj, list(rows[:n]))))
        self.assertTrue(callback(b'SSE.ETF.510300', b'm1', 202612170931, 202612181500, 42, feed, suspended))
        self.assertEqual(results, [(42, [20261217]), (42, 99, 1)])
        with self.assertRaisesRegex(RuntimeError, '同步回调'):
            loader.report([20261217])
        with self.assertLogs(bridge.__name__, level='ERROR'):
            self.assertFalse(callback(b'SSE.ETF.510300', b'm1', 202612180931, 202612181500, 42, feed, suspended))
        engine.commitBTConfig()
        with self.assertRaisesRegex(RuntimeError, 'commitBTConfig'):
            engine.set_extended_data_loader(old)
        self.assertIs(engine.get_extended_data_loader(), loader)
        api.get_backtest_history_error.return_value = '缺少历史 K 线'.encode()
        engine.run_backtest(bAsync=True)
        api.get_backtest_history_error.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, '缺少历史 K 线'):
            engine.run_backtest()

    @patch.object(pack, '_target', return_value=('linux', 'linux_x86_64'))
    def test_rejects_changed_component_and_preserves_wheel(self, _):
        self.stage()
        wheel = self.build()
        before = wheel.read_bytes()
        (self.runtime / 'libWtPorter.so').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'SHA256'):
            self.build()
        self.assertEqual(wheel.read_bytes(), before)
        manifest = self.runtime / 'manifest.json'
        data = json.loads(manifest.read_bytes())
        del data['files']['libWtPorter.so']
        manifest.write_text(json.dumps(data), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'WtPorter'):
            self.build()

    @patch.object(pack, '_target', return_value=('linux', 'linux_x86_64'))
    def test_manifest_profile_requires_its_complete_component_set(self, _):
        self.stage()
        self.build()
        manifest = self.runtime / 'manifest.json'
        data = json.loads(manifest.read_bytes())
        data['profile'] = 'full'
        manifest.write_text(json.dumps(data), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'WtDtPorter'):
            self.build()
        self.stage(full=True)
        data = json.loads(manifest.read_bytes())
        del data['files']['tests/TestUnits']
        manifest.write_text(json.dumps(data), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'TestUnits'):
            self.build()


class NativeProbeTests(unittest.TestCase):
    def test_symbols_ignore_comments(self):
        from project_support.wt_native_verify import required_symbols
        source = b'# self.api.old(1)\nself.api.first(1)\nself.api.last.restype = str\n'
        self.assertEqual(required_symbols(source), {'first', 'last'})

    def test_bad_layout_stops_verification_before_calling_libraries(self):
        from project_support.wt_native_verify import check_layouts
        source = b"""MAX_CODE = c_char * 4
class WTSBarStruct(WTSStruct):
    _fields_ = [('code', MAX_CODE), ('open', c_double)]
    _pack_ = 8
"""
        with tempfile.TemporaryDirectory() as tmp, patch('subprocess.check_output') as run:
            probe = Path(tmp) / 'tests' / ('WtAbiProbe.exe' if sys.platform == 'win32' else 'WtAbiProbe')
            probe.parent.mkdir()
            probe.write_bytes(b'probe')
            files = {probe.relative_to(tmp).as_posix(): sha256(probe.read_bytes()).hexdigest()}
            run.return_value = 'WTSBarStruct sizeof 16\nWTSBarStruct open 8\n'
            self.assertEqual(check_layouts(Path(tmp), source, files), 2)
            run.return_value = 'WTSBarStruct sizeof 16\nWTSBarStruct open 4\n'
            with self.assertRaisesRegex(ValueError, 'WTSBarStruct.open'):
                check_layouts(Path(tmp), source, files)
            probe.write_bytes(b'other')
            with self.assertRaisesRegex(ValueError, 'ABI'):
                check_layouts(Path(tmp), source, files)
            self.assertEqual(run.call_count, 2)
