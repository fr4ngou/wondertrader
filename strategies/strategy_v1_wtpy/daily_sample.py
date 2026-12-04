"""逐交易日的策略可见数据；独立读取作为对照，诊断模式可用同一份输入喂原生回放器。"""
import csv
import math
from io import StringIO

from wtpy import WTSBarStruct
from wtpy.ExtModuleDefs import BaseExtDataLoader

FIELDS = ("date", "open", "high", "low", "close", "volume", "amount")


def daily_row(day, values):
    row = {name: float(value) for name, value in zip(FIELDS[1:], values, strict=True)}
    if (not all(math.isfinite(value) for value in row.values()) or row["low"] <= 0
            or row["volume"] < 0 or not row["volume"].is_integer() or row["amount"] < 0
            or row["low"] > min(row["open"], row["close"])
            or row["high"] < max(row["open"], row["close"])):
        raise ValueError("日线价格、成交份数或金额无效")
    return dict(date=int(day), **row)


def read_reference(path):
    return parse_reference(path.read_bytes())


def parse_reference(raw):
    """从同一份字节解析日线，供实际数据加载与来源摘要共用。"""
    with StringIO(raw.decode("utf-8-sig"), newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(FIELDS):
            raise ValueError("日线对照表需要 " + ",".join(FIELDS))
        rows = [daily_row(row["date"], [row[key] for key in FIELDS[1:]]) for row in reader]
    days = [row["date"] for row in rows]
    if not days or days != sorted(set(days)):
        raise ValueError("日线对照表为空或日期重复、失序")
    return rows


class DiagnosticLoader(BaseExtDataLoader):
    """仅用于 wtpy 原生回调诊断；同一 symbol 的冻结未复权日线。"""

    def __init__(self, symbol, rows):
        self.symbol = symbol
        self.native = (WTSBarStruct * len(rows))()
        for bar, row in zip(self.native, rows):
            bar.date = row["date"]
            bar.open, bar.high, bar.low = row["open"], row["high"], row["low"]
            bar.close = bar.settle = row["close"]
            bar.vol, bar.money = row["volume"], row["amount"]
        self.calls = 0

    def load_raw_his_bars(self, stdCode, period, feeder):
        if stdCode != self.symbol or period != "d1":
            return False
        self.calls += 1
        feeder(self.native, len(self.native))
        return True

    load_final_his_bars = load_raw_his_bars
