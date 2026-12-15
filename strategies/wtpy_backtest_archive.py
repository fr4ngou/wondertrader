"""把一次已完成的 wtpy CTA 回测原生表及显式选择的公开策略决策发布到观衡。"""
import csv
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import uuid4


_HEADERS = {
    "funds.csv": ("date", "closeprofit", "positionprofit", "dynbalance", "fee"),
    "trades.csv": ("code", "time", "direct", "action", "price", "qty", "tag", "fee", "barno"),
    "positions.csv": ("date", "code", "volume", "closeprofit", "dynprofit"),
    "signals.csv": ("code", "target", "sigprice", "gentime", "usertag"),
    "closes.csv": ("code", "direct", "opentime", "openprice", "closetime", "closeprice", "qty",
                   "profit", "maxprofit", "maxloss", "totalprofit", "entertag", "exittag", "openbarno", "closebarno"),
}


def _timestamp(value, pattern, width):
    stamp = str(value)
    if len(stamp) != width or not stamp.isascii() or not stamp.isdigit():
        raise ValueError(f"回测时间格式错误：{value}")
    return datetime.strptime(stamp, pattern)


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and all(ord(char) >= 32 for char in value)


def _number(value):
    if not re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", str(value)):
        raise ValueError("回测数值格式错误")
    try:
        number = Decimal(value)
    except (TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError("回测数值无效") from exc
    if not number.is_finite():
        raise ValueError("回测数值必须有限")
    return number


def _hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("回测摘要须为 SHA-256 十六进制文本")
    return value


def _freeze(source, destination):
    digest = hashlib.sha256()
    with source.open("rb") as src, destination.open("xb") as dst:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            dst.write(block)
            digest.update(block)
    return digest.hexdigest()


def _in_window(stamp, start, end):
    _timestamp(stamp, "%Y%m%d%H%M", 12)
    if not start <= int(stamp) <= end:
        raise ValueError(f"回测记录时间 {stamp} 在窗口以外")


def _verify_row(name, row, start, end):
    if name == "funds.csv":
        _timestamp(row["date"], "%Y%m%d", 8)
        for key in _HEADERS[name][1:]:
            _number(row[key])
        if not start // 10000 <= int(row["date"]) <= end // 10000:
            raise ValueError("资金日期在回测窗口以外")
        return
    if not _text(row["code"]):
        raise ValueError(f"{name} 缺少合约代码")
    if name == "positions.csv":
        _timestamp(row["date"], "%Y%m%d", 8)
        if not start // 10000 <= int(row["date"]) <= end // 10000:
            raise ValueError("持仓日期在回测窗口以外")
        for key in ("volume", "closeprofit", "dynprofit"):
            _number(row[key])
    elif name == "signals.csv":
        stamp = row["gentime"]
        if len(stamp) == 17:
            _timestamp(stamp[:14], "%Y%m%d%H%M%S", 14)
            if not stamp[14:].isascii() or not stamp[14:].isdigit():
                raise ValueError("信号毫秒格式错误")
        elif len(stamp) != 12:
            raise ValueError("信号时间格式错误")
        _in_window(stamp[:12], start, end)
        _number(row["target"])
        _number(row["sigprice"])
    elif name == "trades.csv":
        _in_window(row["time"], start, end)
        if (row["direct"] not in ("LONG", "SHORT") or row["action"] not in ("OPEN", "CLOSE")
                or not row["barno"].isascii() or not row["barno"].isdigit()
                or _number(row["qty"]) <= 0 or _number(row["price"]) <= 0 or _number(row["fee"]) < 0):
            raise ValueError("成交方向、数量、价格、手续费或柱号无效")
    else:
        _timestamp(row["opentime"], "%Y%m%d%H%M", 12)
        _in_window(row["closetime"], start, end)
        if (row["direct"] not in ("LONG", "SHORT") or row["opentime"] > row["closetime"]
                or _number(row["qty"]) <= 0
                or any(not row[key].isascii() or not row[key].isdigit() for key in ("openbarno", "closebarno"))):
            raise ValueError("平仓记录方向、时间、数量或柱号无效")
        for key in ("openprice", "closeprice", "profit", "maxprofit", "maxloss", "totalprofit"):
            _number(row[key])


def _verify_csv(path, start, end, expected_days):
    """允许调用方省略策略专有的调度日历，始终核对日期顺序、原生表头和字段。"""
    previous = 0
    count = 0
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream, strict=True)
        if rows.fieldnames != list(_HEADERS[path.name]):
            raise ValueError(f"{path.name} 原生表头不符")
        for count, row in enumerate(rows, start=1):
            if None in row or None in row.values():
                raise ValueError(f"{path.name} 第 {count} 行字段不完整")
            _verify_row(path.name, row, start, end)
            if path.name == "funds.csv":
                day = int(row["date"])
                if day <= previous or expected_days is not None and (
                        count > len(expected_days) or day != expected_days[count - 1]):
                    raise ValueError("资金日期重复、倒序或与预期交易日不符")
                previous = day
    if path.name == "funds.csv" and (not count or expected_days is not None and count != len(expected_days)):
        raise ValueError("缺少预期资金记录")
    return count


