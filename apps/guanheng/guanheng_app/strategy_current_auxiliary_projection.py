"""只读投影纯核已经记录的当前消费；不求值信号或替换历史覆盖。"""
from datetime import date, datetime
import logging
from math import isfinite


def project_current_auxiliary(result, symbols):
    """可选附加信息独立准入，错误只降级本投影。"""
    if result is None or result.get('current_auxiliary') is None:
        return None, 'absent', 'not_calculated' if result is None else 'not_recorded'
    try:
        from guanheng_strategy_v1.current_auxiliary import FIELDS
        from guanheng_strategy_v1.diagnostics import BRANCH_FIELDS
        from guanheng_strategy_v1.role_profile import ROLE_SYMBOLS

        value = result['current_auxiliary']
        decision = datetime.fromisoformat(result['decision_cutoff'])
        basis = date.fromisoformat(value['market_basis_date'])
        if (value.get('schema') != 'guanheng.current-auxiliary-view.v1'
                or decision.utcoffset() is None or datetime.fromisoformat(value['decision_at']) != decision
                or value['market_basis_date'] != value['basis_date'] or value['historical_rows_unchanged'] is not True):
            raise ValueError('辅助事实的交易日或决策时点无效')
        available = {symbol: {} for symbol in symbols}
        columns = ('symbol', 'field', 'value', 'statistic_date', 'known_by', 'source_dates', 'sources')
        for item in value['values']:
            symbol, field, number = item['symbol'], item['field'], item['value']
            if (field not in FIELDS or field in available[symbol] or type(number) not in (int, float)
                    or not isfinite(number) or field != 'shares_delta_yi' and not 0 <= number <= 100
                    or date.fromisoformat(item['statistic_date']) > basis
                    or datetime.fromisoformat(item['known_by']) > decision):
                raise ValueError('辅助事实的字段、数值或可知时点无效')
            available[symbol][field] = {column: item[column] for column in columns}
        required = {symbol: list(dict.fromkeys(field for fields in BRANCH_FIELDS[role].values()
                                              for field in fields)) for role, symbol in ROLE_SYMBOLS.items()}
        maps = {}
        for name in ('consumed_fields', 'historical_effective_fields'):
            maps[name] = {symbol: {} for symbol in symbols}
            for symbol in symbols:
                for field, item in value[name].get(symbol, {}).items():
                    original = available[symbol][field]
                    if (type(item['value']) not in (int, float)
                            or any(item[column] != original[column] for column in columns)):
                        raise ValueError('辅助事实消费记录与发布值不一致')
                    maps[name][symbol][field] = original
        for symbol in symbols:
            # 仅核发布结果中两类字段的归属/分区，与原角色声明一致；不重算生效日。
            expected = set(required[symbol]) & set(available[symbol]) - set(maps['historical_effective_fields'][symbol])
            if set(maps['consumed_fields'][symbol]) != expected:
                raise ValueError('辅助字段消费记录与当前策略角色不一致')
        return dict(
            schema='guanheng.current-auxiliary-consumption.v1',  # App公开当前消费投影版本。
            decision_at=value['decision_at'],  # 纯核真实决策截止，区别于页面读取时间。
            market_basis_date=value['market_basis_date'],  # 本次真实闭合行情基准日。
            data_revision=value['data_revision'],  # 原当前视图稳定数据摘要。
            derivation_version=value['derivation_version'],  # 原唯一派生身份，读取层不改公式。
            historical_rows_unchanged=True,  # 发布者声明的历史行保持事实，历史诊断仍独立。
            required_fields=required,  # 从V1原角色声明取得的必需辅助字段；无辅助依赖的角色为空。
            available_fields=available,  # 原可用派生值及其统计日、知晓时刻、依赖来源。
            consumed_fields=maps['consumed_fields'],  # 纯核本次实际消费原值，不能以可用值补齐。
            historical_effective_fields=maps['historical_effective_fields'],  # 已在历史生效的原字段分区。
        ), 'available', None
    except Exception as error:
        try:
            logging.getLogger(__name__).warning('strategy_current_auxiliary_unavailable error_type=%s', type(error).__name__)
        except Exception:
            pass  # 附加日志错误不改变核心读取。
        return None, 'unavailable', 'invalid_current_auxiliary'
