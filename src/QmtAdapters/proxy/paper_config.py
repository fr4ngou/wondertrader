"""本地仿真配对的配置和行情 Agent 的能力边界。"""

from decimal import Decimal, InvalidOperation
from proxy.collection_profile import STOCK_OR_ETF

BINDING = "paper-stock"
DEFAULTS = dict(initial_cash="1000000", commission_bps="3", minimum_fee="5", sell_tax_bps="5", t0_etfs=[])
TRADE_OPS = {
    "GetAccount",
    "ListPositions",
    "ListOrders",
    "ListFills",
    "PollTradeReports",
    "PlaceLimitOrder",
    "CancelOrder",
}


def is_etf(symbol):
    match = STOCK_OR_ETF.fullmatch(symbol)
    return match is not None and match.lastgroup == 'ETF'


def settings(raw):
    if not isinstance(raw, dict) or set(raw) - DEFAULTS.keys():
        raise ValueError("未知的仿真账户配置")
    return validate_rules(dict(DEFAULTS, **raw))


def validate_rules(raw):
    """校验调用方提供的资金与费率，不注入任何仿真默认值。"""
    result = dict(raw)
    for key, maximum in [
        ("initial_cash", Decimal("1000000000000")),
        ("minimum_fee", Decimal("10000")),
        ("commission_bps", Decimal("1000")),
        ("sell_tax_bps", Decimal("1000")),
    ]:
        if key == "initial_cash" and key not in result:
            continue
        try:
            amount = Decimal(str(result[key]))
            if (
                not amount.is_finite()
                or not 0 <= amount <= maximum
                or amount.as_tuple().exponent < (-2 if key in ("initial_cash", "minimum_fee") else -4)
                or (key == "initial_cash" and amount == 0)
            ):
                raise ValueError()
        except (InvalidOperation, ValueError):
            raise ValueError(f"账户参数 {key} 数值或精度无效") from None
        result[key] = format(amount, "f")
    codes = result["t0_etfs"]
    if not isinstance(codes, list) or any(not isinstance(s, str) or not is_etf(s) for s in codes):
        raise ValueError("T+0 清单请填写沪深 ETF 代码，例如 513100.SH")
    result["t0_etfs"] = sorted(set(codes))
    return result


def market_profile(profile):
    """生成和启动时均从同一份配对派生 SHM 能力，虚拟委托无法进入 QMT。"""
    if "paper_broker" not in profile:
        if (profile.get("trade_binding") or {}).get("binding_id") == BINDING:
            raise ValueError("paper-stock 绑定只能用于本地仿真配对")
        return profile
    settings(profile["paper_broker"])
    binding = profile.get("trade_binding") or {}
    if (
        binding.get("binding_id") != BINDING
        or binding.get("account_id") != BINDING
        or binding.get("account_environment") != "simulation"
        or not {"GetSnapshot", "SetSymbols", "PollQuotes", "GetInstrument", "GetTradingDays"}
        <= set(profile["operations"])
    ):
        raise ValueError("本地仿真配对需要虚拟账户和完整的行情订阅能力")
    for ex in ("SH", "SZ"):
        bounds = profile.get("calendar_coverage", {}).get(ex)
        if (
            not isinstance(bounds, list)
            or len(bounds) != 2
            or not all(type(n) is int for n in bounds)
            or bounds[0] > bounds[1]
            or not isinstance(profile.get("calendar_weekday_closures", {}).get(ex), list)
        ):
            raise ValueError("本地仿真需要提供沪深交易日历覆盖范围和休市日")
    if not TRADE_OPS <= set(profile["operations"]) or profile.get("writes_enabled") is not True:
        raise ValueError("本地仿真配对的交易接口配置不完整")
    market = {
        k: v for k, v in profile.items() if k not in ("paper_broker", "trade_binding", "account_binding")
    }
    return dict(
        market, writes_enabled=False, operations=[op for op in market["operations"] if op not in TRADE_OPS]
    )


def validate_runtime_paper(profile, paper_settings):
    """校验双模式业务实例在运行期切换到本地仿真路由时的市场与日历边界。"""
    normalized = settings(paper_settings)
    binding = (profile or {}).get("trade_binding") or {}
    if not binding.get("binding_id"):
        raise ValueError("本地仿真路由需要已配置交易绑定")
    if not {"GetSnapshot", "SetSymbols", "PollQuotes", "GetInstrument", "GetTradingDays"} <= set(
        profile.get("operations") or ()
    ):
        raise ValueError("本地仿真路由需要完整的行情订阅、参考数据与交易日历能力")
    for ex in ("SH", "SZ"):
        bounds = (profile.get("calendar_coverage") or {}).get(ex)
        if (
            not isinstance(bounds, list)
            or len(bounds) != 2
            or not all(type(n) is int for n in bounds)
            or bounds[0] > bounds[1]
            or not isinstance((profile.get("calendar_weekday_closures") or {}).get(ex), list)
        ):
            raise ValueError("本地仿真路由需要提供沪深交易日历覆盖范围和休市日")
    return normalized
