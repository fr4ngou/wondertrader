"""Helpers for locating the compiled `wtgo` binary and ABI-12 WT native runtime."""
from __future__ import annotations

from collections.abc import Iterable
import hashlib
import hmac
from importlib.util import find_spec
import json
import os
from pathlib import Path
from threading import Lock

EXPECTED_ABI_REVISION = 12
_SHA256_CACHE_LOCK = Lock()
_SHA256_CACHE: dict[str, tuple[int, int, str]] = {}


def wtgo_binary_name() -> str:
    return 'wtgo.exe' if os.name == 'nt' else 'wtgo'


def porter_library_name(kind: str) -> str:
    if kind == 'backtest':
        return 'WtBtPorter.dll' if os.name == 'nt' else 'libWtBtPorter.so'
    if kind == 'online':
        return 'WtPorter.dll' if os.name == 'nt' else 'libWtPorter.so'
    raise ValueError(f'未知的 Porter 类型: {kind}')


def resolve_wtgo_binary(repo_root: str | Path) -> Path:
    """Locate the unified `wtgo` executable compiled with the Go strategy registry."""
    root = Path(repo_root).resolve()
    candidates: list[Path] = []
    env_bin = os.environ.get('GUANHENG_WTGO_BIN', '').strip()
    if env_bin:
        candidates.append(Path(env_bin).expanduser())
    exe_name = wtgo_binary_name()
    candidates.extend([
        root / 'build' / 'wtgo' / exe_name,
        root / 'wtgo' / exe_name,
    ])
    for cand in candidates:
        resolved = cand.resolve() if cand.exists() else cand
        if resolved.is_file() and (os.name == 'nt' or os.access(resolved, os.X_OK)):
            return resolved
    checked = ', '.join(str(p) for p in candidates)
    raise FileNotFoundError(
        f'未找到已编译的 wtgo 策略宿主二进制（已查找: {checked}），'
        '请先运行 python scripts/project_support/wtgo_build.py 或 scripts\\build.cmd wtgo'
    )


def _has_valid_abi12_manifest(runtime_dir: Path) -> bool:
    manifest = runtime_dir / 'manifest.json'
    if not manifest.is_file():
        return False
    try:
        data = json.loads(manifest.read_bytes())
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get('wtpy_abi_revision') == EXPECTED_ABI_REVISION


