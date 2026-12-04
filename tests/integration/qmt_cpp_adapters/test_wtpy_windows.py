"""验证 wtpy 查找、MSVC/Porter 优先加载及向策略传参，无须在开发机加载真实 DLL。"""
import importlib.util
from pathlib import Path
from io import StringIO
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ENTRY = Path(__file__).resolve().parents[3] / 'src/QmtAdapters/wtpy_windows.py'
spec = importlib.util.spec_from_file_location('wtpy_entry', ENTRY)
entry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(entry)


class BootstrapTests(unittest.TestCase):
    def test_preload_before_wtpy_and_keep_handles_for_background_threads(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw).resolve()
            package = root / 'site/wtpy'
            wrapper = package / 'wrapper/x64'
            wrapper.mkdir(parents=True)
            (package / '__init__.py').write_text("raise AssertionError('wtpy imported before Porter')\n")
            deps = root / 'deps'
            deps.mkdir()
            runtime = deps / 'msvcp140.dll'
            runtime.touch()
            script = root / 'strategy.py'
            script.touch()
            for name in ('WtBtPorter.dll', 'WtPorter.dll'):
                with self.subTest(porter=name):
                    built = root / name
                    installed = wrapper / name
                    built.write_bytes(b'build')
                    installed.write_bytes(b'build')
                    argv = [str(ENTRY), '--site', str(package.parent), '--porter', str(built),
                            '--dll-dir', str(deps), str(script), '--strategy-option']
                    loader = Mock()
                    def start(path, run_name, init_globals):
                        self.assertEqual(init_globals['_wt_preloaded_build'], built)
                        self.assertEqual([c.args[0] for c in loader.call_args_list],
                                         [str(runtime), str(installed)])
                        self.assertEqual(sys.argv, [str(script), '--strategy-option'])
                        self.assertEqual(sys.path[0], str(package.parent))
                        self.assertEqual(len(entry._native_handles), 4)
                    with patch.object(sys, 'argv', argv), patch.object(sys, 'path', list(sys.path)), \
                         patch.object(entry, 'os', SimpleNamespace(name='nt', add_dll_directory=Mock())), \
                         patch.object(entry.ctypes, 'WinDLL', loader, create=True), \
                         patch.object(entry.runpy, 'run_path', side_effect=start) as run, \
                         patch.object(entry, '_native_handles', []), patch.dict(sys.modules):
                        # 模拟独立启动进程，隔离其他回测测试已导入的 Python 包。
                        sys.modules.pop('wtpy', None)
                        sys.modules.pop('pandas', None)
                        entry.main()
                        run.assert_called_once_with(str(script), run_name='__main__', init_globals={'_wt_preloaded_build': built})

    def test_windows_archive_inspection_and_missing_preload(self):
        archive_script = ENTRY.parents[2] / 'strategies/strategy_v1_wtpy/run_archive.py'
        spec = importlib.util.spec_from_file_location('archive_probe', archive_script)
        archive = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(archive)
        with tempfile.TemporaryDirectory() as raw, patch.object(archive, 'inspect_archive', return_value=({}, [])), \
             patch.object(sys, 'platform', 'win32'):
            argv = [str(archive_script), '--archive', raw]
            with patch.object(sys, 'argv', [*argv, '--inspect-only']):
                archive.main()
            with patch.object(sys, 'argv', [*argv, '--loader', 'loader', '--built-porter', 'WtBtPorter.dll',
                                            '--log', 'log', '--output', 'output']), \
                 patch.object(sys, 'stderr', new_callable=StringIO) as error:
                with self.assertRaises(SystemExit):
                    archive.main()
                self.assertIn('wtpy_windows.py', error.getvalue())
