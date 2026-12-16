"""已准入隔离BT的有限展示派生；WT资金事实与报告准入继续归原owner。"""
from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction
import math
import re

from .backtest_schemas import RETAINED_REPORT_SCHEMAS


SCHEMA = "nbw-performance-v1"
COMPARISON_SCHEMA = "nbw-comparison-v1"
MAX_RESPONSE = 512 * 1024
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE]([+-]?[0-9]+))?\Z")
_ERROR = "归档绩效超出有限展示范围，请保留原报告并核查"


def _fraction(value):
    """解析报告的有限十进制数，保留原金额精度。"""
    if type(value) not in (str, int, float):
        raise ValueError(_ERROR)
    value = str(value)
    matched = _NUMBER.fullmatch(value)
    if matched is None or (matched.group(1) and abs(int(matched.group(1))) > 512):
        raise ValueError(_ERROR)
    return Fraction(Decimal(value))


def _money(value):
    """格式化有限十进制金额；精度覆盖分子和分母的全部有效位。"""
    with localcontext() as context:
        context.prec = max(1, value.numerator.bit_length() + value.denominator.bit_length())
        result = format(Decimal(value.numerator) / Decimal(value.denominator), 'f')
    number = float(result)
    if not math.isfinite(number) or (value and number == 0):
        raise ValueError(_ERROR)
    return result.rstrip('0').rstrip('.') if '.' in result else result


