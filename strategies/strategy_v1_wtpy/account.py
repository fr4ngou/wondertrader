"""原生现金ETF回放的共同事实投影；策略求值、数量阶段和撮合由各自owner承担。"""
from dataclasses import dataclass, asdict, fields, is_dataclass, replace
from datetime import date, datetime
from fractions import Fraction
from hashlib import sha256
import json
import math

from guanheng_strategy_native import Basis, NativePosition, Observation, Price
from cta_port import Funds, Position, SessionError

_MODEL = "original-CtaMocker:flat-single-context-cash-long-absolute-setter-v1"


def _public(value):
    if is_dataclass(value):
        return {item.name: _public(getattr(value, item.name)) for item in fields(value)
                if item.metadata.get("wire", True)
                and not (item.metadata.get("omit_none") and getattr(value, item.name) is None)}
    if type(value) is tuple:
        return [_public(item) for item in value]
    if type(value) is dict:
        return {key: _public(item) for key, item in value.items()}
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _json(value):
    return json.dumps(_public(value), ensure_ascii=True, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _digest(value):
    return sha256(_json(value).encode("ascii")).hexdigest()



def _quantity(value):
    if (type(value) not in (int, float) or not math.isfinite(value)
            or not 0 <= value <= 2**53 - 1 or int(value) != value):
        raise SessionError("原生数量必须为非负精确整数")
    return int(value)


def _decimal(value: Fraction):
    """有限十进制Fraction以整数分解格式化，完全独立于Decimal上下文。"""
    if type(value) is not Fraction or max(value.numerator.bit_length(), value.denominator.bit_length()) > 4096:
        raise SessionError("派生资本超过有界精确表示容量")
    denominator, twos, fives = value.denominator, 0, 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    places = max(twos, fives)
    if denominator != 1 or places > 1024:
        raise SessionError("派生资本无法有界精确十进制表示")
    coefficient = abs(value.numerator) * 2 ** (places - twos) * 5 ** (places - fives)
    digits = str(coefficient).zfill(places + 1)
    result = digits if not places else (digits[:-places] + "." + digits[-places:]).rstrip("0").rstrip(".")
    return ("-" if value < 0 else "") + result


@dataclass(frozen=True, slots=True)
class NativeCapture:
    """同owner无setter区间的原值；不等同于通用柜台持仓或通用成交证明。"""
    session_id: str
    sequence: int
    trading_date: int
    minute: int
    projection: tuple[tuple[str, float], ...]
    positions: tuple[Position, ...]
    prices: tuple[tuple[str, float], ...]
    funds: Funds
    observation: Observation
    basis: Basis


def capture_wt_account(porter, cutoff, input_sha, *, mapping, closes, session_id, sequence,
                       initial_capital_cny, fee_reserve_cny, fee_source, market_source, check=None):
    """在同一次 WT 收盘回调内核对持仓、待成交目标、日线原价及原生损益。"""
    day, minute = int(cutoff.strftime("%Y%m%d")), int(cutoff.strftime("%H%M"))

    def read(operation, *args):
        # 读取本身遵循原生同步契约；返回后到期就停止，保留同一回调截止。
        if check is not None:
            check()
        value = operation(*args)
        if check is not None:
            check()
        return value

    before = read(porter.targets)
    if type(before) is not tuple or len(dict(before)) != len(before):
        raise SessionError("原生枚举重复或类型异常")
    allowed = set(mapping.values())
    if any(symbol not in allowed or _quantity(quantity) != quantity for symbol, quantity in before):
        raise SessionError("原生枚举存在额外持仓/目标")
    projection = dict(before)
    positions, raw_positions, prices, raw_prices = [], [], [], []
    for symbol in mapping:
        native = mapping[symbol]
        raw = read(porter.position, native)
        if type(raw) is not Position or raw.symbol != native:
            raise SessionError("原生持仓证券/类型失配")
        total, valid = _quantity(raw.total), _quantity(raw.valid)
        if (type(raw.first_entry) is not int or type(raw.last_entry) is not int
                or raw.first_entry < 0 or raw.last_entry < raw.first_entry
                or (raw.first_entry == 0) != (raw.last_entry == 0)):
            raise SessionError("原生entry未知或不一致")
        if raw.first_entry:
            for entry in (raw.first_entry, raw.last_entry):
                if len(str(entry)) != 12 or entry > day * 10000 + minute:
                    raise SessionError("原生entry日期未知或越截止")
                datetime.strptime(str(entry), "%Y%m%d%H%M")
            if total == 0 or valid > total:
                raise SessionError("原生持仓entry/可卖与总量不一致")
        elif total != projection.get(native, 0) or valid > total:
            raise SessionError("flat原total与pending投影不一致")
        actual = total if raw.first_entry else 0
        target = _quantity(projection.get(native, actual))
        if actual and native not in projection:
            raise SessionError("实际持仓缺少完整原生枚举")
        positions.append(NativePosition(symbol, actual, valid if actual else 0,
                                        target if target != actual else None))
        raw_positions.append(raw)
        price = read(porter.get_price, native)
        if type(price) not in (int, float) or not math.isfinite(price) or price <= 0:
            raise SessionError("原生raw价格未知")
        if price != closes.get(native):
            raise SessionError("原生raw价格与本帧冻结执行原价失配")
        raw_prices.append((native, price))
        prices.append(Price(symbol, repr(float(price)), market_source))
    funds = read(porter.funds)
    if type(funds) is not Funds or any(type(v) not in (int, float) or not math.isfinite(v) for v in asdict(funds).values()):
        raise SessionError("原生资金字段未知")
    if funds.fees < 0 or read(porter.targets) != before:
        raise SessionError("采集期间原生枚举变化或费用无效")
    raw_identity = (session_id, sequence, day, minute, before,
                    tuple(raw_positions), tuple(raw_prices), funds)
    identity = _digest(raw_identity)
    nav = Fraction(initial_capital_cny) + Fraction(repr(float(funds.net)))
    cash = nav - sum((position.actual * Fraction(price.raw_cny_per_share)
                     for position, price in zip(positions, prices, strict=True)), Fraction(0))
    observed_at = cutoff.isoformat()
    observation = Observation(observed_at, _MODEL, tuple(positions), True, identity)
    basis = Basis(observed_at, input_sha, _decimal(nav), repr(float(funds.net)), _decimal(cash),
                  fee_reserve_cny, _MODEL + ":genesis+flag0",
                  "same-capture:NAV-minus-complete-actual-raw-market-value", fee_source,
                  tuple(prices), True, identity)
    return NativeCapture(session_id, sequence, day, minute, before,
                         tuple(raw_positions), tuple(raw_prices), funds, observation, basis)


def buy_fee_basis(target, policy, basis, observation, mapping, fees, source, *, split_fills):
    """按本次目标和原WT费表装配买入费用，显式预留作为最低值。

    split_fills=True为实盘异步成交：逐份向上取分覆盖任意整数份拆分的舍入；
    回放单次原撮合保持原WT的double运算次序、最低费及分舍入；
    费率转精确十进制后再舍入会改变半分临界结果，不能用于此分支。
    此函数只提供现金准入事实，目标权重/份数、NSQ阶段及实际记费保持原owner。
    """
    from guanheng_strategy_native import target_quantities
    if type(split_fills) is not bool:
        raise SessionError('native_fee_fill_model')
    total = Fraction(0)
    for wanted, position, price in zip(target_quantities(target, policy, basis),
                                       observation.positions, basis.prices, strict=True):
        delta = max(0, wanted.shares-position.actual)
        if not delta:
            continue
        exchange, product, unused = mapping[wanted.symbol].split('.')
        # 原WT calc_fee在费表没有此品种时返回0；保持该明确配置语义。
        fee = fees.get(exchange+'.'+product, {'open': 0, 'byvolume': True})
        rate = Fraction(str(fee['open']))
        minimum = Fraction(str(fee.get('minfee', 0))) if rate > 0 else Fraction(0)
        unit = rate if fee['byvolume'] else rate*Fraction(price.raw_cny_per_share)
        if split_fills:
            cents = max(unit, minimum)*100
            amount = delta*Fraction((cents.numerator+cents.denominator-1)//cents.denominator, 100)
        else:
            raw_rate = float(fee['open'])
            raw = raw_rate*float(delta) if fee['byvolume'] else raw_rate*(float(price.raw_cny_per_share)*float(delta))
            if raw_rate > 0:
                raw = max(raw, float(fee.get('minfee', 0)))
            rounded = raw*100.0+0.5
            if not math.isfinite(rounded) or not 0 <= rounded < 2147483648:
                raise SessionError('native_fee_cent_range')
            amount = Fraction(int(rounded), 100)
        total += amount
    floor = Fraction(basis.fee_reserve_cny) if basis.fee_reserve_cny is not None else Fraction(0)
    return replace(basis, fee_reserve_cny=_decimal(max(floor, total)),
        fee_source=source+(':open-integer-share-cent-upper' if split_fills else ':open-original-single-match-cent')+
            ':configured-minimum')
