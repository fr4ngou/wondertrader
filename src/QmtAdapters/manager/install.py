"""在 QMT 的模型目录中安装本配对 Agent。所有覆盖均针对操作人已确认的文件版本。"""
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
from tempfile import TemporaryDirectory
from uuid import uuid4

from proxy.manifest import PairManifestChanged, build_manifest, verify_manifest


PAIR_CHANGED = '配对与实例登记不符，请使用「切换绑定配对目录」确认新配对'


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


def _replace_private(target, content):
    stage = target.with_name('.qmt-refresh-' + uuid4().hex + '.tmp')
    try:
        _private_file(stage, content)
        os.replace(stage, target)
    finally:
        stage.unlink(missing_ok=True)


def _prune_backups(current):
    """只轮换已提交且旧文件仍与清单一致的备份，保留本次及最近两份。"""
    others = []
    for candidate in current.parent.glob('pair-backup-*'):
        if candidate == current or not re.fullmatch(r'pair-backup-[0-9a-f]{32}', candidate.name):
            continue
        try:
            stamp = _regular(candidate, directory=True).st_mtime_ns
            if {p.name for p in candidate.iterdir()} - {'previous', 'next.json', 'no-previous-sdk'}:
                continue
            previous = candidate / 'previous'
            _regular(previous, directory=True)
            _regular(candidate / 'next.json')
            _regular(previous / 'pair.json')
            files = json.loads((previous / 'pair.json').read_bytes())['files']
            known = {'strategy.py'} | {name for name in files if name.startswith('sdk/')}
            for path in previous.rglob('*'):
                name = path.relative_to(previous).as_posix()
                if path.is_dir():
                    _regular(path, directory=True)
                    if not any(item.startswith(name + '/') for item in known):
                        raise ValueError
                elif name != 'pair.json':
                    _regular(path)
                    if name not in known or digest(path.read_bytes()) != files[name]:
                        raise ValueError
            others.append((stamp, candidate))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    for _, path in sorted(others, reverse=True)[2:]:
        shutil.rmtree(path, ignore_errors=True)


def _finish_pair_refresh(pair, pending):
    """清单最后提交。进程中断后再次更新时，完成备份或恢复上次的有效配对。"""
    manifest = pair / 'pair.json'
    committed = manifest.read_bytes() == (pending / 'next.json').read_bytes()
    if committed:
        try:
            verify_manifest(pair)
        except (OSError, ValueError, KeyError, TypeError):
            committed = False
    if not committed:
        previous_sdk = pending / 'previous' / 'sdk'
        if previous_sdk.exists() or (pending / 'no-previous-sdk').exists():
            if (pair / 'sdk').exists():
                os.replace(pair / 'sdk', pending / ('discarded-sdk-' + uuid4().hex))
            if previous_sdk.exists():
                os.replace(previous_sdk, pair / 'sdk')
        for name in ('strategy.py', 'pair.json'):
            _replace_private(pair / name, (pending / 'previous' / name).read_bytes())
        verify_manifest(pair)
    backup = pending.with_name('pair-backup-' + uuid4().hex if committed else 'pair-rollback-' + uuid4().hex)
    os.replace(pending, backup)
    if committed:
        try:
            _prune_backups(backup)
        except OSError:
            pass  # 已完成提交，轮换失败不影响当前配对。
        return backup / 'previous'
    shutil.rmtree(backup, ignore_errors=True)
    return None


def _frozen_files(manifest):
    return {name: value for name, value in json.loads(manifest)['files'].items()
            if name != 'strategy.py' and not name.startswith('sdk/')}


def recover_pair_refresh(pair, control_root, *, expected=None):
    """持有 Proxy 生命周期锁时，完成上次中断的配对更新。"""
    pending = control_root / 'pair-refresh-pending'
    try:
        _regular(pending, directory=True)
    except FileNotFoundError:
        return None
    pair = _directory(pair)
    _regular(pending / 'previous', directory=True)
    previous = _existing(pending / 'previous' / 'pair.json')
    current = _existing(pair / 'pair.json')
    following = _existing(pending / 'next.json')
    if previous is None or following is None or current not in (previous, following):
        raise PairManifestChanged(PAIR_CHANGED)
    if expected is not None and digest(previous) != expected:
        raise PairManifestChanged(PAIR_CHANGED)
    frozen = _frozen_files(previous)
    if ((current != previous and _frozen_files(current) != frozen)
            or any(digest(_existing(pair / name)) != value for name, value in frozen.items())):
        raise PairManifestChanged(PAIR_CHANGED)
    return _finish_pair_refresh(pair, pending)


