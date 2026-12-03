"""ASA唯一归属账的公开白名单；不借用账户同码数量、成交或净值。"""
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import re




def security(value):
    match = re.fullmatch(r'(SSE|SZSE)\.ETF\.([0-9]{6})', value) if type(value) is str else None
    if not (match is not None):
        raise ValueError('策略归属字段或数量关系无效')
    return match[2] + ('.SH' if match[1] == 'SSE' else '.SZ')


def _quantity(value):
    if not (type(value) is int and 0 <= value <= 9007199254740991):
        raise ValueError('策略归属字段或数量关系无效')
    return value


def _money(value, *, optional=False):
    if optional and value is None: return None
    if not (type(value) is str and len(value) <= 128):
        raise ValueError('策略归属字段或数量关系无效')
    try: amount = Decimal(value)
    except InvalidOperation: raise ValueError('策略归属金额无效') from None
    if not (amount.is_finite() and abs(amount) <= 9007199254740991 and -126 <= amount.as_tuple().exponent <= 126):
        raise ValueError('策略归属字段或数量关系无效')
    return format(amount, 'f')


def _time(value, *, broker_fact=False):
    if value is None: return None
    if not (type(value) is str and len(value) <= 64):
        raise ValueError('策略归属字段或数量关系无效')
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not (stamp.utcoffset() is not None and (broker_fact or stamp <= datetime.now(timezone.utc))):
        raise ValueError('策略归属字段或数量关系无效')
    return stamp.astimezone(timezone.utc).isoformat()


def _published_identity(value):
    """原发布身份保留为非空文本，缺失时保持未知。"""
    return value if isinstance(value, str) and value else None


