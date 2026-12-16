"""按职责解析部署存储位置；只用标准库，不启动业务或修改已采用状态。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import ntpath
import os
from pathlib import Path
import re
from types import MappingProxyType
from typing import Mapping


SCHEMA = 'guanheng.storage-layout.v1'
_ROOTS = ('market_root', 'account_root', 'formal_reports_root', 'work_root', 'runtime_root')
_MARKET = ('native_store', 'publication', 'observation', 'watchlist', 'strategy_history')
_MARKET_OPTIONAL = ('stock_catalog', 'history_reader')
_RUNTIME = ('wt_entry', 'wt_service', 'observer_entry', 'control')
_COMPONENTS = {
    **dict.fromkeys(('hpr', 'security_reference', 'batch', 'account_read', 'analysis_read'),
                    ('control_root', 'pair_directory')),
    **dict.fromkeys(('collector', 'collection_history', 'quotes', 'daily_history',
                     'account_observation', 'financial_quotes'), ('control_root',)),
    'analysis_window': ('directory', 'auxiliary_directory', 'publication'),
    'trade': ('pair_directory',),
}
_FILE_ROLES = {'reference.calendar', 'reference.exceptions', 'market.stock_catalog', 'market.history_reader',
               'runtime.adopted_components.analysis_window.publication', 'maintenance.python'}
_WORK_AREAS = {'development', 'tests', 'build', 'research', 'evidence', 'cache'}
_WORK_PATHS = (*sorted(_WORK_AREAS), 'research_registry', 'retention')
_ENV_ROLES = {
    'GUANHENG_BACKTEST_ARCHIVE_ROOT': 'formal_reports_root',
    'GUANHENG_OBSERVATION_ROOT': 'market.observation',
    'GUANHENG_WATCHLIST_ROOT': 'market.watchlist',
    'GUANHENG_LIVE_STRATEGY_HISTORY_ROOT': 'market.strategy_history',
}


def _need(condition, code):
    if not condition:
        raise ValueError('storage_layout_' + code)


def _object(value, fields, role):
    _need(type(value) is dict and set(value) == set(fields), role + '_fields')
    return value


def _pairs(items):
    value = {}
    for key, item in items:
        _need(key not in value, 'duplicate_field')
        value[key] = item
    return value


def _text(value):
    _need(type(value) is str and bool(value) and not any(ord(c) < 32 for c in value), 'path_string')
    return value


def _absolute(value):
    value = _text(value)
    path = Path(value)
    _need(path.is_absolute() and not value.startswith(('\\\\', '//')), 'absolute_local_path')
    _need('..' not in path.parts, 'path_traversal')
    return path.resolve()


def _relative(root, value):
    value = _text(value)
    pieces = value.replace('\\', '/').split('/')
    _need(not ntpath.splitdrive(value)[0] and not value.startswith(('/', '\\'))
          and all(part not in ('', '.', '..') for part in pieces), 'relative_path')
    for part in pieces:
        _segment(part)
    path = root.joinpath(*pieces).resolve()
    _need(path != root and root in path.parents, 'relative_escape')
    return path


def _segment(value):
    _text(value)
    _need(not re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', value)
          and value not in ('.', '..') and value == value.rstrip(' .')
          and not re.fullmatch(r'(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', value), 'path_segment')
    return value


def _overlap(first, second):
    return first == second or first in second.parents or second in first.parents


@dataclass(frozen=True)
class StorageLayout:
    """一次部署的不可变解析结果；现有模块继续拥有文件与恢复协议。"""

    source: Path  # 本次显式选择的受控配置文件，不使用cwd默认值。
    sha256: str  # 配置原字节摘要，供部署与维护记录核对。
    paths: Mapping[str, Path]  # 语义角色对应的已解析实际路径，只读映射。

    @classmethod
    def load(cls, filename=None, *, environment=None, check_existing=True):
        """参数与环境须一致；只读配置和路径元数据，不创建正式目录。"""
        environment = os.environ if environment is None else environment
        supplied = environment.get('GUANHENG_STORAGE_CONFIG')
        _need(filename is not None or supplied, 'configuration_required')
        selected = _absolute(str(filename) if filename is not None else supplied)
        if supplied:
            _need(_absolute(supplied) == selected, 'configuration_conflict')
        raw = selected.read_bytes()
        value = json.loads(raw.decode('utf-8-sig'), object_pairs_hook=_pairs)
        fields = (*_ROOTS, 'schema', 'market', 'daily', 'reference', 'runtime')
        _object(value, (*fields, *(name for name in ('work', 'maintenance') if name in value)), 'configuration')
        _need(value['schema'] == SCHEMA, 'schema')
        paths = {name: _absolute(value[name]) for name in _ROOTS}
        if 'work' in value:
            fields = (*_WORK_PATHS, 'maintenance_reports') if 'maintenance_reports' in value['work'] else _WORK_PATHS
            for field, text in _object(value['work'], fields, 'work').items():
                paths['work.' + field] = _relative(paths['work_root'], text)
        if 'maintenance' in value:
            for field, text in _object(value['maintenance'], ('legacy_build_root', 'python'), 'maintenance').items():
                paths['maintenance.' + field] = _absolute(text)
        for group, fields in (('market', _MARKET), ('daily', ('task_root', 'raw_store')),
                              ('reference', ('calendar', 'exceptions')),
                              ('runtime', (*_RUNTIME, 'adopted_components'))):
            if group == 'market':
                fields = (*fields, *(name for name in _MARKET_OPTIONAL if name in value[group]))
            if group == 'runtime':
                fields = (*fields, *(name for name in ('viewer_root', 'storage_tools') if name in value[group]))
            values = _object(value[group], fields, group)
            for field in fields:
                if field == 'adopted_components':
                    continue
                name = group + '.' + field
                relative = group in ('market', 'runtime') and field not in ('viewer_root', 'storage_tools', 'history_reader')
                paths[name] = (_relative(paths[group + '_root'], values[field])
                               if relative else _absolute(values[field]))
        components = _object(value['runtime']['adopted_components'], _COMPONENTS, 'components')
        for role, fields in _COMPONENTS.items():
            component = _object(components[role], fields, role)
            for field in fields:
                paths['runtime.adopted_components.' + role + '.' + field] = _absolute(component[field])
        layout = cls(selected, hashlib.sha256(raw).hexdigest(), MappingProxyType(paths))
        layout._validate(check_existing)
        return layout

    def _validate(self, check_existing):
        work = self.paths['work_root']
        for role, path in self.paths.items():
            if role != 'work_root' and not role.startswith('work.'):
                _need(not _overlap(work, path), 'work_overlaps_' + role)
            if check_existing and not role.startswith('work.'):
                _need(path.is_file() if role in _FILE_ROLES else path.is_dir(), 'missing_' + role)
        # market/runtime是容器根；具体角色互斥，主控制树包含已登记组件控制目录。
        roles = [role for role in self.paths if role not in ('market_root', 'runtime_root', 'work_root')
                 and not role.startswith('work.')]
        for index, first in enumerate(roles):
            for second in roles[index + 1:]:
                if not _overlap(self.paths[first], self.paths[second]):
                    continue
                nested = second if first == 'runtime.control' else first if second == 'runtime.control' else ''
                allowed = (nested.startswith('runtime.adopted_components.') and nested.endswith('.control_root')
                           and self.paths['runtime.control'] in self.paths[nested].parents)
                if {first, second} == {'maintenance.legacy_build_root', 'runtime.viewer_root'}:
                    allowed = self.paths['maintenance.legacy_build_root'] in self.paths['runtime.viewer_root'].parents
                if {first, second} == {'maintenance.python', 'runtime.storage_tools'}:
                    allowed = self.paths['runtime.storage_tools'] in self.paths['maintenance.python'].parents
                _need(allowed, 'role_overlap')
        areas = [self.paths['work.' + area] for area in _WORK_AREAS if 'work.' + area in self.paths]
        _need(not any(_overlap(a, b) for i, a in enumerate(areas) for b in areas[i + 1:]), 'work_area_overlap')

    def path(self, role):
        """返回明确角色；未知角色直接失败，不猜测默认目录。"""
        _need(role in self.paths, 'unknown_role')
        return self.paths[role]

    def require_path(self, role, current):
        """首次采用及启动时核实际位置；偏差不通过创建目录修复。"""
        _need(_absolute(str(current)) == self.path(role), 'binding_mismatch_' + role)

    def work_directory(self, area, task_id, *, topic=None, create=False):
        """按固定分区生成任务位置；仅明确请求时创建工作目录。"""
        _need(area in _WORK_AREAS, 'work_area')
        parts = []
        if area == 'research':
            parts.append(_segment(topic))
        else:
            _need(topic is None, 'unexpected_topic')
        parts.append(_segment(task_id))
        target = self.path('work.' + area).joinpath(*parts)
        resolved = target.resolve()
        _need(self.path('work_root') in resolved.parents, 'work_escape')
        for role, path in self.paths.items():
            if role != 'work_root' and not role.startswith('work.'):
                _need(not _overlap(resolved, path), 'work_role_overlap')
        if create:
            target.mkdir(parents=True, exist_ok=True)
            _need(target.resolve() == resolved, 'work_path_changed')
        return resolved

    def observer_environment(self, environment):
        """只对已采用主实例注入；活动旧Preview沿其独立配置运行。"""
        result = dict(environment)
        for key, role in _ENV_ROLES.items():
            if result.get(key):
                self.require_path(role, result[key])
            result[key] = str(self.path(role))
        result['GUANHENG_STORAGE_CONFIG'] = str(self.source)
        return result

    def component_paths(self, role):
        """向原组件路径字段提供同一配置值；不复制其凭据或业务参数。"""
        if role == 'execution':
            return {'control_root': self.path('account_root') / 'execution-control'}
        _need(role in _COMPONENTS, 'component_role')
        result = {field: self.path('runtime.adopted_components.' + role + '.' + field)
                  for field in _COMPONENTS[role]}
        if role == 'trade':
            result['control_root'] = self.path('account_root') / 'trade-control'
        return result

    def snapshot(self):
        """只输出路径与配置身份，调用者可将其写入受控部署记录。"""
        return {'schema': SCHEMA, 'configuration': str(self.source), 'sha256': self.sha256,
                'paths': {role: str(path) for role, path in self.paths.items()}}
