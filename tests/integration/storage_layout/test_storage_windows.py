"""真实NTFS只读硬链：退出临时名称，原件内容/属性/权限保持。"""
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'scripts'))
from storage_windows import unlink_readonly_name, copy_new_file


@unittest.skipUnless(os.name == 'nt', 'NTFS-only filename retirement')
class ReadonlyNameTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_removing_a_readonly_hardlink_preserves_the_original(self):
        original, alias = self.root / 'canonical.bin', self.root / 'temporary.bin'
        original.write_bytes(b'original content')
        os.link(original, alias)
        original.chmod(stat.S_IREAD)
        self.addCleanup(lambda: original.chmod(stat.S_IWRITE) if original.exists() else None)
        before = original.stat()
        with self.assertRaises(PermissionError):
            alias.unlink()
        unlink_readonly_name(alias, alias.stat().st_ino)
        self.assertFalse(alias.exists())
        self.assertEqual(original.read_bytes(), b'original content')
        self.assertEqual(original.stat().st_file_attributes, before.st_file_attributes)
        self.assertEqual(original.stat().st_mode, before.st_mode)
        self.assertEqual(original.stat().st_nlink, 1)

    def test_wrong_file_identity_is_rejected_before_unlink(self):
        original = self.root / 'not-approved.bin'
        original.write_bytes(b'original')
        original.chmod(stat.S_IREAD)
        self.addCleanup(lambda: original.chmod(stat.S_IWRITE) if original.exists() else None)
        with self.assertRaisesRegex(ValueError, 'readonly_identity_changed'):
            unlink_readonly_name(original, original.stat().st_ino + 1)
        self.assertTrue(original.exists())

    def test_existing_handle_without_delete_sharing_still_blocks(self):
        import ctypes
        from ctypes import wintypes
        original = self.root / 'held.bin'
        original.write_bytes(b'held')
        original.chmod(stat.S_IREAD)
        self.addCleanup(lambda: original.chmod(stat.S_IWRITE) if original.exists() else None)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                      wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.CreateFileW(str(original), 0x80000000, 1, None, 3, 0, None)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
        try:
            with self.assertRaises(OSError):
                unlink_readonly_name(original, original.stat().st_ino)
            self.assertEqual(original.read_bytes(), b'held')
        finally:
            kernel.CloseHandle(handle)

    def test_native_copy_never_overwrites_an_existing_destination(self):
        source, target = self.root / 'research.bin', self.root / 'account.bin'
        source.write_bytes(b'research')
        target.write_bytes(b'protected original')
        inode = target.stat().st_ino
        with self.assertRaises(OSError):
            copy_new_file(source, target)
        self.assertEqual(target.read_bytes(), b'protected original')
        self.assertEqual(target.stat().st_ino, inode)


if __name__ == '__main__':
    unittest.main()
