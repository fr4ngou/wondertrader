"""Windows只退出批准文件名；共享文件的只读属性、ACL和内容保持。"""
from pathlib import Path
import os
from functools import lru_cache


def native_path(path):
    """仅文件系统边界使用扩展路径；清单和边界判断仍保存普通绝对路径。"""
    path = Path(path)
    if os.name != 'nt' or len(str(path.absolute())) < 248:
        return path
    name = str(path.absolute())
    if not name.startswith('\\\\?\\'):
        name = '\\\\?\\UNC\\' + name[2:] if name.startswith('\\\\') else '\\\\?\\' + name
    return Path(name)


@lru_cache(maxsize=1)
def _attributes_api():
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True).GetFileAttributesW
    api.argtypes, api.restype = [wintypes.LPCWSTR], wintypes.DWORD
    return api


def path_attributes(path):
    """拓扑检查只读基本属性，不为每个父目录反复打开文件ID句柄。"""
    import ctypes
    value = _attributes_api()(str(native_path(path)))
    if value == 0xFFFFFFFF:
        error = ctypes.get_last_error()
        if error in (2, 3):
            return None
        raise ctypes.WinError(error)
    return value


def copy_new_file(source, target):
    """原生复制保留文件元数据，FAIL_IF_EXISTS始终保留已有目标inode。"""
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True).CopyFileW
    api.argtypes, api.restype = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.BOOL], wintypes.BOOL
    if not api(str(native_path(source)), str(native_path(target)), True):
        raise ctypes.WinError(ctypes.get_last_error())


def unlink_readonly_name(path, expected_file_id):
    """用已有DELETE权限移除只读名称；不清属性、不改ACL，错误仍交调用者停止。"""
    if os.name != 'nt':
        raise ValueError('data_lifecycle_windows_required')
    import ctypes
    from ctypes import wintypes

    class FileIdInfo(ctypes.Structure):
        _fields_ = [
            ('volume_serial', ctypes.c_ulonglong),  # Windows返回的卷序列身份。
            ('identifier', ctypes.c_ubyte * 16),  # 已打开文件的128位文件ID。
        ]

    class AttributeInfo(ctypes.Structure):
        _fields_ = [
            ('attributes', wintypes.DWORD),  # 从同一打开句柄读取的实际属性。
            ('reparse_tag', wintypes.DWORD),  # 重解析类型，仅普通文件准入。
        ]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.GetFileInformationByHandleEx.restype = wintypes.BOOL
    kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    filename = str(Path(path).absolute())
    if not filename.startswith('\\\\?\\'):
        filename = '\\\\?\\' + filename
    # DELETE + READ_ATTRIBUTES；共享句柄不提升权限，OPEN_REPARSE_POINT拒绝追到链接目标。
    handle = kernel.CreateFileW(filename, 0x10000 | 0x80, 7, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        identity, attributes = FileIdInfo(), AttributeInfo()
        for kind, value in ((18, identity), (9, attributes)):
            if not kernel.GetFileInformationByHandleEx(handle, kind, ctypes.byref(value), ctypes.sizeof(value)):
                raise ctypes.WinError(ctypes.get_last_error())
        if (int.from_bytes(bytes(identity.identifier), 'little') != expected_file_id
                or attributes.attributes & (0x400 | 0x10) or not attributes.attributes & 1):
            raise ValueError('data_lifecycle_readonly_identity_changed')
        # FileDispositionInfoEx：只删除此名称，并忽略只读删除限制；不写共享属性。
        flags = wintypes.DWORD(0x1 | 0x2 | 0x4 | 0x10)  # 保留映射程序image-section占用检查。
        if not kernel.SetFileInformationByHandle(handle, 21, ctypes.byref(flags), ctypes.sizeof(flags)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        if not kernel.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())
    if native_path(path).exists():
        raise ValueError('data_lifecycle_readonly_name_not_removed')
