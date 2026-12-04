"""用本地冻结归档提供只读日线，在同一台电脑运行八 ETF 的原生 wtpy 回测。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import grpc
from proxy.identity import credentials
from proxy.services import Services, SH
from qmt.proxy.v1 import history_pb2_grpc
from shm.channel import SourceError

from run_archive import inspect_archive


class ArchiveHistory:
    """从冻结输入读取未复权日线，向现有分页服务提供以份为单位的成交量。"""

    def __init__(self, archive, dates):
        value = json.loads((archive / "input.json").read_bytes())
        multiplier = {"share": 1, "lot": 100}[value.get("volume_unit", "share")]
        self.days = [int(day.strftime("%Y%m%d")) for day in dates]
        self.bars = {}
        for row in value["request"]["history"]["observations"]:
            day = datetime.strptime(row["trade_date"], "%Y-%m-%d").replace(tzinfo=SH)
            shares = Decimal(str(row["volume"])) * multiplier
            if not shares.is_finite() or shares < 0 or shares != shares.to_integral_value():
                raise ValueError(f"{row['symbol']} {day.date()} 成交量不能转换为整数份")
            bar = {field: row[field] for field in ("open", "high", "low", "close", "amount")}
            bar.update(volume=int(shares), trading_day=int(day.strftime("%Y%m%d")),
                       start_ms=int(day.timestamp()) * 1000)
            self.bars.setdefault(row["symbol"], []).append(bar)
        for rows in self.bars.values():
            rows.sort(key=lambda bar: bar["start_ms"])

    def call(self, operation, args, deadline):
        if operation == "GetTradingDays":
            return {"days": [day for day in self.days if args["first_day"] <= day <= args["last_day"]]}
        if operation == "QueryAdjustmentFactors":
            # Porter 初始化会查询因子。WT 回放原价，策略的复权分析另读冻结输入。
            return []
        if operation != "QueryBars" or (args["period"], args["adjustment"]) != ("1d", "none"):
            raise SourceError("UNIMPLEMENTED")
        if args["code"] not in self.bars:
            raise SourceError("NOT_FOUND")
        return [bar for bar in self.bars[args["code"]] if args["start_ms"] <= bar["start_ms"] < args["end_ms"]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path, help="含 input.json 和 WT 基础资料的目录")
    parser.add_argument("--wt-python", required=True, type=Path, help="安装策略依赖和 wtpy 的解释器")
    parser.add_argument("--built-porter", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--archive-root", type=Path)
    parser.add_argument("--decision-days", type=int, help="默认回放首个预热日之后的全部交易日")
    parser.add_argument("--site", type=Path, help="Windows 私有 wtpy 包的父目录")
    parser.add_argument("--dll-dir", action="append", default=[], type=Path, help="Windows 的依赖 DLL 目录")
    args = parser.parse_args()
    if sys.platform != "win32" and (args.site or args.dll_dir):
        parser.error("--site 和 --dll-dir 仅用于 Windows wtpy 启动器")
    _, dates = inspect_archive(args.archive)
    count = len(dates) - 1 if args.decision_days is None else args.decision_days
    if not 1 <= count < len(dates):
        parser.error(f"--decision-days 应在 1 到 {len(dates) - 1} 之间")
    source = ArchiveHistory(args.archive, dates)
    demo = Path(__file__).resolve().parent
    log = demo.parents[1] / "dist/WtBtRunner/logcfgbt.yaml"
    with TemporaryDirectory() as temporary, ThreadPoolExecutor() as pool:
        directory = Path(temporary)
        files = {}
        client_id = str(uuid4())
        fingerprint = credentials(files.__setitem__, client_id)
        for name in ("client.pem", "client.key", "ca.pem"):
            (directory / name).write_bytes(files[name])
        tls = grpc.ssl_server_credentials([(files["server.key"], files["server.pem"])],
                                          files["ca.pem"], require_client_auth=True)
        service = Services(source, dict(source_id="local-archive", workers=1, page_size=256,
                                        max_page_tokens=64, page_ttl_seconds=300, rpc_timeout_seconds=30,
                                        clients={fingerprint: {"client_id": client_id}}))
        server = grpc.server(pool)
        history_pb2_grpc.add_HistoryServiceServicer_to_server(service, server)
        port = server.add_secure_port("127.0.0.1:0", tls)
        proxy = dict(endpoint=f"127.0.0.1:{port}", ca_file=str(directory / "ca.pem"),
                     cert_file=str(directory / "client.pem"), key_file=str(directory / "client.key"),
                     timeout_ms=30000)
        loader = directory / "loader.json"
        loader.write_text(json.dumps(dict(source="qmt_proxy", proxy=proxy)), encoding="utf-8")
        command = [args.wt_python, "-B"]
        if sys.platform == "win32":
            command.extend([demo.parents[1] / "src/QmtAdapters/wtpy_windows.py", "--porter", args.built_porter])
            if args.site:
                command.extend(["--site", args.site])
            for path in args.dll_dir:
                command.extend(["--dll-dir", path])
        command.extend([demo / "run_archive.py", "--archive", args.archive,
                   "--built-porter", args.built_porter, "--loader", loader, "--log", log,
                   "--history-origin", "local_archive", "--decision-days", str(count), "--output", args.output])
        if args.archive_root:
            command.extend(["--archive-root", args.archive_root])
        print("本地日线来源", (args.archive / "input.json").resolve(), flush=True)
        server.start()
        try:
            return subprocess.run(command).returncode
        finally:
            server.stop(0).wait()


if __name__ == "__main__":
    raise SystemExit(main())