def publish_result(archive_root, native_dir, *, strategy_id, strategy_version, strategy_name, display_name,
                   initial_capital_cny, start, end, porter_sha256, source, provenance,
                   expected_days=None, expected_counts=None, decisions=None):
    """发布一次完成的回测，返回归档路径。可选表不存在、表存在且零行分别保留。

    strategy_id/version/name、display_name 分别是策略稳定标识、版本、原生实例名和显示名。
    start/end 为策略调度起止分钟；initial_capital_cny 是策略声明的模拟初始本金。
    source 为历史读取接口。provenance 只传公开的来源类别、历史窗口、复权口径、
    文件摘要和策略参数；不得传私有加载器、证书、账户或目录。decisions 为可选的公开字典序列，
    每条含整数 trading_date；省略代表未提供，空序列代表已提供且没有决策。
    """
    if type(start) is not int or type(end) is not int:
        raise ValueError("回测窗口须为整数分钟")
    _timestamp(start, "%Y%m%d%H%M", 12)
    _timestamp(end, "%Y%m%d%H%M", 12)
    if start >= end or _number(initial_capital_cny) <= 0:
        raise ValueError("回测窗口或初始本金无效")
    if not all(_text(s) for s in
               (strategy_id, strategy_version, strategy_name, display_name, source)):
        raise ValueError("需要策略身份、版本、名称和历史接口")
    _hash(porter_sha256)
    fields = {"kind", "snapshot_sha256", "adjustment", "history_start", "history_end", "fees_sha256", "parameters"}
    if (not isinstance(provenance, dict) or set(provenance) != fields
            or provenance["kind"] not in ("local_archive", "qmt_terminal", "local_csv", "unspecified")
            or not isinstance(provenance["parameters"], dict)
            or not _text(provenance["adjustment"])):
        raise ValueError("行情来源或公开参数缺失")
    for key in ("snapshot_sha256", "fees_sha256"):
        if provenance[key] is not None:
            _hash(provenance[key])
    for key in ("history_start", "history_end"):
        if provenance[key] is not None:
            if type(provenance[key]) is not int:
                raise ValueError("历史日期须为八位整数")
            _timestamp(provenance[key], "%Y%m%d", 8)
    if (provenance["history_start"] and provenance["history_end"] and
            provenance["history_start"] > provenance["history_end"]):
        raise ValueError("行情窗口倒置")
    native_dir, archive_root = Path(native_dir).resolve(strict=True), Path(archive_root).resolve()
    if archive_root.is_relative_to(native_dir) or native_dir.is_relative_to(archive_root):
        raise ValueError("原生目录和归档目录须相互独立")
    run_id = uuid4().hex
    destination = archive_root / run_id
    archive_root.mkdir(parents=True, exist_ok=True)
    days = None if expected_days is None else tuple(expected_days)
    with TemporaryDirectory(prefix=".wtpy-", dir=archive_root) as temporary:
        stage = Path(temporary)
        files = {}
        for name in _HEADERS:
            path = native_dir / name
            if name not in ("funds.csv", "trades.csv") and not path.exists():
                continue
            staged = stage / name
            digest = _freeze(path, staged)
            rows = _verify_csv(staged, start, end, days)
            files[name] = {"sha256": digest, "rows": rows}
        for name, rows in (expected_counts or {}).items():
            if files.get(name, {}).get("rows") != rows:
                raise ValueError(f"{name} 与本次运行结束计数不一致")
        if decisions is not None:
            records = list(decisions)
            for row in records:
                if not isinstance(row, dict) or type(row.get("trading_date")) is not int:
                    raise ValueError("策略决策缺少整数交易日")
                _timestamp(row["trading_date"], "%Y%m%d", 8)
                if not start // 10000 <= row["trading_date"] <= end // 10000:
                    raise ValueError("策略决策在窗口以外")
            raw = json.dumps(records, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
            (stage / "decisions.json").write_bytes(raw)
            files["decisions.json"] = {"rows": len(records), "sha256": hashlib.sha256(raw).hexdigest()}
        receipt = dict(schema="guanheng.wtpy-backtest-archive.v2", run_id=run_id,
                       strategy_id=strategy_id, strategy_version=strategy_version, strategy_name=strategy_name,
                       display_name=display_name, initial_capital_cny=str(initial_capital_cny), start=start, end=end,
                       porter_sha256=porter_sha256, source=source, provenance=provenance, files=files)
        (stage / "wtpy-completed.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        stage.rename(destination)
    return destination
