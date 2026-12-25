#!/usr/bin/env python3
"""Cross-platform build helper for the unified `wtgo` Go strategy host binary."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


SUPPORT = Path(__file__).resolve().parent
ROOT = SUPPORT.parents[1]
WTGO_DIR = ROOT / 'wtgo'


def find_go() -> str | None:
    """Locate the Go compiler executable from WTGO_GO_BIN, PATH, or default Windows install dir."""
    env_go = os.environ.get('WTGO_GO_BIN', '').strip()
    if env_go:
        candidate = Path(env_go).expanduser()
        if candidate.is_file():
            return str(candidate.resolve())
        resolved = shutil.which(env_go)
        if resolved:
            return resolved

    which_go = shutil.which('go')
    if which_go:
        return which_go

    if os.name == 'nt':
        win_go = Path(r'C:\Program Files\Go\bin\go.exe')
        if win_go.is_file():
            return str(win_go)

    return None


def find_c_compiler() -> tuple[str | None, list[str]]:
    """Locate a C compiler for CGO and return `(compiler_path, extra_path_dirs)`."""
    def _is_rejected_windows_cc(path_str: str) -> bool:
        return os.name == 'nt' and Path(path_str).name.lower() in ('cl.exe', 'cl')

    env_cc = os.environ.get('CC', '').strip()
    if env_cc:
        candidate = Path(env_cc).expanduser()
        if candidate.is_file():
            resolved = candidate.resolve()
            if _is_rejected_windows_cc(str(resolved)):
                print(
                    f'NOTE: CC={env_cc!r} 为 MSVC cl，CGO 需要 GCC/MinGW-w64，将继续查找 gcc/cc。',
                    file=sys.stderr,
                )
            else:
                return str(resolved), [str(resolved.parent)]
        else:
            resolved_which = shutil.which(env_cc)
            if resolved_which and _is_rejected_windows_cc(resolved_which):
                print(
                    f'NOTE: CC={env_cc!r} 为 MSVC cl，CGO 需要 GCC/MinGW-w64，将继续查找 gcc/cc。',
                    file=sys.stderr,
                )
            elif resolved_which:
                return resolved_which, [str(Path(resolved_which).resolve().parent)]
            else:
                return None, []

    for name in ('gcc', 'cc'):
        found = shutil.which(name)
        if found and not _is_rejected_windows_cc(found):
            return found, [str(Path(found).resolve().parent)]

    if os.name == 'nt':
        for bin_dir in (
            Path(r'C:\msys64\ucrt64\bin'),
            Path(r'C:\msys64\mingw64\bin'),
            Path(r'C:\mingw64\bin'),
        ):
            for exe_name in ('gcc.exe', 'cc.exe'):
                candidate = bin_dir / exe_name
                if candidate.is_file():
                    return str(candidate), [str(bin_dir)]

    return None, []


def _default_output() -> Path:
    name = 'wtgo.exe' if os.name == 'nt' else 'wtgo'
    return ROOT / 'build' / 'wtgo' / name


def _runtime_env(runtime_dir: Path | None) -> dict[str, str]:
    env = dict(os.environ)
    if os.name != 'nt':
        godebug = env.get('GODEBUG', '').strip()
        tokens = [tok.strip() for tok in godebug.split(',') if tok.strip()]
        if not any(tok.startswith('asyncpreemptoff=') for tok in tokens):
            tokens.append('asyncpreemptoff=1')
            env['GODEBUG'] = ','.join(tokens)
    if runtime_dir is None:
        return env
    rt = str(runtime_dir)
    if os.name == 'nt':
        prev = env.get('PATH', '')
        env['PATH'] = f'{rt}{os.pathsep}{prev}' if prev else rt
    else:
        prev = env.get('LD_LIBRARY_PATH', '')
        env['LD_LIBRARY_PATH'] = f'{rt}{os.pathsep}{prev}' if prev else rt
    return env


def _query_strategies(binary: Path, runtime_dir: Path | None) -> list:
    try:
        proc = subprocess.run(
            [str(binary), 'list-strategies', '--json'],
            cwd=WTGO_DIR,
            env=_runtime_env(runtime_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        parsed = json.loads(proc.stdout)
    except ValueError:
        return []
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict) and isinstance(parsed.get('strategies'), list):
        return parsed['strategies']
    return []


def build_wtgo(
    output: Path | None = None,
    runtime_dir: Path | None = None,
    check_only: bool = False,
) -> dict:
    """Build or check the `wtgo` binary and write `<output.parent>/manifest.json`."""
    go_bin = find_go()
    if not go_bin:
        raise FileNotFoundError('未找到 Go 工具链，请安装 Go 1.25+ 或设置 WTGO_GO_BIN')

    cc_bin, cc_dirs = find_c_compiler()
    if not cc_bin:
        raise FileNotFoundError('未找到 CGO 所需的 C 编译器（gcc/cc），请安装 MinGW-w64 或设置 CC')

    target = (output if output is not None else _default_output()).expanduser().resolve()
    rt_dir = runtime_dir.expanduser().resolve() if runtime_dir is not None else None

    build_env = dict(os.environ)
    build_env['CGO_ENABLED'] = '1'
    if cc_dirs:
        prev_path = build_env.get('PATH', '')
        build_env['PATH'] = os.pathsep.join(cc_dirs + ([prev_path] if prev_path else []))
    build_env['CC'] = cc_bin

    go_version = subprocess.check_output(
        [go_bin, 'version'], cwd=WTGO_DIR, env=build_env, text=True
    ).strip()
    go_env_lines = subprocess.check_output(
        [go_bin, 'env', 'GOOS', 'GOARCH'], cwd=WTGO_DIR, env=build_env, text=True
    ).splitlines()
    goos = go_env_lines[0].strip() if len(go_env_lines) >= 1 else ''
    goarch = go_env_lines[1].strip() if len(go_env_lines) >= 2 else ''

    if check_only:
        runtime_checked = False
        strategies: list = []
        if target.is_file():
            strategies = _query_strategies(target, rt_dir)
            if rt_dir is not None and (rt_dir / 'manifest.json').is_file():
                subprocess.run(
                    [str(target), 'abi-check', '--runtime', str(rt_dir)],
                    cwd=WTGO_DIR,
                    env=_runtime_env(rt_dir),
                    check=True,
                )
                runtime_checked = True
        return {
            'schema': 1,
            'check_only': True,
            'go_bin': go_bin,
            'cc_bin': cc_bin,
            'go_version': go_version,
            'goos': goos,
            'goarch': goarch,
            'binary': str(target),
            'binary_exists': target.is_file(),
            'strategies': strategies,
            'runtime_checked': runtime_checked,
        }

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_target = target.with_name(f'{target.stem}.tmp{target.suffix}')
    manifest_path = target.parent / 'manifest.json'
    manifest_tmp = manifest_path.with_name(f'{manifest_path.name}.tmp')
    try:
        subprocess.run(
            [go_bin, 'build', '-buildvcs=false', '-trimpath', '-o', str(tmp_target), './cmd/wtgo'],
            cwd=WTGO_DIR,
            env=build_env,
            check=True,
        )

        sha256_hex = hashlib.sha256(tmp_target.read_bytes()).hexdigest()
        strategies = _query_strategies(tmp_target, rt_dir)

        runtime_checked = False
        if rt_dir is not None and (rt_dir / 'manifest.json').is_file():
            subprocess.run(
                [str(tmp_target), 'abi-check', '--runtime', str(rt_dir)],
                cwd=WTGO_DIR,
                env=_runtime_env(rt_dir),
                check=True,
            )
            runtime_checked = True

        os.replace(tmp_target, target)
        manifest = {
            'schema': 1,
            'wtpy_abi_revision': 12,
            'binary': str(target),
            'sha256': sha256_hex,
            'built_at': datetime.now(timezone.utc).isoformat(),
            'go_version': go_version,
            'goos': goos,
            'goarch': goarch,
            'strategies': strategies,
            'runtime_checked': runtime_checked,
        }
        manifest_tmp.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8',
        )
        os.replace(manifest_tmp, manifest_path)
        return manifest
    except BaseException:
        tmp_target.unlink(missing_ok=True)
        manifest_tmp.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Build unified wtgo host binary.')
    parser.add_argument('--output', type=Path, default=None, help='Output binary path')
    parser.add_argument('--runtime', type=Path, default=None, help='WT ABI-12 runtime directory for abi-check')
    parser.add_argument('--check-only', action='store_true', help='Verify Go/CGO toolchain without building')
    args = parser.parse_args(argv)
    result = build_wtgo(output=args.output, runtime_dir=args.runtime, check_only=args.check_only)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode)
    except (OSError, ValueError) as error:
        raise SystemExit(str(error))
