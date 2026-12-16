"""把共振目标权重交给数量规划器，由本次 WT 回放提供持仓和价格。"""
from dataclasses import dataclass, fields, replace
from datetime import datetime
from zoneinfo import ZoneInfo

from guanheng_strategy_core.contracts import EvaluationBudget
from guanheng_strategy_native import EconomicTarget, QuantityPolicy, Weight, Limits, advance
from guanheng_strategy_v1 import (
    STRATEGY_ID, STRATEGY_VERSION, ALGORITHM_ID,
    RetainedHistoricalModel, RetainedInput, RetainedResult,
    evaluate_historical_model,
)


@dataclass(frozen=True, slots=True)
class RetainedDecision:
    result: RetainedResult
    target: EconomicTarget


def evaluate_retained(request: RetainedInput, policy: QuantityPolicy, *,
                      historical_model: RetainedHistoricalModel,
                      previous_target: EconomicTarget | None = None,
                      budget=EvaluationBudget()) -> RetainedDecision:
    """一次调用唯一纯核，再将封闭结果完整交原NSQ；此层不算份数或撮合。"""
    if type(policy) is not QuantityPolicy:
        raise ValueError('需要原NSQ明确的策略理论资本policy')
    policy = QuantityPolicy(**{name: getattr(policy, name) for name in policy.__dataclass_fields__})
    result = evaluate_historical_model(request, historical_model, budget=budget)
    value = result.to_dict()
    return RetainedDecision(result, target_for_result(value, policy, previous_target=previous_target))


def target_for_result(value, policy, *, previous_target=None):
    """纯核结果的唯一经济目标投影；报告摘要复用同一投影核对状态。"""
    return _target_for_identity(value, policy, (STRATEGY_ID, STRATEGY_VERSION, ALGORITHM_ID), previous_target)


def _target_for_identity(value, policy, identity, previous_target):
    """实时与归档复用原经济目标投影；身份由各自准入边界明确提供。"""
    if type(policy) is not QuantityPolicy:
        raise ValueError('需要原NSQ明确的策略理论资本policy')
    if (value['strategy_id'], value['strategy_version']) != identity[:2]:
        raise ValueError('策略目标与本次角色版本不匹配')
    target = EconomicTarget(value['strategy_id'], identity[2],
        value['configuration_sha256'], policy.policy_id, value['source_allocation_date'],
        tuple(sorted(value['targets'])),
        tuple(Weight(symbol, repr(float(weight))) for symbol, weight in sorted(value['targets'].items())))
    if previous_target is not None:
        if type(previous_target) is not EconomicTarget:
            raise ValueError('上一经济目标须来自原NSQ状态')
        previous_target = EconomicTarget(**{f.name: getattr(previous_target, f.name) for f in fields(EconomicTarget)})
        stable = ('strategy_id', 'algorithm_id', 'config_id', 'execution_policy_id', 'universe', 'weights')
        if all(getattr(target, k) == getattr(previous_target, k) for k in stable):
            target = replace(target, allocation_date=previous_target.allocation_date)
        elif (previous_target.allocation_date is not None
                and (target.allocation_date is None or target.allocation_date <= previous_target.allocation_date)):
            day = datetime.fromisoformat(value['decision_cutoff'].replace('Z', '+00:00')).astimezone(ZoneInfo('Asia/Shanghai')).date()
            target = replace(target, allocation_date=day.isoformat())
    return target


def advance_retained(target, policy, observation, basis, state, *, basis_for_target):
    """费用预留按本次目标计算，既有待成交目标由数量规划器核对。"""
    current_basis = basis_for_target(target, basis, observation)
    return advance(target, policy, observation, current_basis, state, limits=Limits())
