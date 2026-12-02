"""普通研究的冻结输入读取；按原路径与SHA找原字节，不改历史证明。"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re


def _sha(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            result.update(block)
    return result.hexdigest()


def _key(path):
    return os.path.normcase(os.path.abspath(path))


def protected_input_paths(registry):
    """冻结文件及实际导入/数据目录整组保护；dataset键只登记历史路径别名。"""
    if registry['schema'] != 'guanheng.research-inputs.v1':
        raise ValueError('research_input_registry_schema')
    for entry in registry['entries']:
        yield from entry['candidates']
    for entry in registry['named_inputs'].values():
        yield entry['old']
    for name, binding in registry['directories'].items():
        if not name.startswith('dataset:'):
            yield binding['old']
            yield binding['target']


class ResearchInputs:
    """仅消费已批准研究处置生成的身份映射，正式状态与金融恢复不用此映射。"""

    def __init__(self, layout, registry=None):
        self.layout = layout  # 当前明确选择的存储配置快照。
        self.registry_path = (Path(registry) if registry else
                              layout.path('work.research_registry'))  # 工作根内研究目录合同。
        raw = self.registry_path.read_bytes()
        value = json.loads(raw.decode('utf-8'))
        if value['schema'] != 'guanheng.research-inputs.v1':
            raise ValueError('research_input_registry_schema')
        self.sha256 = hashlib.sha256(raw).hexdigest()  # 本进程固定的身份映射摘要。
        self.entries = {}  # 原名/候选名与明确旧SHA对应同一原字节身份。
        self.named = value['named_inputs']  # 当前研究入口明确选择的源、分钟及库身份。
        self.directories = value['directories']  # 已批准根的旧/新位置，供历史模块导入边界使用。
        for entry in value['entries']:
            if not re.fullmatch('[0-9a-f]{64}', entry['sha256']):
                raise ValueError('research_input_sha256')
            for filename in (entry['old'], *entry['candidates']):
                key = (_key(filename), entry['sha256'])
                self.entries.setdefault(key, entry)

    def resolve(self, filename, expected_sha):
        """只返回字节身份相符的原件/批准现址/冻结快照；缺失版本明确失败。"""
        entry = self.entries.get((_key(filename), expected_sha))
        if entry is None:
            # 新研究的原位置仍可凭明确SHA读取；只有换址需要批准映射。
            original = Path(filename)
            if original.is_file() and _sha(original) == expected_sha:
                return original
            raise ValueError('research_input_identity_not_registered')
        for candidate in entry['candidates']:
            path = Path(candidate)
            if path.is_file() and _sha(path) == expected_sha:
                return path
        raise FileNotFoundError('research_input_frozen_version_unavailable')

    def named_path(self, name):
        entry = self.named[name]
        return self.resolve(entry['old'], entry['sha256'])

    def record_path(self, record, *, field='path'):
        try:
            return self.resolve(record[field], record['sha256'])
        except (ValueError, FileNotFoundError):
            if field == 'path' and record.get('snapshot'):
                return self.resolve(record['snapshot'], record['sha256'])
            raise

    def unique_path(self, filename):
        """旧模块无单独SHA参数时，仅接受该名称唯一已登记的字节身份。"""
        names = {sha for name, sha in self.entries if name == _key(filename)}
        if len(names) != 1:
            raise ValueError('research_input_explicit_identity_required')
        return self.resolve(filename, next(iter(names)))

    def read_record(self, record, *, field='path'):
        path = self.record_path(record, field=field)
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != record['sha256']:
            raise ValueError('research_input_changed_during_read')
        return raw

    def signal_path(self, proof, requested=None):
        filename = proof.get('signal_path')
        if filename:
            entries = [entry for entry in proof['sources'] if _key(filename) in (
                _key(entry.get('origin_path', entry['path'])), _key(entry['path']))]
        else:
            entries = [entry for entry in proof['sources']
                       if Path(entry.get('origin_path', entry['path'])).name == 'run_cross_market.py']
        if not entries and filename:
            resolved = self.unique_path(filename)
            expected = _sha(resolved)
            if requested is not None and self.resolve(requested, expected) != resolved:
                raise ValueError('research_input_signal_override')
            return resolved
        if len(entries) != 1:
            raise ValueError('research_input_signal_identity_missing')
        entry = entries[0]
        resolved = self.record_path(entry)
        if requested is not None and self.resolve(requested, entry['sha256']) != resolved:
            raise ValueError('research_input_signal_override')
        return resolved

    def directory_path(self, filename):
        for name, entry in self.directories.items():
            if _key(filename) in (_key(entry['old']), _key(entry['target'])):
                return self.directory(name)
        original = Path(filename)
        if original.is_dir():
            return original
        raise FileNotFoundError('research_input_directory_not_registered')

    def proof(self, filename):
        """只归一化研究证明的已知字段；原JSON与原始路径另存字段保持。"""
        value = json.loads(Path(filename).read_text(encoding='utf-8-sig'))
        if isinstance(value, list):
            for row in value:
                for field in ('source', 'snapshot'):
                    row['origin_' + field] = row[field]
                    row[field] = str(self.record_path(row, field=field))
            return value
        if 'sources' in value:
            has_signal = value.get('signal_path') or any(
                Path(row['path']).name == 'run_cross_market.py' for row in value['sources'])
            signal = self.signal_path(value) if has_signal else None
            for row in value['sources']:
                row['origin_path'] = row['path']
                row['path'] = str(self.record_path(row))
                if row.get('snapshot'):
                    row['origin_snapshot'] = row['snapshot']
                    row['snapshot'] = str(self.record_path(row, field='snapshot'))
            if signal:
                value['signal_path'] = str(signal)
        if value.get('reference'):
            value['origin_reference'] = value['reference']
            value['reference'] = str(self.directory_path(value['reference']))
        return value

    def directory(self, name):
        """迁移期间选已存在的批准位置；目录不能承载另一份未经校验的新输入。"""
        entry = self.directories[name]
        for filename in (entry['target'], entry['old']):
            path = Path(filename)
            if path.is_dir():
                return path
        raise FileNotFoundError('research_input_directory_unavailable')
