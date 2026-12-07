"""原profile估值白名单；只验身份/资格/clock，不查价或计算策略净值。"""
from datetime import datetime
from decimal import Decimal
from .strategy_allocation_projection import _time, _money, _quantity, security

FIELDS = set('schema strategy_id strategy_version book_scope_sha256 revision observed_at cash_observed_at state reason cash_cny reference_cash_cny market_value_cny nav_cny reference_nav_cny unknown_fee_count baseline_cny baseline_source baseline_at baseline_sha256 reference_change_cny reference_return_pct price_observed_at price_latest_at price_valid_until quotes source source_sha256'.split())
CURRENT_FEE_FIELDS = {'provisional_fee_count'}  # 当前费用暂记资格；旧已确认费用发布保留原字节/摘要。


def project_owned_valuation(identity, report, allocation):
    """附加估值独立降级；格式失效不遮住已核持仓/成交，不授金融权限。"""
    value=report.get('owned_valuation')
    if value is None:return None,'absent','not_published'
    try:
        if not (isinstance(value, dict) and value.get('schema')=='guanheng.owned-valuation.v1'
                and value.get('source')=='ASA-owned+Native-raw-quote'):
            raise ValueError('策略估值字段或金额关系无效')
        state=value['state']
        if not (state in ('actual','reference-fee-pending','unavailable')):
            raise ValueError('策略估值字段或金额关系无效')
        if value.get('provisional_fee_count') is not None:_quantity(value['provisional_fee_count'])
        observed=_time(value['observed_at']);cash_at=_time(value['cash_observed_at'])
        if not (observed is not None and (cash_at is None or cash_at<=observed)):
            raise ValueError('策略估值字段或金额关系无效')
        if not (value['baseline_source']in ('original-profile.initial_capital_cny','retained.capital_baseline.total_cny','retained.policy.initial_capital_cny')):
            raise ValueError('策略估值字段或金额关系无效')
        for name in ('cash_cny','reference_cash_cny','market_value_cny','nav_cny','reference_nav_cny','baseline_cny','reference_change_cny','reference_return_pct'):
            _money(value[name],optional=True)
        _time(value['baseline_at'])
        if value['baseline_cny'] is not None:
            if not (Decimal(value['baseline_cny'])>0):
                raise ValueError('策略估值字段或金额关系无效')
        if not (isinstance(value['quotes'], list)):
            raise ValueError('策略估值字段或金额关系无效')
        clocks=[];seen=set()
        for row in value['quotes']:
            if not (isinstance(row, dict)):
                raise ValueError('策略估值字段或金额关系无效')
            symbol=security(row['symbol'])
            if not (symbol not in seen):
                raise ValueError('策略估值字段或金额关系无效')
            seen.add(symbol)
            if not (type(row['quantity'])is int and 0<row['quantity']<=9007199254740991 and Decimal(_money(row['price_cny']))>0):
                raise ValueError('策略估值字段或金额关系无效')
            clock=_time(row['observed_at'])
            if not (clock is not None and clock<=observed):
                raise ValueError('策略估值字段或金额关系无效')
            clocks.append(clock)
        if state=='unavailable':
            if not (value['nav_cny'] is None and value['reference_nav_cny'] is None):
                raise ValueError('策略估值字段或金额关系无效')
        else:
            if not (allocation is not None and value['strategy_id']==identity and value['strategy_version']==allocation['strategy_version']
                    and value['book_scope_sha256']==allocation['book_scope_sha256'] and value['revision']==allocation['revision']
                    and value['unknown_fee_count']==allocation['unknown_fee_count'] and cash_at==allocation['observed_at']):
                raise ValueError('策略估值字段或金额关系无效')
            pending=value.get('provisional_fee_count',0)
            if not (type(pending)is int and pending>=0 and pending==allocation.get('provisional_fee_count',0)):
                raise ValueError('策略估值字段或金额关系无效')
            held={p['symbol']:p['quantity']for p in allocation['positions']if p['quantity']}
            if not ({security(r['symbol']):r['quantity']for r in value['quotes']}==held):
                raise ValueError('策略估值字段或金额关系无效')
            if not (value['market_value_cny']is not None and Decimal(value['market_value_cny'])>=0):
                raise ValueError('策略估值字段或金额关系无效')
            if clocks:
                if not (_time(value['price_observed_at'])==min(clocks) and _time(value['price_latest_at'])==max(clocks)):
                    raise ValueError('策略估值字段或金额关系无效')
                until=datetime.fromisoformat(value['price_valid_until'])
                if not (until.utcoffset()is not None and datetime.fromisoformat(observed)<until):
                    raise ValueError('策略估值字段或金额关系无效')
            else:
                if not (all(value[k]is None for k in ('price_observed_at','price_latest_at','price_valid_until'))):
                    raise ValueError('策略估值字段或金额关系无效')
            if state=='actual':
                if not (allocation['unknown_fee_count']==0 and Decimal(value['cash_cny'])==Decimal(allocation['cash_cny']) and value['nav_cny']is not None
                        and value['reference_nav_cny']is None and value['reference_cash_cny']is None):
                    raise ValueError('策略估值字段或金额关系无效')
            else:
                if not (allocation['unknown_fee_count']>0 and value['cash_cny']is None and value['nav_cny']is None
                        and Decimal(value['reference_cash_cny'])==Decimal(allocation['ledger_cash_cny']) and value['reference_nav_cny']is not None):
                    raise ValueError('策略估值字段或金额关系无效')
        result = {key: value[key] for key in FIELDS | CURRENT_FEE_FIELDS if key in value}
        result['quotes'] = [{key: row[key] for key in ('symbol', 'quantity', 'price_cny', 'observed_at')}
                            for row in value['quotes']]
        return result,state,value['reason']
    except (ValueError,TypeError,KeyError,ArithmeticError,OverflowError):
        return None,'unavailable','invalid_owned_valuation'