def _percentage(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and (not value or number != 0) else None
    except (ValueError, OverflowError):
        return None


def _position_point(day, nav, cash_value):
    """同日原估值的持仓占比、市值及现金；缺值或无可用长仓估值时保留空点。"""
    if nav > 0 and cash_value is not None:
        cash = _fraction(cash_value)
        market = nav - cash
        if market >= 0:
            ratio = _percentage(market / nav * 100)
            if ratio is not None:
                return [day, ratio, _money(market), _money(cash)]
    return [day, None, None, None]


def _nav_metrics(initial, navs):
    """从原日末净值精确计算，首个峰值为初始本金，缺值不参与运算。"""
    peak, drawdown, last = initial, Fraction(0), None
    for nav in navs:
        if nav is not None:
            peak = max(peak, nav)
            drawdown = max(drawdown, (peak - nav) / peak * 100)
            last = nav
    return {
        "total_return_pct": None if last is None else _percentage((last / initial - 1) * 100),
        "observed_max_drawdown_pct": None if last is None else _percentage(drawdown),
    }


def build_performance_preview(report, initial, *, check, packed, unpack):
    """只读完成证明绑定的日末值，保留分段极值和缺口；完整分析另行准入。"""
    records = report["records"]
    navs = []
    for record in records:
        check()
        if packed:
            record = unpack(record, check=check)
        capture = record["capture"]
        navs.append(None if capture is None else _fraction(capture["basis"]["nav_cny"]))

    return preview_navs(initial, navs)


def preview_navs(initial, navs):
    """对已核验的逐日净资产复用收益、回撤及分段采样公式。"""
    metrics = _nav_metrics(initial, navs)
    returns = [_percentage((nav / initial - 1) * 100) if nav is not None else None for nav in navs]
    valid = [index for index, value in enumerate(returns) if value is not None]
    if not valid:
        return {**metrics, "points": []}

    samples = {valid[0], valid[-1]}
    # 每段最多两个极值，另保留首末；相邻样本间有缺值就增加一个断点。
    buckets = 11
    stride = max(1, (len(returns) + buckets - 1) // buckets)
    for start in range(0, len(returns), stride):
        observed = [index for index in range(start, min(start + stride, len(returns))) if returns[index] is not None]
        if observed:
            samples.add(min(observed, key=returns.__getitem__))
            samples.add(max(observed, key=returns.__getitem__))
    ordered = sorted(samples)
    for left, right in zip(ordered, ordered[1:]):
        missing = next((index for index in range(left + 1, right) if returns[index] is None), None)
        if missing is not None:
            samples.add(missing)
    return {**metrics, "points": [[index, returns[index]] for index in sorted(samples)]}


def build_performance(*, receipt, receipt_sha256, request, session, report, admitted, check,
                      project, position_points=None):
    """从已准入记录读取绩效；visuals 同轮收集日末仓位，保持原绩效响应契约。"""
    check()
    initial = _fraction(session["policy"]["initial_capital_cny"])
    if initial <= 0:
        raise ValueError('回测初始本金须为正')
    initial_text = _money(initial)
    last, fees, available, last_date = None, None, 0, None
    points, navs = [], []
    for index in range(admitted.record_count):
        check()
        record = project(admitted, index, check=check)["record"]
        day = record["trading_date"]
        capture = record["capture"]
        if capture is None:
            points.append([day, None])
            navs.append(None)
            if position_points is not None:
                position_points.append([day, None, None, None])
            continue
        basis = capture["basis"]
        nav = _fraction(basis["nav_cny"])
        fee = _fraction(capture["funds"]["fees"])
        if fee < 0:
            raise ValueError('回测累计费用须为非负金额')
        points.append([day, _money(nav)])
        if position_points is not None:
            position_points.append(_position_point(day, nav, basis.get("cash_cny")))
        navs.append(nav)
        last, fees, last_date, available = nav, fee, day, available + 1
    retained = report['schema'] in RETAINED_REPORT_SCHEMAS
    algorithm=None
    if retained:
        # 算法身份优先复制该归档实际NSQ目标；全程预热尚无目标时保持未知。
        algorithm=next(((row.get('outcome')or{}).get('state',{}).get('target',{}).get('algorithm_id')
            for row in report['records']if (row.get('outcome')or{}).get('state')),None)
    strategy = ({'strategy_id':report['strategy_id'],'strategy_version':report['strategy_version'],
        'algorithm_id':algorithm,**session['request']['configuration']}if retained else session.get('strategy',session.get('config')))
    response = {"schema": SCHEMA, "run_id": receipt["run_id"], "request_id": receipt["request_id"],
        "receipt_sha256": receipt_sha256, "request_sha256": receipt["request_sha256"],
        "report_sha256": receipt["report_sha256"], "installation_sha256": receipt["installation_sha256"],
        "session_sha256": request["session_sha256"], "session_id": report["session_id"], "report_schema": report["schema"],
        "configuration": dict(receipt["configuration"]),
        "strategy": {"id": strategy["strategy_id"], "version": strategy["strategy_version"], "algorithm_id": strategy.get("algorithm_id")},
        "input": {"history_sha256": report.get('source_snapshot_sha256'),
            "market_manifest_source": session["market_manifest_source"],
            "capital_source": session["policy"]["capital_source"], "fee_reserve_cny": session["fee_reserve_cny"],
            "fee_source": session["fee_source"], "policy_sha256": report.get('policy_sha256'),
            "configuration_sha256": report.get('configuration_sha256')},
        "metrics": {"initial_capital_cny": initial_text, "last_nav_cny": None if last is None else _money(last),
            **_nav_metrics(initial, navs),
            "native_cumulative_fees_cny": None if fees is None else _money(fees)},
        "observations": {"total": admitted.record_count, "available": available, "missing": admitted.record_count - available,
            "last_trading_date": last_date}, "points": points, "scope": report["scope"]}
    check()
    return response


def comparison_inputs(session, report):
    """比较同两份报告的实际输入值，完整输入留在服务端。"""
    if report['schema'] in RETAINED_REPORT_SCHEMAS:
        request = session['request']
        history = (request['history'], request['analysis'], request['current_view'],
                   session['model'], report.get('per_date_source'))
        config = request['configuration']
    else:
        history = session['history']
        config = session.get('strategy', session.get('config'))
    return history, config, session['policy']


def build_comparison(left, right, scope, left_inputs=None, right_inputs=None):
    """只比较可见输入身份和条件；收益差异本身不成为条件差异。"""
    differences = []
    if tuple(left["configuration"][key] for key in ("start", "end")) != tuple(right["configuration"][key] for key in ("start", "end")):
        differences.append("window")
    if _fraction(left["metrics"]["initial_capital_cny"]) != _fraction(right["metrics"]["initial_capital_cny"]):
        differences.append("initial_capital")
    left_history, left_config, left_policy = left_inputs or (
        left["input"]["history_sha256"], left["input"]["configuration_sha256"], left["input"]["policy_sha256"])
    right_history, right_config, right_policy = right_inputs or (
        right["input"]["history_sha256"], right["input"]["configuration_sha256"], right["input"]["policy_sha256"])
    if left_history != right_history or any(left["input"][key] != right["input"][key]
                                            for key in ("market_manifest_source", "capital_source")):
        differences.append("input")
    if left["strategy"] != right["strategy"]:
        differences.append("strategy")
    if left_config != right_config:
        differences.append("configuration")
    if (left["report_schema"], left["strategy"]["algorithm_id"], left_policy) != (right["report_schema"], right["strategy"]["algorithm_id"], right_policy):
        differences.append("model")
    if any(left["input"][key] != right["input"][key] for key in ("fee_reserve_cny", "fee_source")):
        differences.append("fees")
    return {"schema": COMPARISON_SCHEMA, "left": left, "right": right, "differences": differences, "scope": scope}
