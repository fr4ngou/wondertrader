"""唯一保留共振1.2.2纯策略；实际状态与执行归原生宿主。"""
from .role_profile import ALGORITHM_ID, ROLE_SYMBOLS
from .diagnostics import (describe_evaluation, summarize_diagnostics, contextualize_diagnostics,
                          validate_diagnostics, failure_diagnostics)
from .latest import (
    AnalysisBar, AnalysisWindow, CurrentHistoryView, CycleExit, PositionCycle,
    RetainedConfig, RetainedInput, RetainedResult, RetainedValidationError,
    STRATEGY_ID, STRATEGY_VERSION, SYMBOLS, evaluate_current_view,
    evaluate_historical_model, RetainedHistoricalModel, validate_retained_configuration,
)

__all__ = ['ALGORITHM_ID', 'ROLE_SYMBOLS', 'AnalysisBar', 'AnalysisWindow', 'CurrentHistoryView', 'CycleExit', 'PositionCycle',
    'RetainedConfig', 'RetainedInput', 'RetainedResult', 'RetainedValidationError',
    'STRATEGY_ID', 'STRATEGY_VERSION', 'SYMBOLS', 'evaluate_current_view',
    'evaluate_historical_model', 'RetainedHistoricalModel', 'validate_retained_configuration',
    'describe_evaluation', 'summarize_diagnostics', 'contextualize_diagnostics',
    'validate_diagnostics', 'failure_diagnostics']

from .current_auxiliary import CurrentAuxiliaryValue, CurrentAuxiliaryView, build_current_auxiliary
__all__ += ['CurrentAuxiliaryValue', 'CurrentAuxiliaryView', 'build_current_auxiliary']
