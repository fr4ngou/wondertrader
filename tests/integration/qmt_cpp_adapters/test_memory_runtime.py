"""复现 QMT 中预加载的内建模块与当前解释器使用不同加载器的情况。"""
import _imp
from importlib.machinery import ModuleSpec
from pathlib import Path
import sys
import time
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'connectors/qmt_shm/host'))
from guanheng_qmt_shm.memory_runtime import LOADER


class TestBuiltinIdentity(unittest.TestCase):
    def setUp(self):
        self.ns = dict(_memory_builtin_names=('sys', 'builtins', '_thread', 'time', '_sha256', '_io'),
                       _memory_sources={}, _memory_source_hashes={})
        exec(LOADER, self.ns)
        self.load = self.ns['_memory_load']

    def test_preloaded_builtin_from_another_bootstrap(self):
        # 单独执行 CPython 的冻结源码，得到另一份真实的 BuiltinImporter。
        bootstrap = {'__name__': '_frozen_importlib'}
        exec(_imp.get_frozen_object('_frozen_importlib'), bootstrap)
        loader = bootstrap['BuiltinImporter']
        self.assertIsNot(loader, sys.__loader__)
        spec = ModuleSpec('time', loader, origin='built-in')
        with patch.object(time, '__loader__', loader), patch.object(time, '__spec__', spec):
            for path in (None, ''):
                with self.subTest(path=path), patch.object(time, '__file__', path, create=True):
                    self.assertIs(self.load('time'), time)
                    self.assertIs(sys.modules['time'], time)
                    self.assertIs(time.__loader__, loader)
                    self.assertEqual(time.__file__, path)
                    self.ns['_memory_modules'].pop('time')

    def test_io_uses_import_name_and_keeps_restricted_facade(self):
        facade = self.load('_io')
        self.assertIs(facade.BytesIO, sys.modules['_io'].BytesIO)
        with self.assertRaisesRegex(RuntimeError, 'capability is unavailable'):
            facade.open()

    def test_builtin_importer_instance_keeps_original_spec(self):
        loader = sys.__loader__()
        spec = ModuleSpec('time', loader, origin='built-in')
        with patch.object(time, '__loader__', loader), patch.object(time, '__spec__', spec):
            self.assertIs(self.load('time'), time)
            self.assertIs(time.__loader__, loader)
            self.assertIs(time.__spec__.loader, loader)

    def test_file_backed_spec_rejected_even_without_path(self):
        spec = ModuleSpec('time', sys.__loader__, origin='built-in')
        spec.has_location = True
        with patch.object(time, '__spec__', spec):
            with self.assertRaisesRegex(ImportError, 'builtin: time .*file location'):
                self.load('time')

    def test_reject_inconsistent_cached_builtin(self):
        for field, value in [('__file__', 'time.py'), ('__spec__', None),
                             ('__spec__', ModuleSpec('time', sys.__loader__, origin='time.py')),
                             ('__spec__', ModuleSpec('other', sys.__loader__, origin='built-in')),
                             ('__spec__', ModuleSpec('time', object(), origin='built-in'))]:
            with self.subTest(field=field, value=value), patch.object(time, field, value, create=True):
                with self.assertRaisesRegex(ImportError, 'builtin: time'):
                    self.load('time')
        self.assertIs(self.load('time'), time)

    def test_reject_foreign_loader_even_with_builtin_origin(self):
        class OtherLoader:
            pass
        for loader in (OtherLoader, OtherLoader()):
            spec = ModuleSpec('time', loader, origin='built-in')
            with patch.object(time, '__loader__', loader), patch.object(time, '__spec__', spec):
                with self.assertRaisesRegex(ImportError, 'builtin: time .*importer'):
                    self.load('time')

    def test_reject_replaced_hash_module_before_verifying_sources(self):
        fake = types.ModuleType('_sha256')
        fake.__loader__ = sys.__loader__
        self.ns['_memory_sources']['sample'] = ('', False)
        with patch.dict(sys.modules, _sha256=fake):
            with self.assertRaisesRegex(ImportError, 'builtin: _sha256'):
                self.load('sample')
