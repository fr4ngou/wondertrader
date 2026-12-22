"""Build, stage and verify the WT native runtime and its matching Python package."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
from urllib.request import urlopen

if __package__:
    from . import qmt_build_deps, wtpy_package
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import qmt_build_deps
    import wtpy_package

SUPPORT = Path(__file__).resolve().parent
ROOT = SUPPORT.parents[1]
NATIVE = ROOT / 'src/QmtAdapters/native'
SOURCES = NATIVE / 'cmake/sources.txt'


def archives(directory, offline):
    directory.mkdir(parents=True, exist_ok=True)
    for line in SOURCES.read_text().splitlines():
        name, version, digest, url = line.split()
        path = directory / f'{name}-{version}.tar.gz'
        if not path.is_file():
            if offline:
                raise FileNotFoundError(path)
            with TemporaryDirectory(dir=directory) as work:
                temp = Path(work) / path.name
                with urlopen(url, timeout=120) as response, temp.open('wb') as target:
                    shutil.copyfileobj(response, target)
                if sha256(temp.read_bytes()).hexdigest() != digest:
                    raise ValueError(f'下载校验失败 {url}')
                temp.replace(path)
        if sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f'构建依赖摘要不符 {path}')


def compile_runtime(args, stage):
    build = args.output
    cache = build / 'cmake'
    sources = build / 'dependencies'
    archives(sources, args.offline)
    options = [f'-DWT_ARCHIVES={sources.as_posix()}']
    if args.system_deps:
        if os.name == 'nt':
            raise ValueError('Windows 请改用 --dependency-prefix')
        deps = None
    else:
        deps = qmt_build_deps.dependency_prefix(build, args.dependency_prefix, offline=args.offline)
    if os.name == 'nt':
        definitions = build / 'configure.json'
        definitions.write_text(json.dumps(options), encoding='utf8')
        subprocess.run(['powershell.exe', '-NoProfile', '-File', ROOT / 'src/QmtAdapters/compile-windows.ps1',
                        '-Native', '-DependencyPrefix', deps, '-BuildDirectory', cache, '-RuntimeOutput', stage,
                        '-Jobs', str(args.jobs), '-ConfigureFile', definitions, *(['-Core'] if args.core else [])],
                       check=True)
        return
    env = os.environ.copy()
    if deps:
        env['PATH'] = str(deps / 'bin') + os.pathsep + env['PATH']
        # A service shell can already point at the previous runtime. Keep ldd and the
        # linker from silently resolving libraries against that deployment.
        env['LD_LIBRARY_PATH'] = env['LIBRARY_PATH'] = os.pathsep.join(
            str(deps / name) for name in ('lib', 'lib64', 'lib/x86_64-linux-gnu'))
    prefix = str(deps or '')
    args_file = build / 'prefix.txt'
    cache_key = f'{NATIVE}\n{prefix}'
    fresh = not args_file.exists() or args_file.read_text() != cache_key
    subprocess.run(['cmake', '-S', NATIVE, '-B', cache, '-G', 'Ninja', *(['--fresh'] if fresh else []),
                    '-DCMAKE_BUILD_TYPE=Release', '-DCMAKE_PREFIX_PATH=' + prefix, *options,
                    '-DWT_CORE_ONLY=' + ('ON' if args.core else 'OFF')], env=env, check=True)
    args_file.write_text(cache_key)
    subprocess.run(['cmake', '--build', cache, '--parallel', str(args.jobs)], env=env, check=True)
    subprocess.run(['cmake', '--install', cache, '--prefix', stage], env=env, check=True)
    if deps:
        # Only redistribute libraries resolved from our dependency prefix, never the system loader/libc.
        libraries = {p for p in stage.rglob('*') if p.is_file()}
        resolved = set()
        for binary in libraries:
            output = subprocess.check_output(['ldd', binary], env=env, text=True)
            for line in output.splitlines():
                if '=> not found' in line:
                    raise ValueError(f'{binary}: {line}')
                if ' => /' in line:
                    path = Path(line.split(' => ', 1)[1].rsplit(' (', 1)[0])
                    if path.is_relative_to(deps) and not path.is_relative_to(stage):
                        resolved.add(path)
        for path in resolved:
            if (stage / path.name).exists():
                raise ValueError(f'依赖与运行库重名 {path.name}')
            shutil.copy2(path, stage / path.name)


def manifest(build, stage, core, dependency_source):
    def git(*args):
        if not shutil.which('git'):
            return ''
        result = subprocess.run(['git', *args], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return result.stdout.strip().decode() if not result.returncode else ''

    # No timestamps or machine paths: rebuilding unchanged inputs produces the same identity.
    toolchain = dict(line.split('=', 1) for line in (build / 'cmake/wt-toolchain.txt').read_text().splitlines())
    revision = git('rev-parse', 'HEAD')
    changes = git('status', '--porcelain', '--', 'src', 'proto', 'scripts/project_support') if revision else None
    result = dict(schema=1, git_commit=revision or None, dirty=bool(changes) if revision else None,
                  profile='core' if core else 'full', system=platform.system(), architecture='x86_64',
                  wtpy=wtpy_package.UPSTREAM, wtpy_abi_revision=wtpy_package.ABI_REVISION, toolchain=toolchain,
                  dependency_source=dependency_source,
                  sources={line.split()[0]: line.split()[1:3] for line in SOURCES.read_text().splitlines()},
                  files={p.relative_to(stage).as_posix(): sha256(p.read_bytes()).hexdigest()
                         for p in sorted(stage.rglob('*')) if p.is_file()})
    (stage / 'manifest.json').write_text(json.dumps(result, sort_keys=True, indent=2) + '\n', encoding='utf8')


@contextmanager
def publish(pairs):
    """Rename on each destination volume. If activation fails, restore the entire previous set."""
    moved, installed = [], []
    try:
        for new, destination in pairs:
            if destination.is_symlink():
                raise ValueError(f'拒绝替换符号链接 {destination}')
            if destination.exists():
                backup = Path(mkdtemp(prefix='.wt-previous-', dir=destination.parent)) / destination.name
                destination.rename(backup)
                moved.append((backup, destination))
            if new is not None:
                new.rename(destination)
                installed.append((destination, new))
        yield
    except BaseException:
        for destination, new in reversed(installed):
            destination.rename(new)
        for backup, destination in reversed(moved):
            backup.rename(destination)
            backup.parent.rmdir()
        raise
    for backup, _ in moved:
        shutil.rmtree(backup.parent, ignore_errors=True)


def activate(python, wheel, stage, runtime):
    # Install to a staging site-packages on the same volume. Never uninstall the working package first.
    python = python.absolute()
    probe = "import sysconfig; print(sysconfig.get_path('platlib'))"
    site = Path(subprocess.check_output([python, '-I', '-c', probe], text=True).strip())
    uv = ROOT / 'build/deploy-tools/uv/Scripts/uv.exe'
    installer = ([uv, 'pip', 'install', '--python', python, '--no-cache'] if os.name == 'nt' and uv.is_file() else
                 [python, '-I', '-m', 'pip', 'install', '--no-cache-dir'])
    with qmt_build_deps.native_build_lock(site), TemporaryDirectory(dir=site, prefix='.wt-stage-') as tmp:
        temp = Path(tmp)
        subprocess.run([*installer, '--no-deps', '--no-index', '--target', temp, wheel], check=True)
        info, = temp.glob('wtpy-*.dist-info')
        pairs = [(stage, runtime), (temp / 'wtpy', site / 'wtpy')]
        pairs.extend((None, p) for p in site.glob('wtpy-*.dist-info') if p.name != info.name)
        pairs.append((info, site / info.name))
        with publish(pairs):
            subprocess.run([python, '-I', '-B', SUPPORT / 'wt_native_verify.py', '--runtime', runtime],
                           check=True, timeout=180)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'build/wt-native')
    parser.add_argument('--core', action='store_true')
    parser.add_argument('--python', type=Path, help='Install and verify in the specified Python environment')
    parser.add_argument('--jobs', type=int, default=4)
    parser.add_argument('--offline', action='store_true')
    parser.add_argument('--source-wheel', type=Path)
    select = parser.add_mutually_exclusive_group()
    select.add_argument('--dependency-prefix', type=Path)
    select.add_argument('--system-deps', action='store_true', help='Use an existing Linux system toolchain')
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error('--jobs must be positive')
    build = args.output = args.output.resolve()
    runtime = build / 'runtime'
    with qmt_build_deps.native_build_lock(build), TemporaryDirectory(dir=build, prefix='.native-') as tmp:
        if not args.python and runtime.exists() and any(runtime.iterdir()):
            parser.error('更新现有运行包时请用 --python 指定配套环境，单独打包请用新的 --output 目录')
        stage = Path(tmp) / 'runtime'
        compile_runtime(args, stage)
        source = 'system' if args.system_deps else ('external' if args.dependency_prefix else
                 'sha256:' + sha256(qmt_build_deps.LOCK.read_bytes()).hexdigest())
        manifest(build, stage, args.core, source)
        wheel = wtpy_package.build_wheel(stage, build / 'wheels', source=args.source_wheel, offline=args.offline)
        if args.python:
            activate(args.python, wheel, stage, runtime)
        else:
            with publish([(stage, runtime)]):
                pass
        print('WT native:', runtime, wheel)


if __name__ == '__main__':
    main()
