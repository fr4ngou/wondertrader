"""绑定交互登录用户的可选新配对；旧配对仍冻结原 Windows 会话。"""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w
import os
from uuid import UUID

from guanheng_qmt_shm_agent.windows_security import (
    SecurityAttributes, SecurityResources, current_session, current_user, libraries, private_descriptor,
)


def interactive_session(profile):
    """新配对冻结 SID；Local\\ 映射位于当前登录会话，同用户重新登录仍可复用原认证信息。"""
    if 'interactive_user_sid' not in profile:
        return None
    kernel, security = libraries()
    _, sid = current_user(kernel, security)
    session = current_session(kernel)
    if sid != profile['interactive_user_sid'] or not session:
        raise ValueError('请用建立配对的 Windows 用户在交互登录会话中启动 Proxy')
    return session


def verify_pinned_session(transport):
    """旧配对的固定会话若与本进程不同，后续重试无法改变当前进程所属会话。"""
    if os.name == 'nt':
        kernel, _ = libraries()
        if current_session(kernel) != transport['windows_session_id']:
            raise ValueError('旧配对固定的 Windows 会话与当前会话不符，请回到原会话或新建交互登录配对')


@contextmanager
def interactive_route_owner(settings):
    """Windows 所有会话共用此路由的独占身份，包括同一私有配对的副本。SHM 本身仍是 Local。"""
    if 'interactive_user_sid' not in settings['profile']:
        yield
        return
    interactive_session(settings['profile'])
    route_id = str(UUID(settings['route']['route_id']))
    kernel, security = libraries()
    kernel.CreateMutexW.argtypes = [ctypes.POINTER(SecurityAttributes), w.BOOL, w.LPCWSTR]
    kernel.CreateMutexW.restype = w.HANDLE
    resources = SecurityResources(kernel)
    with resources.scope(implicit=True) as owned:
        descriptor = private_descriptor(kernel, security, resources=resources)
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        ctypes.set_last_error(0)
        handle = kernel.CreateMutexW(ctypes.byref(attributes), False, 'Global\\QMTProxy-' + route_id)
        error = ctypes.get_last_error()
        if not handle:
            raise ctypes.WinError(error)
        owned.handle(w.HANDLE(handle))
        if error == 183:  # ERROR_ALREADY_EXISTS；即使在别的会话或配对副本上也拒绝第二个 owner。
            raise RuntimeError('此 QMT 路由已由另一个 Windows 会话或配对实例持有')
        yield
