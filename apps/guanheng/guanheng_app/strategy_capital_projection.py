"""策略资金的只读白名单；金额由WT运行侧发布，页面不推定账户分配。"""
from datetime import datetime, timezone
from fractions import Fraction
import re




def _amount(value):
    if not (type(value) is str and len(value) <= 128 and re.fullmatch(r'-?[0-9]+(?:\.[0-9]+)?', value)):
        raise ValueError('策略资金字段或金额关系无效')
    return Fraction(value)


def project_baseline(value):
    if value is None:
        return None
    if not (isinstance(value, dict) and value.get('schema') == 'guanheng.current-capital-baseline.v1'
            and value['historical_initial_capital_cny'] is None and _amount(value['total_cny']) > 0
            and type(value['source']) is str and 1 <= len(value['source']) <= 256):
        raise ValueError('策略资金字段或金额关系无效')
    stamp = datetime.fromisoformat(value['baseline_at'])
    if not (stamp.utcoffset() is not None and stamp <= datetime.now(timezone.utc)):
        raise ValueError('策略资金字段或金额关系无效')
    return {key: value[key] for key in ('schema', 'total_cny', 'source', 'baseline_at', 'historical_initial_capital_cny')}


def project_capital(value, origin, *, runtime_state='ready'):
    if value is None:
        return None
    fields = {'schema', 'currency', 'baseline', 'observed_at', 'native_pnl_cny', 'nav_cny', 'market_value_cny',
        'position_observed_at','market_value_source',
        'cash_balance_cny', 'spendable_cash_cny', 'account_observation_qualified', 'account_observed_at', 'account_valid_until',
        'account_available_cny', 'account_frozen_cash_cny', 'account_source_sha256',
        'cash_constraint_scope', 'historical_return_pct'}
    if not (isinstance(value, dict) and value.get('schema') == 'guanheng.strategy-capital-observation.v1'
            and value['currency'] == 'CNY' and project_baseline(value['baseline']) == origin
            # 首次加载可由当前QMT快照估值；后续沿CTA原报价，两个来源都由WT明确声明。
            and value['market_value_source'] in ('broker-position+raw-CTA-price', 'broker-position+raw-QMT-snapshot')
            and value['historical_return_pct'] is None and type(value['account_observation_qualified']) is bool
            and value['cash_constraint_scope'] == 'account-wide-conservative-limit'):
        raise ValueError('策略资金字段或金额关系无效')
    amounts = {k: _amount(value[k]) for k in ('native_pnl_cny','nav_cny','market_value_cny','cash_balance_cny')}
    if not (amounts['nav_cny'] == _amount(origin['total_cny'])+amounts['native_pnl_cny']
            and abs(amounts['cash_balance_cny']-(amounts['nav_cny']-amounts['market_value_cny'])) <= Fraction(1,100000000)
            and amounts['market_value_cny'] >= 0):
        raise ValueError('策略资金字段或金额关系无效')
    if 'cash_anchor' in value:
        # 券商现金差投影只读核验；保留原NSQ字段名，本次盈亏取实际NAV−新基准。
        anchor=value['cash_anchor']
        if not (value.get('pnl_source')=='broker-cash-delta'
                and _amount(value['native_theoretical_pnl_cny']) is not None
                and isinstance(anchor, dict) and anchor.get('schema')=='guanheng.broker-cash-anchor.v1'
                and _amount(anchor['allocated_cash_cny'])+_amount(anchor['market_value_cny'])==_amount(origin['total_cny'])
                and _amount(anchor['account_cash_cny'])>=0 and _amount(anchor['market_value_cny'])>=0):
            raise ValueError('策略资金字段或金额关系无效')
        for key in ('account_source_sha256','account_binding_sha256','position_source_sha256','price_source_sha256'):
            if not (type(anchor[key]) is str and re.fullmatch('[a-f0-9]{64}',anchor[key])):
                raise ValueError('策略资金字段或金额关系无效')
        anchor_stamp=datetime.fromisoformat(anchor['account_observed_at'])
        if not (anchor_stamp.utcoffset() is not None
                and 0 <= (datetime.fromisoformat(origin['baseline_at'])-anchor_stamp).total_seconds() <= 3600):
            raise ValueError('策略资金字段或金额关系无效')
        if not (value['account_available_cny'] is not None and value['account_frozen_cash_cny'] is not None
                and _amount(value['cash_balance_cny'])==_amount(anchor['allocated_cash_cny'])
                    +_amount(value['account_available_cny'])+_amount(value['account_frozen_cash_cny'])-_amount(anchor['account_cash_cny'])
                and datetime.fromisoformat(value['account_observed_at'])>=anchor_stamp):
            raise ValueError('策略资金字段或金额关系无效')
    else:
        if not ('pnl_source' not in value and 'native_theoretical_pnl_cny' not in value):
            raise ValueError('策略资金字段或金额关系无效')
    stamp = datetime.fromisoformat(value['observed_at'])
    if not (stamp.utcoffset() is not None and stamp <= datetime.now(timezone.utc)):
        raise ValueError('策略资金字段或金额关系无效')
    position_stamp = datetime.fromisoformat(value['position_observed_at'])
    if not (position_stamp.utcoffset() is not None and position_stamp <= stamp):
        raise ValueError('策略资金字段或金额关系无效')
    # 报价事件时间与本次估值、持仓和账户时间分别拥有；旧发布可不提供。
    if value.get('price_observed_at') is not None:
        price_stamp = datetime.fromisoformat(value['price_observed_at'])
        if not (price_stamp.utcoffset() is not None and price_stamp <= stamp):
            raise ValueError('策略资金字段或金额关系无效')
    if value['account_observed_at'] is not None:
        account_stamp = datetime.fromisoformat(value['account_observed_at'])
        until = datetime.fromisoformat(value['account_valid_until'])
        if not (account_stamp.utcoffset() is not None and account_stamp <= datetime.now(timezone.utc)
                and until.utcoffset() is not None and 0 < (until-account_stamp).total_seconds() <= 3600
                and _amount(value['account_available_cny']) >= 0 and _amount(value['account_frozen_cash_cny']) >= 0
                and type(value['account_source_sha256']) is str
                and re.fullmatch('[a-f0-9]{64}',value['account_source_sha256'])):
            raise ValueError('策略资金字段或金额关系无效')
    else:
        if not (all(value[k] is None for k in ('account_available_cny','account_frozen_cash_cny','account_source_sha256','account_valid_until'))):
            raise ValueError('策略资金字段或金额关系无效')
    if value['spendable_cash_cny'] is not None:
        available = _amount(value['spendable_cash_cny'])
        if not (value['account_observation_qualified'] and value['account_observed_at'] is not None
                and 0 <= available <= max(Fraction(0),amounts['cash_balance_cny']-_amount(value['account_frozen_cash_cny']))
                and available <= _amount(value['account_available_cny'])):
            raise ValueError('策略资金字段或金额关系无效')
    keys = fields | {'price_observed_at', 'cash_anchor', 'pnl_source', 'native_theoretical_pnl_cny'}
    result = {key: value[key] for key in keys if key in value}
    if 'cash_anchor' in result:
        anchor_keys = ('schema', 'baseline_sha256', 'allocated_cash_cny', 'market_value_cny',
                       'account_cash_cny', 'account_observed_at', 'account_source_sha256',
                       'account_binding_sha256', 'position_source_sha256', 'price_source_sha256')
        result['cash_anchor'] = {key: anchor[key] for key in anchor_keys if key in anchor}
    if runtime_state != 'ready' or value['account_valid_until'] is None or datetime.now(timezone.utc) >= until:
        result.update(account_observation_qualified=False, spendable_cash_cny=None)
    return result


