"""任务owner显式退役后才回收精确快照；日常运行不按目录年龄猜测用途。"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys

from data_lifecycle import (_active, _digest, _identity, _key, _lease,
                            _processes, _unlinked_parents, _unlink_name, _walk, _within)
from storage import StorageLayout
from storage_windows import native_path
from research_inputs import protected_input_paths


def _need(condition, code):
    if not condition:
        raise ValueError('storage_retention_' + code)


def _source(layout, path):
    path = Path(path).absolute()
    _need('..' not in path.parts, 'path_traversal')
    areas = [(name, layout.path('work.' + name)) for name in
             ('development', 'tests', 'build', 'cache', 'research', 'evidence')]
    matches = [(name, root) for name, root in areas if _within(path, root) and _key(path) != _key(root)]
    _need(len(matches) == 1, 'area')
    name, root = matches[0]
    _need(len(path.relative_to(root).parts) == (2 if name == 'research' else 1), 'task_boundary')
    registry = layout.path('work.research_registry')
    _need(not _within(registry, path) and not _within(path, registry.parent), 'shared_inputs')
    _need(not _within(layout.path('work.retention'), path), 'maintenance_owner')
    _unlinked_parents(path)
    return path


def referenced_paths(layout):
    """两类日常清理共用当前冻结输入、依赖目录和查看器登记。"""
    _need(hashlib.sha256(layout.source.read_bytes()).hexdigest() == layout.sha256, 'configuration_changed')
    paths = []
    registry = layout.path('work.research_registry')
    if registry.exists():
        paths.extend(protected_input_paths(json.loads(registry.read_bytes())))
    if 'runtime.viewer_root' in layout.paths:
        viewer = layout.path('runtime.viewer_root')
        value = json.loads((viewer / 'data.json').read_bytes())
        _need(isinstance(value.get('workspace'), list), 'viewer_workspaces')
        paths.append(str(viewer))
        for row in value['workspace']:
            _need(isinstance(row, dict) and isinstance(row.get('path'), str), 'viewer_workspace_path')
            paths.append(row['path'])
    _need(all(isinstance(path, str) and Path(path).is_absolute() for path in paths), 'reference_path')
    _need(hashlib.sha256(layout.source.read_bytes()).hexdigest() == layout.sha256, 'configuration_changed')
    return list(dict.fromkeys(os.path.abspath(path) for path in paths))


def _referenced(layout, source):
    return any(_within(path, source) or _within(source, path) for path in referenced_paths(layout))


def _other_processes():
    rows = _processes()
    # 只移除本操作员调用链；独立研究进程与业务owner始终进入引用检查。
    by_pid = {row['ProcessId']: row for row in rows}
    ancestors, pid = set(), os.getpid()
    while pid in by_pid and pid not in ancestors:
        ancestors.add(pid)
        pid = by_pid[pid]['ParentProcessId']
    return [row for row in rows if row['ProcessId'] not in ancestors]


def retire(layout, path, *, owner, reason, delete_after):
    source = _source(layout, path)
    _need(source.is_dir() and not _referenced(layout, source), 'referenced_or_missing')
    _need(not _active(source, _other_processes()), 'active')
    due = datetime.fromisoformat(delete_after)
    _need(due.tzinfo is not None and owner.strip() and reason.strip(), 'retirement_facts')
    records = list(_walk(source, []))
    for row in records:
        if row['kind'] == 'file':
            row['sha256'] = _digest(source / row['relative'])
    value = {'schema': 'guanheng.retired-task.v1', 'state': 'retired', 'source': str(source),
             'work_root': str(layout.path('work_root')), 'owner': owner, 'reason': reason,
             'retired_at': datetime.now(timezone.utc).isoformat(), 'delete_after': due.isoformat(),
             'members': records}
    folder = layout.path('work.retention')
    _unlinked_parents(folder)
    folder.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256((_key(source) + value['retired_at']).encode()).hexdigest()[:24]
    target = folder / (name + '.json')
    temporary = target.with_suffix('.preparing')
    with temporary.open('x', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
    temporary.rename(target)
    return target


def sweep(layout, *, apply=False):
    folder = layout.path('work.retention')
    _unlinked_parents(folder)
    results = []
    for record in sorted(folder.glob('*.json')) if folder.exists() else []:
        if record.name.endswith('.result.json'):
            continue
        try:
            result = _sweep_one(layout, record, apply=apply)
            if result is not None:
                results.append(result)
        except (OSError, ValueError) as error:
            results.append({'record': str(record), 'state': 'protected', 'error_type': type(error).__name__})
    return results


def _sweep_one(layout, record, *, apply):
    with _lease(record.with_suffix('.lock')):
        value = json.loads(record.read_bytes())
        _need(value['schema'] == 'guanheng.retired-task.v1' and value['state'] == 'retired', 'record')
        source = _source(layout, value['source'])
        _need(_key(value['work_root']) == _key(layout.path('work_root')), 'configuration_root_changed')
        receipt = record.with_suffix('.result.json')
        if receipt.exists() and json.loads(receipt.read_bytes()).get('state') == 'completed':
            return None
        if datetime.now(timezone.utc) < datetime.fromisoformat(value['delete_after']):
            return {'record': str(record), 'state': 'waiting'}
        _need(not _referenced(layout, source), 'referenced')
        _need(not _active(source, _other_processes()), 'active')
        # 部分删除只允许原成员子集；每次续核仍逐文件检查原SHA。
        expected = {row['relative']: row for row in value['members']}
        if native_path(source).exists():
            for row in _walk(source, []):
                prior = expected.get(row['relative'])
                _need(prior is not None and row['file_id'] == prior['file_id']
                      and row['kind'] == prior['kind'], 'changed_members')
                if row['kind'] == 'file':
                    _need(row == {k: v for k, v in prior.items() if k != 'sha256'}
                          and _digest(source / row['relative']) == prior['sha256'], 'changed_file')
        _need(native_path(source).exists() or receipt.exists(), 'missing_without_receipt')
        result = {'state': 'eligible', 'source': str(source),
                  'retirement_sha256': hashlib.sha256(record.read_bytes()).hexdigest()}
        if not apply:
            return result
        result['state'] = 'in_progress'
        _save_receipt(receipt, result)
        _need(not _active(source, _other_processes()), 'active_before_delete')
        _need(not _referenced(layout, source), 'referenced_before_delete')
        if native_path(source).exists():
            directories = []
            for row in _walk(source, []):
                path = source / row['relative']
                approved = expected.get(row['relative'])
                _need(approved is not None and row['file_id'] == approved['file_id'], 'changed_members')
                if row['kind'] == 'directory':
                    directories.append(path)
                else:
                    _need(_identity(path) == {k: approved[k] for k in ('size', 'mtime_ns', 'file_id', 'kind')}
                          and _digest(path) == approved['sha256'], 'changed_file')
                    _unlink_name(path, row['file_id'])
            for path in reversed(directories):
                native_path(path).rmdir()
        result['state'] = 'completed'
        _save_receipt(receipt, result)
        return result


def _save_receipt(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value), encoding='utf-8')
    os.replace(temporary, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--storage-config', required=True, type=Path)
    commands = parser.add_subparsers(dest='command', required=True)
    retirement = commands.add_parser('retire')
    retirement.add_argument('--path', required=True, type=Path)
    retirement.add_argument('--owner', required=True)
    retirement.add_argument('--reason', required=True)
    retirement.add_argument('--delete-after', required=True)
    cleanup = commands.add_parser('sweep')
    cleanup.add_argument('--apply', action='store_true')
    commands.add_parser('references')
    args = parser.parse_args()
    layout = StorageLayout.load(args.storage_config)
    if args.command == 'retire':
        print(retire(layout, args.path, owner=args.owner, reason=args.reason, delete_after=args.delete_after))
    elif args.command == 'sweep':
        print(json.dumps(sweep(layout, apply=args.apply), ensure_ascii=True))
    else:
        print(json.dumps({
            'storage_sha256': layout.sha256,  # 本次保护路径读取绑定的配置字节摘要。
            'paths': referenced_paths(layout),  # 当前受保护文件与整目录，去重后保持登记顺序。
        }, ensure_ascii=True))


if __name__ == '__main__':
    main()
