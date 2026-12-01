"""执行已批准的精确目录清单；默认只准备快照，原件操作逐项留收据。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

from storage import StorageLayout
from storage_windows import native_path, path_attributes


def _need(condition, message):
    if not condition:
        raise ValueError('data_lifecycle_' + message)


def _key(path):
    return os.path.normcase(os.path.abspath(path))


def _within(path, root):
    path, root = _key(path), _key(root)
    return path == root or path.startswith(root + os.sep)


def _digest(path):
    result = hashlib.sha256()
    with native_path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def _copy_new(source, target):
    """排他创建新副本；不原位写已有路径，避免候选硬链接影响其它owner。"""
    if os.name == 'nt':
        from storage_windows import copy_new_file
        copy_new_file(source, target)
        return
    with native_path(source).open('rb') as reader, native_path(target).open('xb') as writer:
        shutil.copyfileobj(reader, writer, length=1024 * 1024)
        writer.flush()
        # Windows打开句柄保持期间禁止重命名替换；属性只施加到本次新建文件。
        shutil.copystat(native_path(source), native_path(target))


def _unlink_name(path, expected_file_id):
    """只对原生WinError5且只读的批准名称使用不改共享属性的删除接口。"""
    try:
        native_path(path).unlink()
    except PermissionError as error:
        if os.name != 'nt' or getattr(error, 'winerror', None) != 5:
            raise
        actual = native_path(path).lstat()
        if not getattr(actual, 'st_file_attributes', 0) & 1:
            raise
        _need(actual.st_ino == expected_file_id, 'readonly_identity_changed')
        from storage_windows import unlink_readonly_name
        unlink_readonly_name(path, expected_file_id)


def _identity(path):
    value = native_path(path).lstat()
    _need(not stat.S_ISLNK(value.st_mode) and not getattr(value, 'st_file_attributes', 0) & 0x400,
          'reparse_point')
    _need(stat.S_ISREG(value.st_mode) or stat.S_ISDIR(value.st_mode), 'file_type')
    return {'size': value.st_size if stat.S_ISREG(value.st_mode) else 0, 'mtime_ns': value.st_mtime_ns, 'file_id': value.st_ino,
            'kind': 'directory' if stat.S_ISDIR(value.st_mode) else 'file'}


def _unlinked_parents(path):
    for current in (Path(path), *Path(path).parents):
        if os.name == 'nt':
            attributes = path_attributes(current)
            _need(attributes is None or not attributes & 0x400, 'reparse_point')
            continue
        if native_path(current).exists() or native_path(current).is_symlink():
            _identity(current)


def _walk(source, exclusions):
    """排序后逐目录流式扫描；不跟随联接，保留空目录。"""
    stack = [Path(source)]
    while stack:
        current = stack.pop()
        if any(_within(current, excluded) for excluded in exclusions):
            continue
        info = _identity(current)
        relative = str(current.relative_to(source))
        yield {'relative': relative, **info}
        if info['kind'] == 'directory':
            with os.scandir(native_path(current)) as children:
                stack.extend(sorted((current / child.name for child in children), key=lambda p: p.name.casefold(), reverse=True))


def _processes():
    # 命令行仅在内存用于引用保护；不把连接参数或私有正文写入收据。
    command = "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress"
    result = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', command],
                            check=True, capture_output=True, encoding='utf-8', errors='replace')
    rows = json.loads(result.stdout)
    return rows if isinstance(rows, list) else [rows]


def _active(source, processes):
    source = str(source).replace('/', '\\').casefold()
    by_pid = {row.get('ProcessId'): row for row in processes}
    ancestors, pid = set(), os.getpid()
    while pid in by_pid and pid not in ancestors:
        ancestors.add(pid)
        pid = by_pid[pid].get('ParentProcessId')
    for row in processes:
        if row.get('ProcessId') == os.getpid():
            continue
        command = row.get('CommandLine') or ''
        # 调用本执行器的shell必然带--source；只排除本调用链，独立研究进程仍受保护。
        if (row.get('ProcessId') in ancestors and Path(__file__).name in command
                and '--manifest-sha256' in command):
            continue
        for field in ('ExecutablePath', 'CommandLine'):
            text = (row.get(field) or '').replace('/', '\\').casefold()
            start = 0
            while (index := text.find(source, start)) >= 0:
                end = index + len(source)
                if end == len(text) or text[end] in '\\"\' \t\r\n':
                    return True
                start = index + 1  # 同名前缀邻居不构成引用；仍核后续的真实路径。
    return False


@contextmanager
def _lease(path):
    """系统锁随进程退出释放；收据保留，崩溃后由显式resume续核。"""
    with Path(path).open('a+b') as stream:
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _inventory_digest(source, exclusions, *, with_hash=False):
    digest = hashlib.sha256()
    for item in _walk(source, exclusions):
        if with_hash and item['kind'] == 'file':
            item['sha256'] = _digest(Path(source) / item['relative'])
        digest.update((json.dumps(item, ensure_ascii=True, sort_keys=True, separators=(',', ':')) + '\n').encode())
    return digest.hexdigest()


def _content_line(item, sha=None):
    value = {'relative': item['relative'], 'kind': item['kind'], 'sha256': sha}
    return (json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')) + '\n').encode()


def _content_digest(source):
    digest = hashlib.sha256()
    for item in _walk(source, []):
        digest.update(_content_line(item, _digest(Path(source) / item['relative']) if item['kind'] == 'file' else None))
    return digest.hexdigest()


def _expected_copy_digest(plan):
    """副本内容证明来自已绑定SHA的准备快照，收据不能自报另一份内容。"""
    digest = hashlib.sha256()
    with gzip.open(plan['snapshot'], 'rt', encoding='utf-8') as stream:
        for line in stream:
            item = json.loads(line)
            digest.update(_content_line(item, item['sha256'] if item['kind'] == 'file' else None))
    return digest.hexdigest()


def _metadata(item):
    value = {key: value for key, value in item.items() if key not in ('relative', 'sha256')}
    if value['kind'] == 'directory':
        value['size'] = 0  # Windows目录size不表示内容大小，枚举前后可变；成员/ID/mtime另核。
    return value


def _expected_inventory_digest(plan, *, with_hash=True):
    """核原快照字节证明；可投影元数据，完整内容证明仍供复制后与退出前核验。"""
    original, normalized = hashlib.sha256(), hashlib.sha256()
    with gzip.open(plan['snapshot'], 'rt', encoding='utf-8') as stream:
        for line in stream:
            item = json.loads(line)
            original.update(line.encode('utf-8'))
            if item['kind'] == 'directory':
                item['size'] = 0
            if not with_hash:
                item.pop('sha256', None)
            normalized.update((json.dumps(item, ensure_ascii=True, sort_keys=True, separators=(',', ':')) + '\n').encode())
    _need(original.hexdigest() == plan['inventory_sha256'], 'inventory_snapshot_identity')
    return normalized.hexdigest()


def _verify_remaining(source, plan):
    """中断后的源只能是原快照的子序列；未知文件和换身份文件一律停止。"""
    if not native_path(source).exists():
        return
    with gzip.open(plan['snapshot'], 'rt', encoding='utf-8') as stream:
        expected = iter(json.loads(line) for line in stream)
        for actual in _walk(source, plan['exclusions']):
            for item in expected:
                if item['relative'] == actual['relative']:
                    break
            else:
                raise ValueError('data_lifecycle_unexpected_remaining_member')
            _need(actual['kind'] == item['kind'] and actual['file_id'] == item['file_id'], 'remaining_identity_changed')
            if actual['kind'] == 'file':
                _need(_metadata(actual) == _metadata(item), 'remaining_file_changed')
                if 'sha256' in item:
                    _need(_digest(source / actual['relative']) == item['sha256'], 'remaining_content_changed')


class Lifecycle:
    """每个动作都绑定原清单SHA、源身份及已验证目标；不推断新的删项。"""

    def __init__(self, layout, manifest, expected_sha, preflight, root_snapshot, output):
        self.layout = layout  # 当前选定的工作根和正式角色，只读解析结果。
        self.manifest_path = Path(manifest)  # 用户批准的固定处置清单。
        self.manifest_sha = _digest(manifest)  # 本次所有收据使用同一清单身份。
        _need(self.manifest_sha == expected_sha, 'manifest_changed')
        value = json.loads(self.manifest_path.read_text(encoding='utf-8'))
        self.rows = {_key(row['source']): row for row in value['top_level'] + value['subpaths']}  # 唯一路径动作。
        self.cutoff_ns = int(datetime.fromisoformat(value['captured_at']).timestamp() * 1_000_000_000)  # 新写入停止该项。
        check = json.loads(Path(preflight).read_text(encoding='utf-8'))
        _need(check['frozen_manifest_sha256'] == expected_sha and not check.get('global_stops'), 'preflight_invalid')
        self.eligible = {_key(row['source']): row for row in check['actions']}  # 刷新后的逐项引用准入。
        self.roots = list(json.loads(Path(root_snapshot).read_text(encoding='utf-8')))  # 仅用户命名的审计根。
        self.protected = [row['source'] for row in self.rows.values() if row['action'].startswith('KEEP')]  # 原位例外。
        self.protected.extend(check.get('additional_protected_roots', []))  # 含CWD隐式读取的已采用运行目录。
        if 'runtime.viewer_root' in layout.paths:
            self.protected.append(str(layout.path('runtime.viewer_root')))
        self.output = Path(output).resolve()  # 工作根内的逐项快照与结果。
        _need(_within(self.output, layout.path('work_root')), 'receipt_outside_work')
        _unlinked_parents(self.output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.completed_sources = set()  # 只用于解释本执行器已留证的子项删除导致的父目录mtime变化。
        self.completed_rows = {}
        for receipt in self.output.glob('*.result.json'):
            prior = json.loads(receipt.read_text(encoding='utf-8'))
            if (prior.get('state') == 'completed' and prior.get('manifest_sha256') == self.manifest_sha
                    and _key(prior['source']) in self.rows):
                self.completed_sources.add(_key(prior['source']))
                self.completed_rows[_key(prior['source'])] = prior

    def _row(self, source):
        source = Path(source).absolute()
        _need(_key(source) in self.rows, 'unknown_source')
        row = self.rows[_key(source)]
        _need(any(_within(source, root) and _key(source) != _key(root) for root in self.roots), 'source_boundary')
        _unlinked_parents(source)
        _need(not _within(self.layout.path('work_root'), source), 'source_contains_work')
        check = self.eligible.get(_key(source), {})
        _need(check.get('status', '').startswith('ELIGIBLE_'), 'source_not_eligible')
        return source, row, check

    def _exclusions(self, source, row):
        result = list(row.get('exclusions', []))
        result.extend(path for path in self.protected
                      if _key(path) != _key(source) and _within(path, source))
        for child in self.rows.values():
            if _key(child['source']) != _key(source) and _within(child['source'], source):
                result.append(child['source'])
        return sorted(set(path for path in result if not (
            _key(path) in self.completed_sources and not native_path(path).exists())))

    def _protection(self, source, row, exclusions):
        for protected in self.protected:
            _need(not _within(source, protected), 'inside_protected_source')
            if _within(protected, source):
                _need(not row['action'].startswith('DELETE')
                      and any(_within(protected, excluded) for excluded in exclusions), 'protected_source')

    def prepare(self, source):
        source, row, preflight = self._row(source)
        _need(row['action'].startswith(('DELETE', 'MIGRATE')), 'unsupported_action')
        _need(row['action'] != 'MIGRATE_LINK_ONLY', 'link_requires_separate_operation')
        _need('PRUNED' not in row['action'] and 'UNIQUE_RAW' not in row['action'], 'raw_pruning_required_first')
        original = _identity(source)
        expected = preflight.get('source_identity_now')
        if expected:
            own_child_change = any(_within(done, source) and _key(done) != _key(source)
                                   for done in self.completed_sources)
            _need(original['file_id'] == expected['file_id']
                  and (original['mtime_ns'] == expected['mtime_ns'] or original['kind'] == 'directory'
                       and own_child_change), 'source_identity_changed')
        exclusions = self._exclusions(source, row)
        # 已知整树含链接且没有排除项时，先交专门流程，避免重复扫描和散列。
        _need(not row.get('links') or exclusions, 'known_unpruned_link')
        self._protection(source, row, exclusions)
        if row['action'].startswith('MIGRATE'):
            target = Path(row['target']).absolute()
            _need(_within(target, self.layout.path('work_root')) and target != self.layout.path('work_root'), 'target_boundary')
            _need(not native_path(target).exists() and not native_path(target).is_symlink(), 'target_exists')
            _unlinked_parents(target)
        else:
            target = None
        _need(not _active(source, _processes()), 'active_source')
        unit = hashlib.sha256(_key(source).encode('utf-8')).hexdigest()[:24]
        snapshot = self.output / (unit + '.inventory.jsonl.gz')
        _need(not snapshot.exists(), 'snapshot_exists')
        digest, files, directories, size = hashlib.sha256(), 0, 0, 0
        try:
            with gzip.open(snapshot, 'wt', encoding='utf-8', newline='\n') as stream:
                for item in _walk(source, exclusions):
                    created = getattr(native_path(source / item['relative']).stat(), 'st_birthtime_ns', None)
                    _need(created is None or created <= self.cutoff_ns, 'member_created_after_approval')
                    if item['kind'] == 'file':
                        _need(item['mtime_ns'] <= self.cutoff_ns, 'file_changed_after_approval')
                        files += 1
                        size += item['size']
                        if target:
                            item['sha256'] = _digest(source / item['relative'])
                    else:
                        directories += 1
                    line = json.dumps(item, ensure_ascii=True, sort_keys=True, separators=(',', ':')) + '\n'
                    digest.update(line.encode('utf-8'))
                    stream.write(line)
            measured = row.get('measured') or row.get('observed') or row
            completed = [done for name, done in self.completed_rows.items()
                         if name != _key(source) and _within(name, source)]
            if not exclusions and measured.get('files') is not None:
                _need(files == measured['files'] - sum(done['files'] for done in completed), 'source_file_count_changed')
            if not exclusions and measured.get('logical_bytes') is not None:
                _need(size == measured['logical_bytes'] - sum(done['logical_bytes'] for done in completed), 'source_size_changed')
        except BaseException:
            snapshot.unlink(missing_ok=True)  # 仅撤回本次尚未完成的自有快照。
            raise
        plan = {'schema': 'guanheng.data-lifecycle-unit.v1', 'state': 'prepared',
                'source': str(source), 'target': str(target) if target else None, 'action': row['action'],
                'manifest_sha256': self.manifest_sha, 'storage_sha256': self.layout.sha256,
                'operation_mode': ('rename' if target and not exclusions and native_path(source).stat().st_dev
                                   == self.layout.path('work_root').stat().st_dev else 'copy' if target else 'delete'),
                'exclusions': exclusions, 'source_identity': original, 'snapshot': str(snapshot),
                'inventory_sha256': digest.hexdigest(), 'snapshot_sha256': _digest(snapshot),
                'files': files, 'directories': directories, 'logical_bytes': size}
        filename = self.output / (unit + '.json')
        with filename.open('x', encoding='utf-8') as stream:
            json.dump(plan, stream, ensure_ascii=False, indent=2)
        return filename, plan

    def apply(self, plan_file, *, resume=False):
        plan_file = Path(plan_file)
        _need(_within(plan_file, self.output), 'plan_boundary')
        with _lease(self.output / (plan_file.stem + '.lock')):
            result = self._apply(plan_file, resume=resume)
            if result['state'] == 'completed':
                self.completed_sources.add(_key(result['source']))
                self.completed_rows[_key(result['source'])] = result
            return result

    def _apply(self, plan_file, *, resume):
        plan_file = Path(plan_file)
        _need(_within(plan_file, self.output), 'plan_boundary')
        plan = json.loads(plan_file.read_text(encoding='utf-8'))
        _need(plan['state'] == 'prepared' and plan['manifest_sha256'] == self.manifest_sha
              and plan['storage_sha256'] == self.layout.sha256, 'plan_identity')
        _need(_within(plan['snapshot'], self.output) and _digest(plan['snapshot']) == plan['snapshot_sha256'], 'snapshot_changed')
        expected_inventory = _expected_inventory_digest(plan)
        source, row, _ = self._row(plan['source'])
        _need(plan['action'] == row['action'] and plan['target'] == row.get('target'), 'action_changed')
        _need(plan['exclusions'] == self._exclusions(source, row), 'exclusions_changed')
        _need(plan['operation_mode'] != 'rename' or not plan['exclusions'], 'rename_exclusions')
        _need(plan['operation_mode'] in (('rename', 'copy') if plan['target'] else ('delete',)), 'mode_invalid')
        self._protection(source, row, plan['exclusions'])
        _need(not _active(source, _processes()), 'active_source')
        receipt = self.output / (plan_file.stem + '.result.json')
        if resume:
            result = json.loads(receipt.read_text(encoding='utf-8'))
            _need(result['state'] in ('incomplete', 'in_progress')
                  and result['plan_sha256'] == _digest(plan_file), 'resume_receipt_invalid')
            _need(all(result.get(key) == value for key, value in plan.items() if key != 'state'), 'resume_plan_fields_changed')
            _verify_remaining(source, plan)
        else:
            _need(not receipt.exists(), 'result_exists')
            _need(_identity(source) == _metadata(plan['source_identity']), 'source_changed')
            # copy先只核完整元数据；逐文件复制及退出前仍核原SHA，避免重复读整份HDD源。
            initial_hash = bool(plan['target']) and plan['operation_mode'] != 'copy'
            initial_expected = (_expected_inventory_digest(plan, with_hash=False)
                                if plan['operation_mode'] == 'copy' else expected_inventory)
            _need(_inventory_digest(source, plan['exclusions'], with_hash=initial_hash)
                  == initial_expected, 'inventory_changed')
            result = dict(plan, state='in_progress', phase='prepared', plan_sha256=_digest(plan_file),
                          started_at=datetime.now().astimezone().isoformat())

        def save():
            temporary = receipt.with_suffix('.tmp')
            temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(temporary, receipt)

        save()
        directories = []
        copied, removed = result.get('copied_files', 0), result.get('removed_files', 0)
        staging_verified_here = False  # 只复用本次调用刚完成的整树证明；中断恢复始终重验。
        try:
            target = Path(plan['target']) if plan['target'] else None
            expected_copy = _expected_copy_digest(plan) if target else None
            staging = target.with_name(target.name + '.' + plan_file.stem + '.copying') if target else None
            if target:
                _need(_within(target, self.layout.path('work_root')), 'target_boundary')
                _unlinked_parents(target)
                _need(_within(staging, self.layout.path('work_root')), 'staging_boundary')
                _unlinked_parents(staging)
                if 'staging' in result:
                    _need(result['staging'] == str(staging), 'staging_identity')
                native_path(target.parent).mkdir(parents=True, exist_ok=True)
            # 同卷整项移动保持原字节、文件ID和硬链接；有例外的目录走逐文件保留源骨架。
            rename = plan['operation_mode'] == 'rename'
            if rename:
                _need(result['phase'] in ('prepared', 'renaming'), 'rename_phase_invalid')
                result['phase'] = 'renaming'
                save()
                if native_path(source).exists():
                    _need(not native_path(target).exists(), 'target_changed')
                    _need(not _active(source, _processes()), 'active_source_before_rename')
                    native_path(source).rename(native_path(target))
                if _inventory_digest(target, [], with_hash=True) != expected_inventory:
                    if not native_path(source).exists():
                        native_path(target).rename(native_path(source))
                        result['rollback_performed'] = True
                    raise ValueError('data_lifecycle_renamed_inventory_changed')
                result.update(state='completed', mode='same_volume_rename', copied_files=0,
                              relocated_files=plan['files'], removed_files=0)
                save()
                return result
            if target and result['phase'] in ('prepared', 'copying'):
                # 先复制全部文件并核内容；任一复制失败都保留原件，不进入源退出阶段。
                _need(not native_path(target).exists(), 'target_changed')
                if result['phase'] == 'prepared':
                    _need(not native_path(staging).exists(), 'staging_exists')
                    _need(shutil.disk_usage(self.layout.path('work_root')).free >= plan['logical_bytes'], 'insufficient_space')
                    result.update(phase='copying', staging=str(staging))
                    save()
                else:
                    _need(result['staging'] == str(staging), 'staging_identity')
                hardlinks, content, copied = {}, hashlib.sha256(), 0
                with gzip.open(plan['snapshot'], 'rt', encoding='utf-8') as stream:
                    for line in stream:
                        item = json.loads(line)
                        relative = item['relative']
                        src, dst = source / relative, staging / relative
                        _need(_within(src, source) and _within(dst, staging), 'snapshot_escape')
                        _need(_identity(src) == _metadata(item), 'copy_source_changed')
                        if item['kind'] == 'directory':
                            native_path(dst).mkdir(parents=True, exist_ok=resume)
                            _unlinked_parents(dst)
                            content.update(_content_line(item))
                            continue
                        _unlinked_parents(dst)
                        _need(resume or not native_path(dst).exists(), 'copy_target_exists')
                        reusable = False
                        if native_path(dst).exists():
                            candidate = _identity(dst)
                            _need(candidate['kind'] == 'file', 'candidate_file_type')
                            reusable = (item['file_id'] not in hardlinks
                                        and native_path(dst).stat().st_nlink == 1
                                        and candidate['size'] == item['size']
                                        and candidate['mtime_ns'] == item['mtime_ns']
                                        and _digest(dst) == item['sha256'])
                            if not reusable:
                                _unlink_name(dst, candidate['file_id'])  # 仅退出候选名，不写共享inode。
                        inode = item['file_id']
                        if reusable:
                            hardlinks[inode] = dst  # 不写此inode或属性；额外硬链接不会受影响。
                        elif inode in hardlinks:
                            os.link(native_path(hardlinks[inode]), native_path(dst))
                        else:
                            _copy_new(src, dst)
                            hardlinks[inode] = dst
                        sha = _digest(src)
                        _need(sha == item['sha256'] == _digest(dst), 'copy_hash_mismatch')
                        content.update(_content_line(item, sha))
                        copied += 1
                # 复制期间新增或变更时保留源，目标作为本次未完成候选留证。
                _need(_inventory_digest(source, plan['exclusions'], with_hash=True) == expected_inventory, 'source_changed_during_copy')
                _need(_content_digest(staging) == content.hexdigest() == expected_copy, 'staging_content_changed')
                staging_verified_here = True
                result.update(phase='publishing', verified_copy_digest=expected_copy, copied_files=copied)
                save()
            if target and result['phase'] == 'publishing':
                _need(result.get('verified_copy_digest') == expected_copy, 'copy_receipt_proof_changed')
                if native_path(staging).exists():
                    _need(not native_path(target).exists(), 'target_changed')
                    if not staging_verified_here:
                        _need(_content_digest(staging) == expected_copy, 'staging_content_changed')
                    native_path(staging).rename(native_path(target))
                result['phase'] = 'source_exit'
                save()
            if target:
                _need(result['phase'] == 'source_exit'
                      and result.get('verified_copy_digest') == expected_copy
                      and _content_digest(target) == expected_copy, 'copy_proof_invalid')
            else:
                result['phase'] = 'source_exit'
                save()
            _need(not _active(source, _processes()), 'active_source_before_exit')
            _verify_remaining(source, plan)
            with gzip.open(plan['snapshot'], 'rt', encoding='utf-8') as stream:
                for line in stream:
                    item = json.loads(line)
                    src = source / item['relative']
                    _need(_within(src, source), 'snapshot_escape')
                    if item['kind'] == 'directory':
                        directories.append(src)
                        continue
                    if resume and not native_path(src).exists():
                        continue
                    _need(_identity(src) == _metadata(item), 'delete_source_changed')
                    _unlink_name(src, item['file_id'])
                    removed += 1
            for directory in reversed(directories):
                if not native_path(directory).exists():
                    continue
                try:
                    native_path(directory).rmdir()
                except OSError:
                    if not plan['exclusions']:
                        raise  # 新内容、占用等保留现场，不用递归删除扩大范围。
            if native_path(source).exists():
                for item in _walk(source, plan['exclusions']):
                    remaining = source / item['relative']
                    _need(item['kind'] == 'directory'
                          and any(_within(excluded, remaining) for excluded in plan['exclusions']), 'unapproved_remaining_content')
            result.update(state='completed', mode='verified_copy_then_source_exit' if target else 'verified_delete',
                          copied_files=copied, removed_files=removed)
        except BaseException as error:
            result.update(state='incomplete', error_type=type(error).__name__,
                          error_errno=getattr(error, 'errno', None), error_winerror=getattr(error, 'winerror', None),
                          copied_files=copied, removed_files=removed)
            save()
            raise
        save()
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description='只处理固定批准清单，默认准备并核查，不移动或删除原件')
    parser.add_argument('--storage-config', required=True, type=Path)
    parser.add_argument('--manifest', required=True, type=Path)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--preflight', required=True, type=Path)
    parser.add_argument('--root-snapshot', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--apply-plan', type=Path)
    parser.add_argument('--resume-plan', type=Path)
    args = parser.parse_args(argv)
    try:
        _need(sum(value is not None for value in (args.source, args.apply_plan, args.resume_plan)) == 1, 'choose_prepare_apply_or_resume')
        layout = StorageLayout.load(args.storage_config)
        executor = Lifecycle(layout, args.manifest, args.manifest_sha256, args.preflight, args.root_snapshot, args.output)
        if args.apply_plan or args.resume_plan:
            result = executor.apply(args.apply_plan or args.resume_plan, resume=args.resume_plan is not None)
            print(json.dumps({k: result.get(k) for k in ('state', 'action', 'files', 'logical_bytes', 'mode')}, ensure_ascii=True))
        else:
            filename, result = executor.prepare(args.source)
            print(json.dumps({'state': 'prepared', 'plan': str(filename), 'files': result['files'],
                              'logical_bytes': result['logical_bytes']}, ensure_ascii=True))
        return 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(json.dumps({'state': 'stopped', 'error_type': type(error).__name__,
                          'error_code': str(error) if isinstance(error, ValueError)
                          and str(error).startswith('data_lifecycle_') else 'data_lifecycle_operation_failed'}, ensure_ascii=True))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