def verify_wtgo_binary(
    binary_path: Path,
    *,
    required_entrypoints: Iterable[str] = (),
    require_manifest: bool = True,
) -> dict:
    """Verify `manifest.json` integrity, ABI revision, SHA-256, and registered entrypoints."""
    binary = Path(binary_path).resolve()
    manifest_path = binary.parent / 'manifest.json'
    if not manifest_path.is_file():
        if require_manifest:
            raise FileNotFoundError(f'缺少 wtgo 构建清单: {manifest_path}')
        return {}
    try:
        data = json.loads(manifest_path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError(f'wtgo 构建清单无法解析 ({manifest_path}): {exc}') from exc
    if not isinstance(data, dict):
        raise ValueError(f'wtgo 构建清单格式无效: {manifest_path}')
    if data.get('schema') != 1:
        raise ValueError(f'wtgo 构建清单 schema 无效: {data.get("schema")!r}')
    if data.get('wtpy_abi_revision') != EXPECTED_ABI_REVISION:
        raise ValueError(
            f'wtgo 构建清单 ABI 版本不匹配: {data.get("wtpy_abi_revision")!r} != {EXPECTED_ABI_REVISION}'
        )
    expected_sha = data.get('sha256')
    if not isinstance(expected_sha, str) or not expected_sha:
        raise ValueError('wtgo 构建清单缺少有效的 sha256 摘要')
    st = binary.stat()
    cache_key = str(binary)
    with _SHA256_CACHE_LOCK:
        cached = _SHA256_CACHE.get(cache_key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        actual_sha = cached[2]
    else:
        actual_sha = hashlib.sha256(binary.read_bytes()).hexdigest()
        with _SHA256_CACHE_LOCK:
            _SHA256_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, actual_sha)
    if not hmac.compare_digest(actual_sha.lower(), expected_sha.strip().lower()):
        raise ValueError(f'wtgo 二进制 sha256 校验失败: {binary}')

    registered: set[str] = set()
    raw_strategies = data.get('strategies', [])
    if isinstance(raw_strategies, list):
        for item in raw_strategies:
            if isinstance(item, str) and item.strip():
                registered.add(item.strip())
            elif isinstance(item, dict) and isinstance(item.get('name'), str) and item['name'].strip():
                registered.add(item['name'].strip())

    for ep in required_entrypoints:
        if ep and ep not in registered:
            raise ValueError(f'wtgo 二进制未注册策略入口: {ep}')
    return data


def resolve_wt_runtime_dir(
    repo_root: str | Path,
    *,
    deployment_path: Path | None = None,
    deployment_cfg: dict | None = None,
    kind: str | None = None,
    prefer_deployment: bool = False,
    extra_candidates: Iterable[Path] = (),
) -> Path:
    """Locate an ABI-12 WT native runtime directory containing Porter libraries."""
    root = Path(repo_root).resolve()
    candidates: list[Path] = []
    required_lib = porter_library_name(kind) if kind is not None else None

    env_candidates: list[Path] = []
    env_rt = os.environ.get('GUANHENG_WT_RUNTIME_DIR', '').strip()
    if env_rt:
        env_candidates.append(Path(env_rt).expanduser())

    dep_candidates: list[Path] = []
    if deployment_path is not None and isinstance(deployment_cfg, dict) and deployment_cfg.get('parser_library'):
        from .drivers import locate_in_deployment

        try:
            dep_candidates.append(locate_in_deployment(deployment_path, deployment_cfg, 'parser_library', root).parent)
        except (OSError, ValueError):
            pass

    if prefer_deployment:
        candidates.extend(dep_candidates)
        candidates.extend(env_candidates)
    else:
        candidates.extend(env_candidates)
        candidates.extend(dep_candidates)

    if find_spec('wtpy') is not None:
        try:
            spec = find_spec('wtpy')
            if spec and spec.origin:
                sub = 'x64' if os.name == 'nt' else 'linux'
                candidates.append(Path(spec.origin).resolve().parent / 'wrapper' / sub)
        except (ImportError, OSError, ValueError):
            pass

    candidates.extend([
        root / 'build' / 'wt-native' / 'runtime',
        root / 'build' / 'wt-native-abi12' / 'runtime',
    ])
    for extra in extra_candidates:
        candidates.append(Path(extra))

    for cand in candidates:
        if not cand.is_dir() or not _has_valid_abi12_manifest(cand):
            continue
        if required_lib is not None and not (cand / required_lib).is_file():
            continue
        return cand.resolve()

    checked = ', '.join(str(p) for p in candidates)
    lib_note = f'（需包含 {required_lib}）' if required_lib is not None else ''
    raise FileNotFoundError(
        f'未找到 ABI {EXPECTED_ABI_REVISION} 的 WT 原生运行包目录{lib_note}（已查找: {checked}），'
        '请构建原生运行包或设置 GUANHENG_WT_RUNTIME_DIR'
    )


def porter_library_path(runtime_dir: str | Path, kind: str) -> Path:
    lib = Path(runtime_dir).resolve() / porter_library_name(kind)
    if not lib.is_file():
        raise FileNotFoundError(f'运行包缺少原生库: {lib}')
    return lib


def wtgo_subprocess_env(runtime_dir: str | Path, extra_dirs: tuple[Path, ...] | list[Path] = ()) -> dict[str, str]:
    """Prepare environment variables so dynamic Porter/QmtProxy libraries resolve cleanly."""
    env = dict(os.environ)
    dirs = [str(Path(runtime_dir).resolve())]
    for d in extra_dirs:
        if d:
            p = str(Path(d).resolve())
            if p not in dirs:
                dirs.append(p)
    if os.name == 'nt':
        prev = env.get('PATH', '')
        env['PATH'] = os.pathsep.join(dirs + ([prev] if prev else []))
    else:
        prev = env.get('LD_LIBRARY_PATH', '')
        env['LD_LIBRARY_PATH'] = os.pathsep.join(dirs + ([prev] if prev else []))
    # WonderTrader C++ Porter libraries install signal handlers that clash with Go's SIGURG
    # async preemption signal on Linux; disable async preemption for wtgo child processes.
    godebug = env.get('GODEBUG', '').strip()
    if 'asyncpreemptoff=' not in godebug:
        env['GODEBUG'] = f'{godebug},asyncpreemptoff=1' if godebug else 'asyncpreemptoff=1'
    return env
