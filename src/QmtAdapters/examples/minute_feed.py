"""生成 QuoteFactory 行情写入配置及对应的 wtpy CTA 配置片段，供同机只读观察。"""
import argparse
import json
from pathlib import Path


def configurations(basefiles, client, store, codes, monitor, quote_port, query_port):
    if not codes or any(len(c.split(".")) != 2 or c.split(".")[0] not in ("SSE", "SZSE")
                        or len(c.split(".")[1]) != 6 or not c.split(".")[1].isascii()
                        or not c.split(".")[1].isdigit() for c in codes):
        raise ValueError("code 需要 SSE.510300 或 SZSE.159780 格式")
    if not (0 < quote_port <= 65535 and 0 < query_port <= 65535 and quote_port != query_port):
        raise ValueError("广播和查询需要两个不同的有效端口")
    store = str(store.resolve())
    parser = dict(active=True, id="qmt", module="ParserQmtProxy",
                  code=",".join(dict.fromkeys(codes)), proxy=client)
    writer = dict(module="WtDataStorageLifecycle", path=store, groupsize=100, disablemin1=False,
                  skip_notrade_bar=False)
    factory = dict(basefiles=basefiles, statemonitor=str(monitor.resolve(strict=True)), parsers=[parser],
                   writer=writer, broadcaster=dict(active=True, sport=query_port, broadcast=[
                       dict(host="127.0.0.1", port=quote_port, type=2)]))
    consumer = dict(data=dict(store=dict(path=store)), parsers=[
        dict(active=True, id="qmt_written", module="ParserUDP", host="127.0.0.1",
             bport=quote_port, sport=query_port)])
    return factory, consumer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("basefiles", "client", "storage", "statemonitor", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--code", action="append", required=True)
    parser.add_argument("--quote-port", type=int, default=9001)
    parser.add_argument("--query-port", type=int, default=3997)
    args = parser.parse_args()
    # 接受现有 WT 配置中的 basefiles 对象；其中的相对路径基于该文件目录。
    base = json.loads(args.basefiles.read_text(encoding="utf-8-sig"))["basefiles"]
    def absolute(name):
        return str((args.basefiles.parent / name).resolve(strict=True))
    base = {k: [absolute(n) for n in v] if isinstance(v, list) else absolute(v)
            for k, v in base.items() if k in ("commodity", "contract", "holiday", "session")}
    if set(base) != {"commodity", "contract", "holiday", "session"}:
        parser.error("需要 commodity、contract、holiday 和 session 基础资料")
    client = json.loads(args.client.read_text(encoding="utf-8-sig"))
    factory, consumer = configurations(base, client, args.storage, args.code, args.statemonitor,
                                       args.quote_port, args.query_port)
    args.output.mkdir(parents=True, exist_ok=False)
    for name, value in (("factory.json", factory), ("cta-feed.json", consumer)):
        (args.output / name).write_text(json.dumps(value, ensure_ascii=True, indent=2), encoding="ascii")


if __name__ == "__main__":
    main()