def project_allocation(identity, report):
    """复制当前策略原ASA事务投影；旧DTO未发布的D/clock保持None。"""
    original = report.get('allocation_observation')
    if original is None: return None
    if not (type(original) is dict and type(original.get('strategy')) is dict):
        raise ValueError('策略归属字段或数量关系无效')
    own = original['strategy']
    if not (own.get('strategy_id') == identity and type(own.get('version')) is str):
        raise ValueError('策略归属字段或数量关系无效')
    if not (type(original.get('opening_cycles')) is dict):
        raise ValueError('策略归属字段或数量关系无效')
    universe = {native: security(native) for native in original['opening_cycles']}
    if not (len(universe) <= 64 and len(set(universe.values())) == len(universe)):
        raise ValueError('策略归属字段或数量关系无效')
    if not (type(own.get('positions')) is list and len(own['positions']) <= len(universe)):
        raise ValueError('策略归属字段或数量关系无效')
    rows = {symbol: dict(symbol=symbol, quantity=0, sellable=0) for symbol in universe.values()}
    seen = set()
    for row in own['positions']:
        if not (type(row) is dict and row.get('symbol') in universe and row['symbol'] not in seen):
            raise ValueError('策略归属字段或数量关系无效')
        seen.add(row['symbol']); q, sell = _quantity(row['quantity']), _quantity(row['sellable'])
        if not (sell <= q):
            raise ValueError('策略归属字段或数量关系无效')
        rows[universe[row['symbol']]].update(quantity=q, sellable=sell)
    costs = original.get('position_costs')
    if type(costs) is dict:
        for native, value in costs.items():
            if native not in universe or type(value) is not dict:
                continue
            try:
                remaining = _money(value['remaining_cost_cny'], optional=True)
                average = _money(value['average_cost_cny'], optional=True)
                realized = _money(value['realized_pnl_cny'], optional=True)
                if not ((remaining is None or Decimal(remaining) >= 0) and (average is None or Decimal(average) >= 0)):
                    raise ValueError('策略归属字段或数量关系无效')
                rows[universe[native]]['position_cost'] = dict(
                    remaining_cost_cny=remaining,  # 原自有剩余成本（元），缺证明为None。
                    average_cost_cny=average,  # 含已知费用的移动平均成本（元/份），空仓为None。
                    realized_pnl_cny=realized)  # 原累计已实现净盈亏（元），缺历史为None。
            except (ValueError, TypeError, KeyError):
                continue  # 可选成本失效不遮住这只证券的已核持仓。
    stamp = _time(original.get('observed_at'))
    targets = original.get('targets')
    if targets is not None:
        if not (type(targets) is dict and set(targets) == set(universe)):
            raise ValueError('策略归属字段或数量关系无效')
        targets = {universe[s]: _quantity(q) for s, q in targets.items()}
    fills = original.get('fills'); projected = None
    truncated = original.get('fills_truncated', False)
    if not (type(truncated) is bool):
        raise ValueError('策略归属字段或数量关系无效')
    if fills is not None:
        if not (type(fills) is list and len(fills) <= 2000):
            raise ValueError('策略归属字段或数量关系无效')
        projected = []; identities = set()
        for fill in fills:
            if not (type(fill) is dict and fill.get('symbol') in universe and fill.get('side') in ('buy', 'sell')):
                raise ValueError('策略归属字段或数量关系无效')
            if not (type(fill.get('fill_id')) is str and 0 < len(fill['fill_id']) <= 256 and fill['fill_id'] not in identities):
                raise ValueError('策略归属字段或数量关系无效')
            identities.add(fill['fill_id'])
            # 已归属成交采用柜台源时钟，观衡和账本快照时钟不参与成交事实校验。
            execution = _time(fill.get('executed_at'), broker_fact=True)
            day = fill['trading_day']; parsed = datetime.strptime(day, '%Y-%m-%d')
            if not (parsed.date().isoformat() == day):
                raise ValueError('策略归属字段或数量关系无效')
            if execution is not None:
                if not (datetime.fromisoformat(execution).astimezone(timezone(timedelta(hours=8))).date().isoformat() == day):
                    raise ValueError('策略归属字段或数量关系无效')
            price, amount, fee = _money(fill['price_cny']), _money(fill['amount_cny']), _money(fill.get('fee_cny'), optional=True)
            if not (Decimal(price) > 0 and Decimal(amount) >= 0 and (fee is None or Decimal(fee) >= 0)):
                raise ValueError('策略归属字段或数量关系无效')
            projected.append(dict(
                id=f"{identity}:{fill['fill_id']}",  # 策略与原分配成交号，稳定区分各策略。
                symbol=universe[fill['symbol']],  # 原归属部分的证券。
                side=fill['side'].upper(),  # 原实际成交方向。
                quantity=_quantity(fill['quantity']),  # 原分配实际份额。
                price_cny=price,  # 原实际单价，元。
                amount_cny=amount,  # 原已记账分配金额，元。
                fee_cny=fee,  # 原实际分配费用，未知保持None。
                date=day,  # 原上海交易日。
                source_time=execution,  # 原成交clock，缺失不制造标记。
                source_sha256=_published_identity(fill.get('source_sha256'))))  # 原事实摘要，旧发布可缺。
    return dict(
        strategy_version=own['version'],  # 原ASA初始化版本。
        positions=list(rows.values()),  # 自有完整证券池，零与未知分别表达。
        observed_at=stamp,  # 归属账原owner读取clock，非价格估值clock。
        book_scope_sha256=_published_identity(original.get('book_scope_sha256')),  # 原账身份，旧发布可缺。
        revision=_quantity(own['revision']),  # 原ASA事务水位。
        cash_cny=_money(own['cash_cny'], optional=True),  # 原真实自有现金，未知费用时缺失。
        ledger_cash_cny=_money(own['ledger_cash_cny']),  # 已记账本金/已知费用后现金，未知费用另列。
        unknown_fee_count=_quantity(own['unknown_fee_count']),  # 原未确认费用条数。
        provisional_fee_count=_quantity(own.get('provisional_fee_count', 0)),  # 原QMT暂记费用笔数；旧发布无此资格时为零。
        targets=targets,  # 原已提交目标，无意图为None。
        fills=projected,  # 仅实际D分配；旧发布未知为None。
        fills_truncated=truncated)  # 原发布的展示截断，账本保留。
