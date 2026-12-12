# /// script
# requires-python = ">=3.10"
# dependencies = ["pypinyin==0.55.0"]
# ///
"""从公开的沪深证券列表生成供观衡离线搜索的目录。"""
from argparse import ArgumentParser
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.client import RemoteDisconnected
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from time import sleep
from urllib.error import HTTPError, URLError
from unicodedata import normalize
from urllib.parse import urlencode
from urllib.request import urlopen

MARKETS = {"stock": "m:0 t:6,m:0 t:80,m:1 t:2,m:1 t:23",
           "etf": "b:MK0021", "index": "m:0 t:5,m:1 s:2"}
URL = "https://push2.eastmoney.com/api/qt/clist/get"


def fetch(kind, page):
    query = urlencode(dict(fs=MARKETS[kind], pn=page, pz=100, fields="f12,f13,f14",
                           fid="f12", po=1, np=1, invt=2, fltt=2))
    for attempt in range(6):
        sleep(1 if attempt == 0 else 2 ** attempt)
        try:
            with urlopen(URL + "?" + query, timeout=20) as response:
                return json.load(response)["data"]
        except HTTPError as error:
            if attempt == 5 or (error.code != 429 and error.code < 500):
                raise
        except (RemoteDisconnected, ConnectionError, TimeoutError, URLError):
            if attempt == 5:
                raise


def directory(read_page=fetch):
    from pypinyin import lazy_pinyin, Style

    def spell(name, style):
        compact = "".join(lazy_pinyin(normalize("NFKC", name), style=style)).lower().replace("ü", "v")
        return re.sub("[^a-z0-9]", "", compact)

    entries = {}
    counts = {}
    excluded = {}
    for kind in MARKETS:
        page = 1
        excluded[kind] = 0
        seen = set()
        while True:
            data = read_page(kind, page)
            if page == 1:
                total = data["total"]
            if data["total"] != total or not data["diff"]:
                raise ValueError(f"{kind} 目录发生变化或分页中断，请重新生成")
            for row in data["diff"]:
                code, name = row["f12"], row["f14"].strip()
                exchange = {0: "SZ", 1: "SH"}[row["f13"]]
                symbol = f"{code}.{exchange}"
                if symbol in seen:
                    raise ValueError(f"{kind} 分页重复 {symbol}")
                seen.add(symbol)
                # 上游还发布八位等扩展指数，本服务的查询合同只接纳六位沪深代码。
                if kind == "index" and code.isascii() and code.isdigit() and len(code) != 6:
                    excluded[kind] += 1
                    continue
                full, initials = spell(name, Style.NORMAL), spell(name, Style.FIRST_LETTER)
                if (not re.fullmatch(r"[0-9]{6}", code) or not name or not full or not initials
                        or symbol in entries):
                    raise ValueError(f"{kind} 的证券身份或简称无效或重复 {symbol}")
                entries[symbol] = dict(symbol=symbol, code=code, exchange=exchange, name=name,
                                       security_type=kind, pinyin_full=full, pinyin_initials=initials)
            if len(seen) >= total:
                if len(seen) != total:
                    raise ValueError(f"{kind} 目录数量不一致")
                break
            page += 1
        counts[kind] = total - excluded[kind]
    rows = [entries[key] for key in sorted(entries)]
    digest = sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False,
                               separators=(",", ":")).encode()).hexdigest()
    return dict(schema_version="guanheng.security-catalog.v1", catalog_id=digest,
                generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                source=dict(provider="东方财富", url=URL, counts=counts, excluded_extended_codes=excluded), securities=rows)


def baostock_directory(bs, today):
    # 周末、节假日及当日名单发布前，直接查询最近有数据的交易日。
    if bs.login().error_code != "0":
        raise RuntimeError("BaoStock 登录失败")
    try:
        for offset in range(15):
            day = today - timedelta(days=offset)
            if day.weekday() >= 5:
                continue
            cursor = bs.query_all_stock(day.isoformat())
            groups = {kind: [] for kind in MARKETS}
            while cursor.error_code == "0" and cursor.next():
                symbol, _, name = cursor.get_row_data()
                if symbol.startswith(("sh.60", "sh.68", "sz.00", "sz.30")):
                    kind = "stock"
                elif symbol.startswith(("sh.5", "sz.15")):
                    kind = "etf"
                elif symbol.startswith(("sh.00", "sz.39")):
                    kind = "index"
                else:
                    continue
                market, code = symbol.split(".")
                groups[kind].append(dict(f12=code, f13=int(market == "sh"), f14=name))
            # 0.9.4 在翻页断线时也可能返回 False，并保留上一整页。
            if cursor.error_code != "0" or len(cursor.data) >= int(cursor.per_page_count):
                raise RuntimeError("BaoStock 证券列表未完整返回")
            if not any(groups.values()):
                continue
            if any({row["f13"] for row in rows} != {0, 1} for rows in groups.values()):
                raise ValueError("BaoStock 缺少沪深证券分类")
            result = directory(lambda kind, page: dict(total=len(groups[kind]), diff=groups[kind]))
            result["source"] = dict(provider="BaoStock", date=day.isoformat(), counts=result["source"]["counts"])
            return result
        raise ValueError("近期没有可用的沪深证券名单")
    finally:
        bs.logout()


def publish(target, source="eastmoney"):
    if source == "baostock":
        import baostock
        result = baostock_directory(baostock, datetime.now(timezone(timedelta(hours=8))).date())
    else:
        result = directory()
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=target.parent, encoding="utf8", delete=False) as output:
        pending = Path(output.name)
        try:
            json.dump(result, output, ensure_ascii=False, separators=(",", ":"))
            output.close()
            pending.replace(target)
        finally:
            pending.unlink(missing_ok=True)
    print(result["source"]["counts"], target)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--source", choices=("eastmoney", "baostock"), default="eastmoney")
    args = parser.parse_args()
    publish(args.output, args.source)