def project_capital_return(value, origin, capital):
    """只发布与同次WT净值、原资金基准一致的资金流调整结果。"""
    if value is None or origin is None or capital is None:
        return None
    def stamp(raw):
        parsed = datetime.fromisoformat(raw)
        if not (parsed.utcoffset() is not None):
            raise ValueError('策略资金字段或金额关系无效')
        return parsed
    try:
        if not (type(value) is dict and set(value) == {'baseline_at', 'valued_at', 'valuation_nav_cny', 'cash_observed_at',
                'coverage_required_at', 'inflow_through',
                'outflow_through', 'flow_count', 'flows', 'state', 'return_pct', 'reason'}):
            raise ValueError('策略资金字段或金额关系无效')
        start, end = stamp(value['baseline_at']), stamp(value['valued_at'])
        cash = stamp(value['cash_observed_at'])
        current_end, current_cash = stamp(capital['observed_at']), stamp(capital['account_observed_at'])
        required = stamp(value['coverage_required_at'])
        nav = _amount(value['valuation_nav_cny'])
        if not (start == stamp(origin['baseline_at']) and end <= current_end and cash <= current_cash):
            raise ValueError('策略资金字段或金额关系无效')
        if not (required == max(end, cash)):
            raise ValueError('策略资金字段或金额关系无效')
        if (end, cash) == (current_end, current_cash):
            if not (nav == _amount(capital['nav_cny'])):
                raise ValueError('策略资金字段或金额关系无效')
        coverage = [stamp(value[key]) if value[key] is not None else None for key in ('inflow_through', 'outflow_through')]
        state, rate = value['state'], value['return_pct']
        if not (state in ('available', 'coverage_pending', 'valuation_pending', 'reconciliation_pending',
                          'basis_pending', 'record_unavailable')
                and type(value['reason']) is str and 0 < len(value['reason']) <= 256):
            raise ValueError('策略资金字段或金额关系无效')
        if state == 'available':
            if not (end >= start and nav >= 0 and all(t is not None and t >= required for t in coverage)
                    and _amount(rate) >= -100):
                raise ValueError('策略资金字段或金额关系无效')
        else:
            if not (rate is None and (end, cash) == (current_end, current_cash)):
                raise ValueError('策略资金字段或金额关系无效')
        flows = value['flows']
        if not (type(flows) is list and len(flows) <= 20 and type(value['flow_count']) is int
                and value['flow_count'] >= len(flows)):
            raise ValueError('策略资金字段或金额关系无效')
        seen = set()
        for flow in flows:
            if not (type(flow) is dict and set(flow) == {'id', 'direction', 'amount_cny', 'effective_at'}
                    and type(flow['id']) is str and re.fullmatch('[a-f0-9]{64}', flow['id']) and flow['id'] not in seen
                    and flow['direction'] in ('inflow', 'outflow') and _amount(flow['amount_cny']) > 0
                    and start < stamp(flow['effective_at']) <= end):
                raise ValueError('策略资金字段或金额关系无效')
            seen.add(flow['id'])
        return dict(value)
    except (ValueError, TypeError, KeyError, OverflowError):
        return None
