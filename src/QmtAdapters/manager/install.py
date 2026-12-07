"""在 QMT 的模型目录中安装本配对 Agent。所有覆盖均针对操作人已确认的文件版本。"""
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
from uuid import uuid4

from proxy.manifest import verify_manifest


def _regular(path, directory=False):
    info = path.lstat()
    check_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not check_type(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise ValueError(f'请选择普通本地目录或文件，不能使用链接或目录联接：{path}')
    return info


def _directory(path):
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise ValueError('需要无父目录跳转的绝对路径')
    for item in (*reversed(path.parents), path):
        _regular(item, directory=True)
    return path


def model_path(qmt, model):
    """模型名是 QMT 中显示的名称，路径始终由选定的 QMT 根推导。"""
    if (not isinstance(model, str) or not model or model in ('.', '..') or model != model.strip()
            or model.endswith('.') or re.search(r'[<>:"/\\|?*\x00-\x1f]', model)
            or PureWindowsPath(model + '.py').is_reserved()):
        raise ValueError('模型名称含有 Windows 不允许的字符或保留名')
    return _directory(Path(qmt) / 'python') / (model + '.py')


def _existing(path):
    try:
        _regular(path)
    except FileNotFoundError:
        return None
    return path.read_bytes()


def digest(content):
    return hashlib.sha256(content).hexdigest() if content is not None else None


def _private_file(path, content):
    if os.name == 'nt' and content:
        from guanheng_qmt_shm.private_files import write_private_new
        write_private_new(path, content, maximum_bytes=16777216)
    else:
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as f:
            f.write(content)


def install_agent(pair, qmt, model, expected):
    """expected 为确认时旧文件 SHA-256，None 表示确认时不存在；返回结果和备份路径。"""
    pair = _directory(pair)
    verify_manifest(pair)
    source = pair / 'strategy.py'
    _regular(source)
    data = source.read_bytes()
    wanted = json.loads((pair/'pair.json').read_bytes())['files']['strategy.py']
    if not data or digest(data) != wanted:
        raise ValueError('配对脚本摘要不符')
    target = model_path(qmt, model)
    if target.is_relative_to(pair) or pair.is_relative_to(target.parent):
        raise ValueError('模型目录和私有配对目录必须分开')
    if os.name == 'nt':
        from guanheng_qmt_shm.private_files import private_control_path
        if not private_control_path(target):
            raise ValueError('模型目录需要支持持久 ACL 的本机固定卷')
    # 同一目标上的并行管理操作串行；文件锁随进程退出释放。
    from contextlib import ExitStack
    with ExitStack() as stack:
        lock = target.with_suffix('.qmt-install.lock')
        if lock.exists() or lock.is_symlink():
            _regular(lock)
        stream = stack.enter_context(lock.open('a+b'))
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original = _existing(target)
        if digest(original) == wanted:
            return '已是当前版本', None
        if digest(original) != expected:
            raise ValueError('目标模型已经变化，请重新确认后安装')
        backup = None
        if original is not None:
            backup = pair / ('model-backup-' + uuid4().hex + '.bak')
            _private_file(backup, original)
        stage = target.parent / ('.qmt-agent-' + uuid4().hex + '.tmp')
        try:
            _private_file(stage, data)
            if digest(stage.read_bytes()) != wanted or digest(_existing(target)) != expected:
                raise ValueError('安装前文件发生变化')
            if expected is None and os.name == 'nt':
                os.rename(stage, target)  # Windows 的 rename 在目标已存在时拒绝覆盖。
            else:
                os.replace(stage, target)
            if digest(target.read_bytes()) != wanted:
                raise OSError('安装后摘要不符')
        finally:
            stage.unlink(missing_ok=True)
        return '已安装，文件摘要已核验', backup
