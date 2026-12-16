"""读取随工程发布的示例清单，生成页面描述及本次启动的有效参数。"""
from datetime import date
import json
from math import isfinite
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RunOptions(BaseModel):
    model_config = ConfigDict(extra='forbid')
    instruments: list[str] | None = None  # 本次交易标的，两个示例各接受一项。
    benchmarks: list[str] | None = None  # 独立比较基准，可为空。
    parameters: dict[str, bool | int | float | str | None] = Field(default_factory=dict)  # 本次策略参数覆盖值。


class CtaSlippage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    value: int = Field(default=0, ge=0, le=2147483647, strict=True)  # 原生接口接受有符号整数。
    unit: Literal['ticks', 'bps'] = 'ticks'  # 跳或万分比。


def field_type(value):
    return {bool: 'boolean', int: 'integer', float: 'number', str: 'string'}.get(type(value))


def matches(kind, value):
    actual = field_type(value)
    if kind == 'number':
        return actual == 'integer' or (actual == 'number' and isfinite(value))
    return actual == kind and kind in ('integer', 'string', 'boolean')


class Manifest:
    def __init__(self, folder, expected_id, mode):
        self.folder = folder
        self.data = json.loads((folder/'strategy.json').read_bytes())
        spec = self.data
        if spec['schema_version'] != 1 or spec['id'] != expected_id or spec['engine'] not in ('cta', 'hft'):
            raise ValueError('策略清单身份或版本错误')
        if mode not in spec:
            raise ValueError('该策略未提供此运行模式')
        section = spec[mode]
        default = 'runBT.py' if mode == 'backtest' else 'run.py'
        entry = section.get('entry', default)
        candidate = Path(entry)
        if (candidate.is_absolute() or entry.startswith('-') or candidate.suffix != '.py' or '..' in candidate.parts
                or not (folder/candidate).resolve().is_relative_to(folder.resolve())
                or not (folder/candidate).is_file()):
            raise ValueError('清单中的 Python 入口无效')
        self.entry = candidate
        self.mode = mode
        self.instruments = section.get('instruments', spec['instruments'])
        if mode == 'backtest':
            if date.fromisoformat(section['end']) < date.fromisoformat(section['start']):
                raise ValueError('清单回测日期无效')
        self.fields = {}
        for name, field in spec['parameters'].items():
            default = field['default']
            kind = field.get('type', field_type(default))
            if kind not in ('integer', 'number', 'boolean', 'string'):
                raise ValueError(f'{name} 需要声明有效类型')
            self.fields[name] = dict(field, type=kind)
        if mode == "online" and expected_id == "dual_thrust_etf" and "initial_cash" in section:
            self.fields["initial_cash"] = section["initial_cash"]
        if mode == "online" and expected_id == "resonance_v1" and "use_allocation" in section:
            self.fields["use_allocation"] = section["use_allocation"]
        self.settings(RunOptions())

    def describe(self):
        section = self.data[self.mode]
        public = {key: section[key] for key in ('start', 'end') if key in section}
        market = section.get('market_data')
        if self.mode == 'backtest' and isinstance(market, dict) and market.get('mode') in (
                'sample_csv', 'wt_local'):
            public['market_data'] = {'mode': market['mode']}
        return dict(id=self.data['id'], name=self.data['name'], engine=self.data['engine'],
                    **({'multi_instance': True} if self.mode == 'online' and section.get('multi_instance') is True else {}),
                    entry=self.entry.as_posix(), instruments=self.instruments,
                    fixed_instruments=self.data.get('fixed_instruments', False),
                    benchmarks=self.data['benchmarks'], parameters=self.fields, **public)

    def settings(self, overrides):
        instruments = self.instruments if overrides.instruments is None else overrides.instruments
        benchmarks = self.data['benchmarks'] if overrides.benchmarks is None else overrides.benchmarks
        if self.data.get('fixed_instruments') and instruments != self.instruments:
            raise ValueError('该策略的八只 ETF 对应固定模型角色')
        if len(instruments) != len(self.instruments) or not all(isinstance(s, str) and s and s.strip() == s
                                            for s in [*instruments, *benchmarks]):
            raise ValueError('交易标的数量与清单不符或代码为空')
        if overrides.parameters.keys() - self.fields.keys():
            raise ValueError('提交了清单以外的策略参数')
        values = {}
        for name, field in self.fields.items():
            value = overrides.parameters.get(name, field['default'])
            if not matches(field['type'], value) and not (value is None and field['default'] is None):
                raise ValueError(f'{name} 类型错误')
            if field.get('editable') is False and value != field['default']:
                raise ValueError(f'{name} 固定为清单值')
            if value is not None and ('min' in field and value < field['min'] or 'max' in field and value > field['max']):
                raise ValueError(f'{name} 超出范围')
            values[name] = value
        if self.data['id'] == 'resonance_v1' and not (values['capital'] > values['fee_reserve'] >= 0 and 0 < values['budget_fraction'] <= .95):
            raise ValueError('策略资金须大于预留费用，预算比例须大于零且不超过 0.95')
        if self.data['id'] == 'dual_thrust_etf' and values['barCnt'] < values['days']:
            raise ValueError('每次读取 K 线数须覆盖突破计算窗口')
        return dict(strategy=self.data['id'], entry=self.entry.as_posix(), instruments=instruments,
                    benchmarks=benchmarks, parameters=values)
