"""只读拆解配对生成的 strategy.py，核对终端代码和依赖。不会运行策略或显示配置。"""
import argparse
import ast
from pathlib import Path


NETWORK = {'socket', '_socket', 'socketserver', 'ssl', '_ssl', 'http', 'urllib', 'urllib3',
           'requests', 'httpx', 'aiohttp', 'grpc', 'grpc_tools', 'xtquant', 'websocket'}


def literal(tree, name):
    return ast.literal_eval(next(n.value for n in tree.body if isinstance(n, ast.Assign)
                                 and getattr(n.targets[0], 'id', None) == name))


def imports(tree):
    result = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            result.update(alias.name.partition('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            result.add(node.module.partition('.')[0])
    return result


def inspect_script(script):
    outer = ast.parse(script)
    runtime = ast.parse(literal(outer, '_memory_runtime_source'))
    settings = literal(outer, '_settings')
    sources = literal(runtime, '_memory_sources')
    builtins = set(literal(runtime, '_memory_builtin_names'))
    body, = (n.args[0].value for n in ast.walk(outer) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Name) and n.func.id == 'compile'
             and getattr(n.args[1], 'value', None) == '<guanheng-memory-entry>')
    entry = ast.parse(body, feature_version=(3, 6))
    project = [outer, runtime, entry]
    for name, (text, _) in sources.items():
        if name.startswith('guanheng_qmt_shm_agent'):
            project.append(ast.parse(text))
    functions = {n.name: ast.dump(n) for n in entry.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
    return {
        'builtin_shm': settings['transport']['kind'] == 'builtin-shm',
        'network_modules': sorted(NETWORK.intersection(builtins | set(sources))),
        'network_imports': sorted(NETWORK.intersection(set().union(*map(imports, project)))),
        'loopback_literal': b'127.0.0.1' in script or b'localhost' in script,
        'frozen': {k: (s.replace('\r\n', '\n'), pkg) for k, (s, pkg) in sources.items()},
        'functions': functions, 'settings': settings,
    }


def compare(current, previous):
    print('same settings:', current['settings'] == previous['settings'])
    for field in ('frozen', 'functions'):
        old, new = previous[field], current[field]
        print('changed', field, sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path, nargs='?',
                        default=Path('build/qmt-proxy-manager/QmtProxyManager-win-x64/instances'))
    args = parser.parse_args()
    files = list(args.root.glob('*/pair-v2/strategy.py'))
    if not files:
        parser.error('No instance strategy files')
    for path in sorted(files):
        instance = path.parents[1]
        print(instance.name)
        current = inspect_script(path.read_bytes())
        for key in ('builtin_shm', 'network_modules', 'network_imports', 'loopback_literal'):
            print(key, current[key])
        backups = list(instance.rglob('pair-backup-*/previous/strategy.py'))
        if backups:
            compare(current, inspect_script(max(backups, key=lambda p: p.stat().st_mtime_ns).read_bytes()))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        raise SystemExit('Agent inspection failed: ' + type(exc).__name__) from None
