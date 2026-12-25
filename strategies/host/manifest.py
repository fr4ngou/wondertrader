"""通用策略清单（V2 兼容 V1）、参数校验与已保存策略组解析器（零 Web 依赖）。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import importlib.util
import inspect
import json
from math import isfinite
from pathlib import Path
import re
import sys

if __package__ == 'host':
    from backtest_paths import JOINT_CTA_STRATEGY
else:
    from ..backtest_paths import JOINT_CTA_STRATEGY
from .process_identity import read_json

STRATEGY_ID_RE = re.compile(r'^[a-zA-Z0-9_][a-zA-Z0-9_.+-]{0,63}$')
GROUP_ID_RE = re.compile(r'^[A-Za-z0-9_.+@-]{1,64}$')
ENTRYPOINT_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_.]*):([A-Za-z_][A-Za-z0-9_]*)$')
WTGO_ENTRYPOINT_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_.-]{0,63}$')
VALID_RUNTIMES = frozenset({'python', 'wtgo'})
ENVELOPE_KEYS = frozenset({
    'strategy',
    'version',
    'strategy_version',
    'entry',
    'instruments',
    'benchmarks',
    'parameters',
    'slippage',
    'inventory',
    'inventory_baseline',
    'inventory_quantities',
    'start',
    'end',
    'members',
    'instance_name',
    'name',
    'portfolio_id',
    'portfolio_name',
    'portfolio_uid',
    'group_revision',
    'config_version',
    'parameters_digest',
    'runtime_dir',
    'descriptor_ref',
    'descriptor_digest',
    'run_id',
    'runs_root',
    'launch_source',
    'replay',
    'group_id',
    'tab_id',
    'launch_target',
    'strategy_root',
})


def field_type(value) -> str | None:
    return {bool: 'boolean', int: 'integer', float: 'number', str: 'string'}.get(type(value))


def matches_type(kind: str, value) -> bool:
    actual = field_type(value)
    if kind == 'number':
        return actual == 'integer' or (actual == 'number' and isfinite(value))
    return actual == kind and kind in ('integer', 'string', 'boolean')


def discover_strategies(strategy_root: str | Path) -> dict[str, Path]:
    """扫描策略源码根目录下的所有合法 strategy.json（禁止符号链接越界与重复 ID）。"""
    root = Path(strategy_root).resolve()
    folders: dict[str, Path | None] = {}
    for pattern in ('*/strategy.json', '*/*/strategy.json'):
        for path in sorted(root.glob(pattern)):
            try:
                if (
                    path.resolve() != path
                    or any(part.startswith('.') for part in path.relative_to(root).parts)
                    or not path.is_file()
                    or path.stat().st_size > 262144
                ):
                    continue
                spec = read_json(path)
                if not isinstance(spec, dict):
                    continue
                name = spec.get('id')
                version = str(spec.get('version', 'v1'))
                title = spec.get('name')
                if (
                    not isinstance(name, str)
                    or name == JOINT_CTA_STRATEGY
                    or not STRATEGY_ID_RE.fullmatch(name)
                    or not STRATEGY_ID_RE.fullmatch(version)
                    or not isinstance(title, str)
                    or not re.fullmatch(r'[^\x00-\x1f\x7f]{1,80}', title)
                ):
                    continue
                folders[name] = None if name in folders else path.parent
            except (KeyError, ValueError, TypeError, OSError, RuntimeError):
                continue
    return {key: folder for key, folder in folders.items() if folder is not None}


def normalize_slippage(raw) -> dict:
    if raw is None:
        return dict(value=0, unit='ticks')
    if not isinstance(raw, dict) or set(raw) - {'value', 'unit'}:
        raise ValueError('滑点配置格式无效')
    value = raw.get('value', 0)
    unit = raw.get('unit', 'ticks')
    if type(value) is not int or not 0 <= value <= 2147483647 or unit not in ('ticks', 'bps'):
        raise ValueError('滑点数值或单位无效')
    return dict(value=value, unit=unit)


@dataclass(frozen=True)
class GroupSpec:
    group_id: str
    uid: str
    name: str
    revision: str
    strategy_id: str
    strategy_version: str
    folder: Path
    members: list[dict]
    schedule: dict


class StrategyManifest:
    """同时支持 schema_version 1 与 schema_version 2 的统一策略清单。"""

    def __init__(self, folder: str | Path, expected_id: str | None = None, mode: str = 'online'):
        if mode not in ('online', 'backtest'):
            raise ValueError(f'未知运行模式: {mode}')
        self.folder = Path(folder).resolve()
        self.mode = mode
        raw_path = self.folder / 'strategy.json'
        if not raw_path.is_file() or raw_path.resolve() != raw_path:
            raise ValueError(f'未找到有效的策略清单: {raw_path}')
        self.data = json.loads(raw_path.read_bytes())
        spec = self.data
        schema = spec.get('schema_version')
        if schema not in (1, 2):
            raise ValueError('策略清单 schema_version 仅支持 1 或 2')
        self.id = spec.get('id')
        if not isinstance(self.id, str) or not STRATEGY_ID_RE.fullmatch(self.id):
            raise ValueError('策略清单 ID 无效')
        if expected_id is not None and self.id != expected_id:
            raise ValueError('策略清单身份或版本错误')
        self.engine = spec.get('engine')
        if self.engine not in ('cta', 'hft'):
            raise ValueError('策略清单 engine 仅支持 cta 或 hft')
        self.name = spec.get('name')
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError('策略清单缺少名称')
        self.version = str(spec.get('version', 'v1'))
        self.fixed_instruments = bool(spec.get('fixed_instruments', False))
        self.benchmarks = list(spec.get('benchmarks', []))
        self.runtime = 'python'

        if schema == 2:
            self._init_v2(spec)
        else:
            self._init_v1(spec)

        # 验证默认参数可完整通过自身校验
        self.resolve_settings()

    def _validate_entry_script(self, entry_name: str) -> Path:
        candidate = Path(entry_name)
        if (
            candidate.is_absolute()
            or entry_name.startswith('-')
            or candidate.suffix != '.py'
            or '..' in candidate.parts
            or not (self.folder / candidate).resolve().is_relative_to(self.folder)
            or not (self.folder / candidate).is_file()
        ):
            raise ValueError('清单中的 Python 入口无效')
        return candidate

    def _validate_entrypoint(self, entrypoint: str) -> tuple[str, str]:
        match = ENTRYPOINT_RE.fullmatch(entrypoint)
        if not match:
            raise ValueError(f'无效的策略入口声明: {entrypoint}')
        module_name, attr_name = match.group(1), match.group(2)
        rel_py = Path(*module_name.split('.')).with_suffix('.py')
        target_file = (self.folder / rel_py).resolve()
        if not target_file.is_relative_to(self.folder) or not target_file.is_file():
            raise ValueError(f'策略入口模块不存在或越界: {entrypoint}')
        return module_name, attr_name

    def _init_v2(self, spec: dict) -> None:
        market_all = spec.get('market_data')
        if not isinstance(market_all, dict) or self.mode not in market_all:
            raise ValueError('该策略未提供此运行模式')
        section_market = market_all[self.mode]
        if not isinstance(section_market, dict):
            raise ValueError('清单 market_data 配置无效')
        self.market_data = dict(section_market)

        runtime = spec.get('runtime', 'python')
        if not isinstance(runtime, str) or runtime not in VALID_RUNTIMES:
            raise ValueError(f'策略清单 runtime 仅支持 python 或 wtgo，收到: {runtime!r}')
        self.runtime = runtime

        raw_ep = spec.get('entrypoint')
        if isinstance(raw_ep, dict):
            entrypoint = raw_ep.get(self.mode)
        else:
            entrypoint = raw_ep
        if self.runtime == 'wtgo':
            if not isinstance(entrypoint, str) or not WTGO_ENTRYPOINT_RE.fullmatch(entrypoint.strip()):
                raise ValueError(f'wtgo 策略清单须声明有效的注册名 entrypoint: {entrypoint!r}')
            self.entrypoint = entrypoint.strip()
            self.entrypoint_module = None
            self.entrypoint_attr = None
            self.entry = Path('strategies.host')
            self.uses_host_module = True
        else:
            if not isinstance(entrypoint, str):
                raise ValueError('V2 策略清单须声明 entrypoint ("module:ClassOrFactory" 或按模式映射对象)')
            self.entrypoint_module, self.entrypoint_attr = self._validate_entrypoint(entrypoint)
            self.entrypoint = entrypoint

            default_script = 'runBT.py' if self.mode == 'backtest' else 'run.py'
            custom_entry = section_market.get('entry')
            if isinstance(custom_entry, str):
                self.entry = self._validate_entry_script(custom_entry)
                self.uses_host_module = False
            else:
                script_candidate = self.folder / default_script
                if script_candidate.is_file():
                    self.entry = self._validate_entry_script(default_script)
                    self.uses_host_module = False
                else:
                    self.entry = Path('strategies.host')
                    self.uses_host_module = True

        self.instruments = list(section_market.get('instruments', spec.get('instruments', [])))
        if not self.instruments:
            raise ValueError('策略清单缺少默认交易标的 instruments')

        if self.mode == 'backtest':
            start_s, end_s = section_market.get('start'), section_market.get('end')
            if not isinstance(start_s, str) or not isinstance(end_s, str):
                raise ValueError('V2 清单回测模式须在 market_data.backtest 中提供 start 与 end')
            if date.fromisoformat(end_s) < date.fromisoformat(start_s):
                raise ValueError('清单回测日期无效')
            self.start, self.end = start_s, end_s
        else:
            self.start = self.end = None

        execution = spec.get('execution') or {}
        if not isinstance(execution, dict):
            raise ValueError('清单 execution 字段须为对象')
        self.multi_instance = bool(execution.get('multi_instance', False))
        self.read_only = bool(execution.get('read_only', False) or execution.get('allow_execution') is False)
        self.position_policy = execution.get('position_policy', 'strict')
        if self.position_policy not in ('strict', 'paper_allocation', 'allocation', 'diff'):
            raise ValueError(f'不支持的 position_policy: {self.position_policy}')
        self.required_capabilities = tuple(execution.get('required_capabilities', ()))
        self.constraints = list(spec.get('constraints', ()))
        self._parse_fields(spec.get('parameters', {}))

    def _init_v1(self, spec: dict) -> None:
        if spec.get('runtime', 'python') != 'python':
            raise ValueError('V1 策略清单仅支持 python 运行时，wtgo 须使用 schema_version 2')
        if self.mode not in spec or not isinstance(spec[self.mode], dict):
            raise ValueError('该策略未提供此运行模式')
        section = spec[self.mode]
        default_script = 'runBT.py' if self.mode == 'backtest' else 'run.py'
        self.entry = self._validate_entry_script(section.get('entry', default_script))

        if isinstance(spec.get('entrypoint'), str):
            self.entrypoint_module, self.entrypoint_attr = self._validate_entrypoint(spec['entrypoint'])
            self.entrypoint = spec['entrypoint']
        elif (self.folder / 'strategy.py').is_file():
            self.entrypoint_module = 'strategy'
            self.entrypoint_attr = 'create_strategy'
            self.entrypoint = f'{self.entrypoint_module}:{self.entrypoint_attr}'
        else:
            self.entrypoint_module = self.entrypoint_attr = self.entrypoint = None

        self.instruments = list(section.get('instruments', spec.get('instruments', [])))
        self.market_data = dict(section.get('market_data') or {})
        if self.mode == 'backtest':
            if date.fromisoformat(section['end']) < date.fromisoformat(section['start']):
                raise ValueError('清单回测日期无效')
            self.start, self.end = section['start'], section['end']
        else:
            self.start = self.end = None

        self.multi_instance = bool(section.get('multi_instance', False))
        self.read_only = bool(section.get('read_only', False) or self.id == 'etf_signal_lab')
        self.position_policy = section.get('position_policy', 'strict')
        self.required_capabilities = tuple(section.get('required_capabilities', ()))

        merged_params = dict(spec.get('parameters', {}))
        if self.mode == 'online' and self.id == 'dual_thrust_etf' and 'initial_cash' in section:
            merged_params['initial_cash'] = dict(section['initial_cash'], modes=['online'])
        self._parse_fields(merged_params)

        constraints = list(spec.get('constraints', ()))
        if not constraints:
            if self.id == 'dual_thrust_etf' and 'barCnt' in self.fields and 'days' in self.fields:
                constraints.append(
                    dict(rule='gte', left='barCnt', right='days', message='每次读取 K 线数须覆盖突破计算窗口')
                )
        self.constraints = constraints

    def _parse_fields(self, raw_params: dict) -> None:
        if not isinstance(raw_params, dict):
            raise ValueError('策略清单 parameters 须为对象')
        self.fields: dict[str, dict] = {}
        self.other_mode_fields: set[str] = set()
        for name, field in raw_params.items():
            if not isinstance(field, dict) or 'default' not in field:
                raise ValueError(f'参数 {name} 定义无效')
            modes = field.get('modes')
            if modes is not None:
                if not isinstance(modes, list) or not all(m in ('online', 'backtest') for m in modes):
                    raise ValueError(f'参数 {name} 的 modes 声明无效')
                if self.mode not in modes:
                    self.other_mode_fields.add(name)
                    continue
            default = field['default']
            kind = field.get('type', field_type(default))
            if kind not in ('integer', 'number', 'boolean', 'string'):
                raise ValueError(f'{name} 需要声明有效类型')
            normalized = dict(field, type=kind)
            options = normalized.get('options')
            if options is not None:
                if not isinstance(options, list) or not options or not all(matches_type(kind, opt) for opt in options):
                    raise ValueError(f'{name} 的 options 枚举无效')
            self.fields[name] = normalized

    def describe(self) -> dict:
        public: dict = {}
        if self.mode == 'backtest':
            if self.start is not None:
                public['start'] = self.start
            if self.end is not None:
                public['end'] = self.end
            m_mode = self.market_data.get('mode')
            if m_mode in ('sample_csv', 'wt_local'):
                public['market_data'] = {'mode': m_mode}
        return dict(
            id=self.id,
            name=self.name,
            engine=self.engine,
            **({'runtime': self.runtime} if self.runtime != 'python' else {}),
            **({'multi_instance': True} if self.mode == 'online' and self.multi_instance else {}),
            **({'read_only': True} if self.mode == 'online' and self.read_only else {}),
            entry=self.entry.as_posix(),
            **({'entrypoint': self.entrypoint} if self.entrypoint else {}),
            position_policy=self.position_policy,
            instruments=list(self.instruments),
            fixed_instruments=self.fixed_instruments,
            benchmarks=list(self.benchmarks),
            parameters={k: dict(v) for k, v in self.fields.items()},
            **public,
        )

    def _normalize_override_input(self, overrides) -> tuple[list[str] | None, list[str] | None, dict, dict]:
        if overrides is None:
            return None, None, {}, {}
        if hasattr(overrides, 'model_dump'):
            data = overrides.model_dump(exclude_none=False)
        elif isinstance(overrides, dict):
            data = dict(overrides)
        else:
            raise ValueError('参数覆盖格式无效，须为 JSON 对象')

        if not data:
            return None, None, {}, {}

        # 判断是结构化覆盖还是扁平参数简写
        is_structured = 'parameters' in data or (
            bool(set(data) & {'instruments', 'benchmarks', 'slippage', 'inventory', 'members', 'launch_target'})
            and not (set(data) - ENVELOPE_KEYS)
        )
        if is_structured:
            unknown_top = set(data) - ENVELOPE_KEYS
            if unknown_top:
                raise ValueError(f'包含未定义顶层配置字段: {sorted(unknown_top)}')
            raw_params = data.get('parameters')
            if raw_params is None:
                raw_params = {}
            elif not isinstance(raw_params, dict):
                raise ValueError('parameters 字段须为对象')
            extras = {
                key: data[key]
                for key in (
                    'slippage',
                    'inventory',
                    'inventory_baseline',
                    'inventory_quantities',
                    'members',
                    'instance_name',
                    'group_id',
                    'portfolio_id',
                    'portfolio_name',
                    'portfolio_uid',
                    'group_revision',
                    'strategy_version',
                    'start',
                    'end',
                )
                if key in data and data[key] is not None
            }
            if 'instance_name' not in extras and isinstance(data.get('name'), str) and data['name']:
                extras['instance_name'] = data['name']
            return data.get('instruments'), data.get('benchmarks'), raw_params, extras

        return None, None, data, {}

    def _check_constraints(self, values: dict) -> None:
        for item in self.constraints:
            rule = item.get('rule')
            left = values.get(item.get('left'))
            right = item.get('value') if 'value' in item else values.get(item.get('right'))
            msg = item.get('message') or f'参数约束 {rule} 校验未通过'
            if left is None or right is None:
                continue
            ok = True
            if rule in ('gte', 'gte_const'):
                ok = left >= right
            elif rule in ('gt', 'gt_const'):
                ok = left > right
            elif rule in ('lte', 'lte_const'):
                ok = left <= right
            elif rule in ('lt', 'lt_const'):
                ok = left < right
            elif rule in ('eq', 'eq_const'):
                ok = left == right
            elif rule in ('ne', 'ne_const'):
                ok = left != right
            else:
                raise ValueError(f'不支持的参数约束规则: {rule}')
            if not ok:
                raise ValueError(msg)

    def _single_instrument(self):
        # 页面校验参数时只读入口签名，不导入或执行策略代码。
        import ast
        if self.entrypoint_module:
            path = self.folder / Path(*self.entrypoint_module.split('.')).with_suffix('.py')
            for node in ast.parse(path.read_bytes()).body:
                if getattr(node, 'name', None) != self.entrypoint_attr:
                    continue
                if isinstance(node, ast.ClassDef):
                    node = next((n for n in node.body if getattr(n, 'name', None) == '__init__'), None)
                if isinstance(node, ast.FunctionDef):
                    args = {p.arg for p in [*node.args.args, *node.args.kwonlyargs]}
                    return 'code' in args or ('instruments' not in args and len(self.instruments) == 1)
        return len(self.instruments) == 1

    def resolve_members(self, raw_members, strategy_root, primary_name=None):
        manifests = {self.id: self}
        seen = {primary_name or self.id}
        resolved = []
        discovered = None
        for idx, item in enumerate(raw_members):
            if not isinstance(item, dict) or 'members' in item or 'inventory' in item:
                raise ValueError('策略组成员配置须为独立对象')
            key = item.get('strategy')
            if key is None:
                key = self.id
            if not isinstance(key, str) or not STRATEGY_ID_RE.fullmatch(key):
                raise ValueError('策略组成员策略编号无效')
            if key not in manifests:
                if discovered is None:
                    if strategy_root is None:
                        builtins = Path(__file__).resolve().parents[1]
                        strategy_root = builtins if self.folder.is_relative_to(builtins) else self.folder.parent
                    discovered = discover_strategies(strategy_root)
                if key not in discovered:
                    raise ValueError(f'未找到成员策略 {key}')
                manifests[key] = StrategyManifest(discovered[key], key, self.mode)
            elif not manifests[key].multi_instance:
                raise ValueError(f'策略 {key} 不支持多实例策略组运行')
            child = manifests[key]
            if self.engine != 'cta' or child.engine != self.engine:
                raise ValueError('多成员策略组仅支持 CTA')
            if child.runtime != self.runtime:
                raise ValueError('同一策略组暂不支持混编 Python 与 Go (wtgo) 策略')
            for field in ('version', 'strategy_version'):
                if item.get(field) is not None and item[field] != child.version:
                    raise ValueError(f'成员策略 {key} 版本不一致')
            name = item.get('instance_name', item.get('name', f'{key}_{idx + 1}'))
            if not isinstance(name, str):
                raise ValueError('策略组成员名称须为字符串')
            name = name.strip()
            if not GROUP_ID_RE.fullmatch(name) or name in seen:
                raise ValueError(f'策略组成员名称无效或重复: {name}')
            seen.add(name)
            spec = {k: v for k, v in item.items() if k not in ('name', 'instance_name', 'strategy', 'version', 'strategy_version')}
            values = child.resolve_settings(spec)
            resolved.append(dict(values, instance_name=name, strategy_version=child.version))
        self.member_manifests = manifests
        return resolved

    def resolve_settings(self, overrides=None, *, strategy_root=None) -> dict:
        req_instruments, req_benchmarks, req_params, extras = self._normalize_override_input(overrides)
        self.member_manifests = {self.id: self}
        if isinstance(overrides, dict) and ('parameters' in overrides or 'members' in overrides):
            if overrides.get('strategy', self.id) != self.id or any(
                overrides.get(key) not in (None, self.version) for key in ('version', 'strategy_version')
            ):
                raise ValueError('策略身份或版本与清单不一致')
        if any(value is not None and not isinstance(value, list) for value in (req_instruments, req_benchmarks)):
            raise ValueError('交易标的与基准须为列表')
        instruments = list(self.instruments) if req_instruments is None else list(req_instruments)
        benchmarks = list(self.benchmarks) if req_benchmarks is None else list(req_benchmarks)

        if self.fixed_instruments and instruments != self.instruments:
            raise ValueError('该策略交易标的固定，不允许覆盖')
        if not instruments or not all(
            isinstance(code, str) and code and code.strip() == code for code in [*instruments, *benchmarks]
        ) or len(set(instruments)) != len(instruments):
            raise ValueError('交易标的须非空且不重复，代码不能为空')
        if not self.fixed_instruments and len(instruments) != 1 and self._single_instrument():
            raise ValueError('交易标的数量与清单不符或代码为空')

        req_params = {k: v for k, v in req_params.items() if k not in self.other_mode_fields}
        if 'allocation_cash' in req_params and 'allocation_cash' not in self.fields and 'initial_cash' in self.fields:
            req_params['initial_cash'] = req_params.pop('allocation_cash')
        elif 'initial_cash' in req_params and 'initial_cash' not in self.fields and 'allocation_cash' in self.fields:
            req_params['allocation_cash'] = req_params.pop('initial_cash')

        extra_params = set(req_params) - set(self.fields)
        if extra_params:
            raise ValueError('提交了清单以外的策略参数')

        values: dict = {}
        for name, field in self.fields.items():
            if name in req_params and req_params[name] is not None:
                value = req_params[name]
            elif name in req_params and req_params[name] is None and field['default'] is not None:
                value = field['default']
            else:
                value = req_params.get(name, field['default'])
            if not matches_type(field['type'], value) and not (value is None and field['default'] is None):
                raise ValueError(f'{name} 类型错误')
            if field.get('editable') is False and value != field['default']:
                raise ValueError(f'{name} 固定为清单值')
            if value is not None:
                if 'min' in field and value < field['min']:
                    raise ValueError(f'{name} 超出范围')
                if 'max' in field and value > field['max']:
                    raise ValueError(f'{name} 超出范围')
                if 'options' in field and value not in field['options']:
                    raise ValueError(f'{name} 须为允许选项之一: {field["options"]}')
            values[name] = value

        self._check_constraints(values)

        result = dict(
            strategy=self.id,
            entry=self.entry.as_posix(),
            instruments=instruments,
            benchmarks=benchmarks,
            parameters=values,
        )
        if 'instance_name' in extras:
            result['instance_name'] = str(extras['instance_name'])
        if 'slippage' in extras:
            if self.engine != 'cta':
                raise ValueError('非 CTA 策略不支持 CTA 滑点')
            result['slippage'] = normalize_slippage(extras['slippage'])
        if 'members' in extras:
            raw_members = extras['members']
            if not isinstance(raw_members, list):
                raise ValueError('策略组成员列表无效')
            if raw_members:
                result['members'] = self.resolve_members(raw_members, strategy_root, result.get('instance_name'))
        if 'inventory' in extras:
            result['inventory'] = dict(extras['inventory'], instruments=group_instruments(result))
        elif extras.get('inventory_quantities') or extras.get('inventory_baseline'):
            result['inventory'] = dict(
                instruments=group_instruments(result),
                baseline=extras.get('inventory_baseline'),
                quantities=extras.get('inventory_quantities') or {},
            )
        for meta_key in ('group_id', 'portfolio_id', 'portfolio_name', 'portfolio_uid', 'group_revision', 'strategy_version', 'start', 'end'):
            if meta_key in extras:
                result[meta_key] = str(extras[meta_key])
        return result


def group_instruments(settings):
    return list(dict.fromkeys(code for row in [settings, *settings.get('members', [])]
                              for code in row['instruments']))


def load_params_argument(raw: str | Path | None) -> dict | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.startswith('{'):
        parsed = json.loads(text)
    else:
        path = Path(text).expanduser().resolve(strict=True)
        parsed = json.loads(path.read_bytes())
    if not isinstance(parsed, dict):
        raise ValueError('--params 内容须为 JSON 对象')
    return parsed


def find_groups_file(state_root: str | Path) -> Path:
    root = Path(state_root).resolve()
    web_ctrl = root / '.web-control/groups.json'
    top_level = root / 'groups.json'
    if web_ctrl.is_file() and top_level.is_file():
        if read_json(web_ctrl) != read_json(top_level):
            raise ValueError('发现两份内容不一致的 groups.json，请核对 state_root 配置')
        return web_ctrl
    if web_ctrl.is_file():
        return web_ctrl
    if top_level.is_file():
        return top_level
    raise FileNotFoundError(f'未在 {root} 下找到策略组定义文件 groups.json')


def resolve_saved_group(
    state_root: str | Path,
    strategy_root: str | Path,
    group_id: str,
) -> tuple[StrategyManifest, GroupSpec, dict]:
    """解析观衡已保存的策略组定义，确保 CLI 与观衡使用完全一致的 group_uid 与成员列表。"""
    if not GROUP_ID_RE.fullmatch(group_id):
        raise ValueError(f'无效的策略组编号: {group_id}')
    groups_path = find_groups_file(state_root)
    rows = read_json(groups_path)
    if not isinstance(rows, dict) or group_id not in rows:
        raise LookupError(f'未登记策略组: {group_id}')
    row = rows[group_id]
    if not isinstance(row, dict):
        raise ValueError(f'策略组 {group_id} 记录损坏')
    uid = row.get('uid')
    strategy_id = row.get('strategy_id')
    saved_version = row.get('strategy_version')
    definition = row.get('definition')
    if (
        not isinstance(uid, str)
        or not re.fullmatch(r'[0-9a-f]{32}', uid)
        or not isinstance(strategy_id, str)
        or not isinstance(definition, dict)
    ):
        raise ValueError(f'策略组 {group_id} 元数据不完整')
    discovered = discover_strategies(strategy_root)
    if strategy_id not in discovered:
        raise LookupError(f'策略组 {group_id} 绑定的策略 {strategy_id} 不存在')
    manifest = StrategyManifest(discovered[strategy_id], strategy_id, 'online')
    if saved_version and manifest.version != saved_version:
        raise ValueError(f'策略组 {group_id} 登记版本 {saved_version} 与当前策略版本 {manifest.version} 不一致')

    raw_members = definition.get('members') or []
    if not isinstance(raw_members, list) or any(not isinstance(item, dict) for item in raw_members):
        raise ValueError('策略组成员列表无效')

    saved_primary = row.get('primary_settings') if isinstance(row.get('primary_settings'), dict) else {}
    primary_overrides = {
        k: definition.get(k, saved_primary.get(k))
        for k in ('instruments', 'benchmarks', 'parameters')
        if k in definition or k in saved_primary
    }
    if raw_members and (raw_members[0].get('strategy') or strategy_id) == strategy_id and (
        raw_members[0].get('name') == strategy_id
        or raw_members[0].get('instance_name') == strategy_id
    ):
        first = raw_members[0]
        if any(first.get(key) not in (None, manifest.version) for key in ('version', 'strategy_version')):
            raise ValueError('主成员版本与策略清单不一致')
        first_name = str(first.get('name') or first.get('instance_name') or strategy_id).strip()
        if not first_name or not GROUP_ID_RE.match(first_name):
            raise ValueError(f'策略组 {group_id} 成员名称不合法: {first_name}')
        base_settings = manifest.resolve_settings({
            'instruments': first.get('instruments', primary_overrides.get('instruments')),
            'benchmarks': first.get('benchmarks', primary_overrides.get('benchmarks')),
            'parameters': first.get('parameters', primary_overrides.get('parameters') or {}),
            'instance_name': first_name,
        })
        remaining = raw_members[1:]
    else:
        base_settings = manifest.resolve_settings(primary_overrides)
        remaining = raw_members

    if remaining:
        if any(not (item.get('name') or item.get('instance_name')) for item in remaining):
            raise ValueError('策略组成员名称不能为空')
        base_settings['members'] = manifest.resolve_members(remaining, strategy_root)

    base_settings.update(
        strategy_version=manifest.version,
        portfolio_id=group_id,
        portfolio_name=definition.get('name') or group_id,
        portfolio_uid=uid,
        group_revision=row.get('revision', ''),
    )
    schedule = {
        k: definition.get(k)
        for k in ('start', 'stop', 'guard', 'weekdays')
        if k in definition
    }
    spec = GroupSpec(
        group_id=group_id,
        uid=uid,
        name=str(definition.get('name') or group_id),
        revision=str(row.get('revision') or ''),
        strategy_id=strategy_id,
        strategy_version=manifest.version,
        folder=manifest.folder,
        members=[base_settings, *base_settings.get('members', [])],
        schedule=schedule,
    )
    return manifest, spec, base_settings


def load_entrypoint_object(manifest: StrategyManifest):
    if not manifest.entrypoint_module or not manifest.entrypoint_attr:
        raise ValueError(f'策略 {manifest.id} 未配置可加载的 Python entrypoint')
    rel_py = Path(*manifest.entrypoint_module.split('.')).with_suffix('.py')
    module_path = (manifest.folder / rel_py).resolve(strict=True)
    unique_mod = f'_gh_strategy_{manifest.id}_{manifest.entrypoint_module.replace(".", "_")}'
    folder_str = str(manifest.folder)
    added = False
    if folder_str not in sys.path:
        sys.path.insert(0, folder_str)
        added = True
    try:
        spec = importlib.util.spec_from_file_location(unique_mod, module_path)
        if spec is None or spec.loader is None:
            raise ImportError(f'无法加载策略模块: {module_path}')
        module = importlib.util.module_from_spec(spec)
        sys.modules[unique_mod] = module
        spec.loader.exec_module(module)
        if not hasattr(module, manifest.entrypoint_attr):
            raise AttributeError(f'模块 {module_path} 未定义 {manifest.entrypoint_attr}')
        return getattr(module, manifest.entrypoint_attr)
    finally:
        if added and sys.path and sys.path[0] == folder_str:
            sys.path.pop(0)


HOST_ONLY_PARAMS = frozenset({'initial_cash', 'allocation_cash'})


def instantiate_user_strategy(
    manifest: StrategyManifest,
    member_settings: dict,
    *,
    lot: int = 100,
    extra_kwargs: dict | None = None,
):
    """按策略类构造函数或工厂函数签名零侵入实例化用户原生 wtpy 策略。"""
    if manifest.runtime == 'wtgo':
        raise ValueError(f'wtgo 策略 {manifest.id} 由原生 Go 宿主进程执行，不支持在 Python 进程内实例化')
    target = load_entrypoint_object(manifest)
    instance_name = member_settings.get('instance_name') or manifest.id
    instruments = list(member_settings['instruments'])
    params = dict(member_settings.get('parameters') or {})
    extra = dict(extra_kwargs or {})

    if inspect.isclass(target) or {'code', 'instruments'} & inspect.signature(target).parameters.keys():
        sig = inspect.signature(target.__init__ if inspect.isclass(target) else target)
        param_map = sig.parameters
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in param_map.values())
        call_kwargs: dict = {}

        if 'name' in param_map:
            call_kwargs['name'] = instance_name
        if 'code' in param_map:
            if len(instruments) != 1:
                raise ValueError(f'策略 {manifest.id} 接收单标的 code，实际传入 {len(instruments)} 个标的')
            call_kwargs['code'] = instruments[0]
        elif 'instruments' in param_map:
            call_kwargs['instruments'] = instruments

        is_spot = (
            len(instruments) == 1
            and len(instruments[0].split('.')) >= 2
            and instruments[0].split('.')[1] in ('STK', 'ETF')
        )
        if 'lot' in param_map:
            call_kwargs['lot'] = lot
        if 'stock_lot' in param_map and 'stock_lot' not in extra:
            call_kwargs['stock_lot'] = lot if is_spot else None

        for k, v in extra.items():
            if k in param_map or accepts_kwargs:
                call_kwargs[k] = v

        for k, v in params.items():
            if k in HOST_ONLY_PARAMS and k not in param_map:
                continue
            if k in param_map or accepts_kwargs:
                call_kwargs[k] = v

        return target(**call_kwargs)

    # 兼容工厂函数 create_strategy(settings, *, lot=...)
    sig = inspect.signature(target)
    param_map = sig.parameters
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in param_map.values())
    factory_kwargs: dict = {}
    is_spot = (
        len(instruments) == 1
        and len(instruments[0].split('.')) >= 2
        and instruments[0].split('.')[1] in ('STK', 'ETF')
    )
    if 'lot' in param_map or accepts_kwargs:
        factory_kwargs['lot'] = lot
    if 'stock_lot' in param_map and 'stock_lot' not in extra:
        factory_kwargs['stock_lot'] = lot if is_spot else None
    for k, v in extra.items():
        if k in param_map or accepts_kwargs:
            factory_kwargs[k] = v
    positional_params = [
        p for p in param_map.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if positional_params:
        return target(member_settings, **factory_kwargs)
    return target(**factory_kwargs)