def _recorded_refresh(control_root, expected, current):
    """登记还指向旧清单时，只接受有完整提交记录且未更换冻结文件的更新。"""
    for candidate in control_root.glob('pair-backup-*'):
        if not re.fullmatch(r'pair-backup-[0-9a-f]{32}', candidate.name):
            continue
        try:
            _regular(candidate, directory=True)
            _regular(candidate / 'previous', directory=True)
            previous = _existing(candidate / 'previous' / 'pair.json')
            if (digest(previous) == expected and _existing(candidate / 'next.json') == current
                    and _frozen_files(previous) == _frozen_files(current)):
                return True
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return False


def verify_registered_pair(pair, control_root, expected):
    manifest = _existing(pair / 'pair.json')
    if manifest is None or (digest(manifest) != expected and not _recorded_refresh(control_root, expected, manifest)):
        raise PairManifestChanged(PAIR_CHANGED)
    verify_manifest(pair)
    if _existing(pair / 'pair.json') != manifest:
        raise PairManifestChanged(PAIR_CHANGED)
    return manifest


def refresh_pair(pair, control_root, *, expected, qmt_dir, sdk_python, sdk_collector=None):
    """原目录更新生成产物。调用方持有配对的 Proxy 生命周期锁。"""
    from manager.setup import collect_sdk
    from proxy.generate import generate
    from proxy.pair import render_agent

    pair = _directory(pair)
    pending = control_root / 'pair-refresh-pending'
    backup = recover_pair_refresh(pair, control_root, expected=expected)
    manifest = pair / 'pair.json'
    original_bytes = verify_registered_pair(pair, control_root, expected)
    if digest(original_bytes) != expected:
        # 先补记已发布的版本，避免再次中断时登记跨过两次更新。
        return backup, digest(original_bytes)
    original = json.loads(original_bytes)
    channel = json.loads((pair / 'proxy.json').read_bytes())['channel']
    with TemporaryDirectory(dir=control_root, prefix='pair-refresh-') as temp:
        temp = Path(temp)
        stage = temp / 'stage'
        stage.mkdir()
        sdk_metadata = temp / 'sdk.json'
        collect_sdk(sdk_metadata, qmt_dir, sdk_python, sdk_collector)
        strategy, frozen = render_agent(channel, sdk_metadata, (pair / 'CPYTHON-LICENSE.txt').read_bytes())
        _private_file(stage / 'strategy.py', strategy)
        if generate(stage / 'sdk') != 0:
            raise RuntimeError('生成 QMT Python 协议桩失败')
        updated = build_manifest(stage, frozen)
        updated['files'] = {name: value for name, value in original['files'].items()
                            if not name.startswith('sdk/')} | updated['files']
        if updated == original:
            return backup, expected
        if _existing(manifest) != original_bytes:
            raise PairManifestChanged(PAIR_CHANGED)
        verify_manifest(pair)
        previous = stage / 'previous'
        previous.mkdir()
        _private_file(previous / 'pair.json', original_bytes)
        _private_file(previous / 'strategy.py', (pair / 'strategy.py').read_bytes())
        next_manifest = json.dumps(updated, indent=2).encode('utf-8')
        _private_file(stage / 'next.json', next_manifest)
        sdk_exists = (pair / 'sdk').exists()
        if sdk_exists:
            _regular(pair / 'sdk', directory=True)
        else:
            (stage / 'no-previous-sdk').touch()
        os.replace(stage, pending)
        try:
            if sdk_exists:
                os.replace(pair / 'sdk', pending / 'previous' / 'sdk')
            os.replace(pending / 'sdk', pair / 'sdk')
            os.replace(pending / 'strategy.py', pair / 'strategy.py')
            _replace_private(manifest, (pending / 'next.json').read_bytes())
            verify_manifest(pair)
        finally:
            backup = _finish_pair_refresh(pair, pending)
    return backup, digest(next_manifest)


def install_agent(pair, qmt, model, expected, *, expected_pair_digest=None):
    """expected 为确认时旧文件 SHA-256，None 表示确认时不存在；返回结果和备份路径。"""
    pair = _directory(pair)
    _regular(pair / 'strategy.py')
    data = verify_manifest(pair, expected_digest=expected_pair_digest, retain=('strategy.py',))['strategy.py']
    if not data:
        raise ValueError('配对脚本摘要不符')
    wanted = digest(data)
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
