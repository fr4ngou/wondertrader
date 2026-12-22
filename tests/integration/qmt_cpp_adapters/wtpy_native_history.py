"""单 ETF，使用工程版 wtpy 验证 CTA 固定区间历史加载与缓存。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from importlib.metadata import files as wheel_files, version
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

SYMBOL = "510300.SH"
WT_CODE = "SSE.ETF.510300"
SH = timezone(timedelta(hours=8))
DAYS = tuple(
    day for i in range(120)
    if (day := date(2024, 1, 2) + timedelta(days=i)).weekday() < 5
)
BACKTEST_DAY = DAYS[-1]
WINDOW_START = DAYS[0]
WINDOW_END = BACKTEST_DAY + timedelta(days=1)
CASES = ("empty", "readonly", "disk20", "memory20", "local20")


def day_label(day):
    return int(day.strftime("%Y%m%d"))


def midnight_ms(day):
    return int(datetime.combine(day, time.min, SH).timestamp()) * 1000


def porters(engine_type, wtpy_root):
    import platform

    if os.name == "nt":
        names = {"live": "WtPorter.dll", "backtest": "WtBtPorter.dll"}
        folder = "x64" if platform.architecture()[0] == "64bit" else "x86"
    elif sys.platform == "linux":
        names = {"live": "libWtPorter.so", "backtest": "libWtBtPorter.so"}
        folder = "linux"
    else:
        raise RuntimeError("此 wtpy wheel 使用 Windows 或 Linux 的原生 Porter")
    path = (wtpy_root / "wrapper" / folder / names[engine_type]).resolve(strict=True)
    installed = {
        Path(path.locate()).resolve(): path.hash.value
        for path in wheel_files("wtpy")
        if path.hash and path.hash.mode == "sha256" and path.name == names[engine_type]
    }
    from base64 import urlsafe_b64encode
    digest = sha256(path.read_bytes())
    if installed.get(path) != urlsafe_b64encode(digest.digest()).decode().rstrip("="):
        raise ValueError("Porter 与 pip wheel 的 RECORD 摘要不符")
    return {"file": path.name, "sha256": digest.hexdigest(), "wtpy": version("wtpy")}


def native_bars(WTSBarStruct, rows):
    values = (WTSBarStruct * len(rows))()
    for bar, (day, price) in zip(values, rows):
        bar.date = day
        bar.open = bar.high = bar.low = bar.close = bar.settle = price
        bar.vol = 100
        bar.money = 100 * price
    return values


def legacy_loader_type():
    """固定日线窗口仅用于验证 WT 传统回调和自动转储的兼容性。"""
    from wtpy import WTSBarStruct
    from wtpy.ExtModuleDefs import BaseExtDataLoader

    class LegacyDailyLoader(BaseExtDataLoader):
        def __init__(self, source, start, end, *, as_of):
            super().__init__()
            self.source, self.start, self.end, self.as_of = source, start, end, as_of
            self.failures = {}

        def load_final_his_bars(self, code, period, feeder):
            return self.load_raw_his_bars(code, period, feeder)

        def load_raw_his_bars(self, code, period, feeder):
            if period != 'd1':
                return False
            result = self.source.query(code, period, self.start, self.end, as_of=self.as_of, verify=True)
            if not result.complete:
                self.failures[code, period] = result.gaps
                return False
            self.failures.pop((code, period), None)
            if not result.bars:
                return False
            bars = native_bars(WTSBarStruct, [(day_label(bar.time.date()), bar.close) for bar in result.bars])
            return feeder(bars, len(bars)) is not False

    return LegacyDailyLoader


def run_worker(args):
    import shutil
    import grpc
    import wtpy
    from wtpy import BaseCtaStrategy, EngineType, WTSBarStruct, WtBtEngine, WtEngine
    from wtpy.wrapper.WtDtHelper import WtDataHelper
    from qmt.proxy.v1 import history_pb2_grpc, reference_pb2_grpc

    sys.path.insert(0, str(args.repo / 'src' / 'QmtAdapters'))
    from history.bars import HistorySource

    proof = porters(args.engine, Path(wtpy.__file__).parent)
    storage = Path.cwd() / "storage"
    storage.mkdir()
    if args.case in ("disk20", "local20"):
        # 文件包含直到回放当天收盘的 20 根。价格用 8 元区别于 RPC 的 4 元。
        path = storage / "his" / "day" / "SSE" / "510300.dsb"
        path.parent.mkdir(parents=True)
        values = native_bars(WTSBarStruct, [(day_label(day), 8.) for day in DAYS[-20:]])
        helper = WtDataHelper()
        if not helper.store_bars(str(path), values, len(values), "d"):
            raise RuntimeError("写入 20 根本地 DSB 失败")
        if len(helper.read_dsb_bars(str(path))) != 20:
            raise RuntimeError("回读 DSB 的本地日线数量不符")

    BaseLoader = legacy_loader_type()

    class Loader(BaseLoader):
        def __init__(self, source):
            self.calls = []
            # 回测初始化时尚未到收盘；预载需要多供回放当天一根。
            begin = DAYS[-21 if args.engine == 'backtest' else -20] if args.case == 'memory20' else WINDOW_START
            super().__init__(source, datetime.combine(begin, time.min, SH),
                             datetime.combine(WINDOW_END, time.min, SH),
                             as_of=datetime.combine(BACKTEST_DAY, time(15), SH))

        def load_raw_his_bars(self, code, period, feeder):
            self.calls.append(dict(code=code, period=period, start=self.start.isoformat()))
            return super().load_raw_his_bars(code, period, feeder)

    class HistoryProbe(BaseCtaStrategy):
        def __init__(self, loader):
            super().__init__("etf_history_probe")
            self.loader = loader
            self.reads = []
            self.errors = []
            self.finished = False
            self.fallback = None
            self.missing_symbol_rows = None

        def read(self, context, count, *, main=False, phase="init"):
            before = len(self.loader.calls)
            bars = context.stra_get_bars(WT_CODE, "d1", count, isMain=main)
            rows = [] if bars is None else bars.ndarray
            self.reads.append(dict(phase=phase, requested=count, returned=len(rows),
                                   day=context.stra_get_date(),
                                   first_day=int(rows[0]["date"]) if len(rows) else None,
                                   last_day=int(rows[-1]["date"]) if len(rows) else None,
                                   closes=sorted({float(row["close"]) for row in rows}),
                                   loader_calls=len(self.loader.calls)-before))

        def on_init(self, context):
            try:
                if args.case == "memory20":
                    self.read(context, 20, main=True)
                    self.loader.start = datetime.combine(WINDOW_START, time.min, SH)
                    self.read(context, 60)
                    cutoff = datetime.combine(BACKTEST_DAY, time(9, 30) if backtest else time(15), SH)
                    result = self.loader.source.get_bars(
                        context, WT_CODE, 'd1', 60, history_start=self.loader.start, as_of=cutoff)
                    self.fallback = dict(source=result.source, complete=result.complete,
                                         count=len(result.bars), last_day=day_label(result.bars[-1].time.date()))
                else:
                    self.read(context, 60, main=True)
                    if args.case in ('empty', 'readonly'):
                        # 相同的第二只 ETF 在两个用例均缺最后一根，两次使用独立的 WT 存储。
                        bars = context.stra_get_bars('SSE.ETF.510050', 'd1', 60)
                        self.missing_symbol_rows = 0 if bars is None else len(bars.ndarray)
            except Exception as error:
                self.errors.append(str(error))

        def on_calculate(self, context):
            if args.engine == "backtest":
                try:
                    self.read(context, 60, phase="close")
                except Exception as error:
                    self.errors.append(str(error))

        def on_backtest_end(self, context):
            self.finished = True

    base = args.repo / "tests" / "integration" / "qmt_cpp_adapters" / "fixtures" / "native_history"
    files = {key: str(base / name) for key, name in (
        ("commodity", "commodities.json"), ("contract", "contracts.json"),
        ("session", "sessions.json"), ("holiday", "holidays.json"))}
    backtest = args.engine == "backtest"
    log_dir = args.repo / "dist" / ("WtBtRunner" if backtest else "WtRunnerCta")
    log_name = "logcfgbt.yaml" if backtest else "logcfg.yaml"
    shutil.copyfile(log_dir / log_name, log_name)

    with grpc.insecure_channel(args.endpoint) as channel:
        sdk = SimpleNamespace(history=history_pb2_grpc.HistoryServiceStub(channel),
                              reference=reference_pb2_grpc.ReferenceDataServiceStub(channel), timeout=5)
        loader = Loader(HistorySource(sdk))
        strategy = HistoryProbe(loader)
        engine_type = WtBtEngine if backtest else WtEngine
        engine = engine_type(EngineType.ET_CTA, logCfg=log_name)
        if args.case != "local20":
            engine.set_extended_data_loader(loader)
        if backtest:
            config = dict(env=dict(mocker="cta"), replayer=dict(
                basefiles=files, fees=str(base / "fees.json"), path=str(storage)))
            engine.init_with_config(str(base), config)
            day = day_label(BACKTEST_DAY) * 10000
            engine.configBacktest(day + 930, day + 1500)
            engine.configBTStorage(mode="wtp", path=str(storage))
            engine.commitBTConfig()
            engine.set_cta_strategy(strategy)
            engine.run_backtest(bAsync=False)
            engine.release_backtest()
        else:
            config = dict(basefiles=files, data=dict(store=dict(module="WtDataStorage", path=str(storage))),
                          env=dict(name="cta", mode="product", product=dict(session="SD0930")),
                          parsers=[], traders=[], executers=[])
            Path("config.json").write_text(json.dumps(config), encoding="ascii")
            engine.init(str(base), "config.json")
            engine.commitConfig()
            engine.add_cta_strategy(strategy)
            engine.run(True)
        read_at_close = any(read["phase"] == "close" for read in strategy.reads)
        if (strategy.errors or not strategy.reads
                or backtest and (not strategy.finished or not read_at_close)):
            raise RuntimeError(dict(strategy=strategy.errors, reads=strategy.reads))

    proof.update(reads=strategy.reads, loader_calls=loader.calls, fallback=strategy.fallback,
                 missing_symbol_rows=strategy.missing_symbol_rows, loader_failed=bool(loader.failures))
    Path("worker.json").write_text(json.dumps(proof, indent=2), encoding="ascii")
    # 原版在线 ticker 仍在运行。结束这个只读测试子进程，避免 Windows DLL 卸载时回调 Python。
    if not backtest:
        if os.name == "nt":
            import ctypes
            ctypes.windll.kernel32.TerminateProcess(ctypes.c_void_p(-1), 0)
        os._exit(0)


def verify_missing_bars(loader_type, result_type):
    cutoff = datetime.combine(BACKTEST_DAY, time(15), SH)
    # 替身明确给出少量可读数据及覆盖缺口。feeder 若被调用，部分数据会进入原版 WT 缓存。
    source = SimpleNamespace(query=lambda *args, **kwargs: result_type(
        (object(),), 'qmt', False, gaps=((123, 456),)))
    loader = loader_type(source, start=cutoff.replace(hour=0), end=cutoff, as_of=cutoff)
    def fail_if_cached(*_args):
        raise AssertionError('partial history must never be passed to WT')
    assert not loader.load_raw_his_bars(WT_CODE, 'd1', fail_if_cached)
    assert (WT_CODE, 'd1') in loader.failures


def run_suite(args):
    import grpc

    generated = args.output / "sdk"
    args.output.mkdir(parents=True, exist_ok=False)
    subprocess.run([sys.executable, "-B", str(args.repo / "src/QmtAdapters/proxy/generate.py"),
                    "--output", str(generated)], check=True)
    sys.path.insert(0, str(generated))
    from qmt.proxy.v1 import history_pb2 as pb, history_pb2_grpc, reference_pb2, reference_pb2_grpc
    sys.path.insert(0, str(args.repo / 'src/QmtAdapters'))
    from history.bars import HistoryResult
    from history.wtpy_loader import QmtHistoryLoader
    verify_missing_bars(QmtHistoryLoader, HistoryResult)

    class Mock(history_pb2_grpc.HistoryServiceServicer, reference_pb2_grpc.ReferenceDataServiceServicer):
        def __init__(self):
            self.requests = []
            self.download = True

        def GetTradingDays(self, request, context):
            assert request.exchange == 'SH'
            return reference_pb2.TradingDays(
                days=[day_label(day) for day in DAYS if request.first_day <= day_label(day) <= request.last_day])

        def QueryBars(self, request, context):
            query = request
            if (query.instrument.stock_code not in (SYMBOL, "510050.SH") or request.period != pb.BAR_PERIOD_DAY
                    or request.adjustment != pb.ADJUSTMENT_RAW):
                context.abort(grpc.StatusCode.INVALID_ARGUMENT, "mock expects unadjusted ETF daily bars")
            low, high = query.range.start_ms, query.range.end_ms
            result = pb.QueryBarsResponse()
            if context is not None:
                context.set_trailing_metadata((('x-qmt-bars-wire', 'bars-protobuf-v2'),
                                               ('x-qmt-as-of-ms', str(request.as_of_ms))))
            for day in DAYS:
                timestamp = midnight_ms(day)
                if low <= timestamp < high:
                    if query.instrument.stock_code == "510050.SH" and day == BACKTEST_DAY and not self.download:
                        continue
                    result.bars.add(time=timestamp // 1000,
                                    open=4, high=4, low=4, close=4, volume=100, amount=400)
            self.requests.append(dict(symbol=query.instrument.stock_code, download=self.download,
                                      start_ms=low, end_ms=high, returned=len(result.bars)))
            return result

    with ThreadPoolExecutor(max_workers=2) as executor:
        service = Mock()
        server = grpc.server(executor)
        history_pb2_grpc.add_HistoryServiceServicer_to_server(service, server)
        reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server(service, server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        try:
            results = []
            for engine in ("live", "backtest"):
                for case in CASES:
                    directory = args.output / f"{engine}-{case}"
                    directory.mkdir()
                    call_start = len(service.requests)
                    service.download = case != 'readonly'
                    with (directory / "run.log").open("w", encoding="utf-8") as log:
                        outcome = subprocess.run(
                            [sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                             "--repo", str(args.repo), "--output", str(args.output),
                             "--engine", engine, "--case", case, "--endpoint", f"127.0.0.1:{port}"],
                            stdout=log, stderr=subprocess.STDOUT, cwd=directory, timeout=30)
                    if outcome.returncode:
                        raise RuntimeError(f"{engine}/{case} failed: see {directory / 'run.log'}")
                    worker = json.loads((directory / "worker.json").read_text(encoding="ascii"))
                    requests = service.requests[call_start:]
                    report = dict(engine=engine, case=case, rpc=requests, **worker)
                    verify_probe(report)
                    results.append(report)
                    (args.output / "results.json").write_text(json.dumps(results, indent=2), encoding="ascii")
                    print(engine, case, worker["reads"], f"QueryBars={len(requests)}", flush=True)
        finally:
            server.stop(0).wait(timeout=5)


def verify_probe(report):
    """验证探针确实读到相应的来源和窗口，仍保留首次及重复请求的真实行为。"""
    reads = report["reads"]
    fallback = report['fallback']
    if len(report["rpc"]) != len(report["loader_calls"]) + int(fallback is not None):
        raise ValueError("加载器调用与 mock RPC 记录不一致")
    if report['case'] in ('empty', 'readonly'):
        download = report['case'] == 'empty'
        assert any(call['symbol'] == '510050.SH' for call in report['rpc'])
        assert all(call['download'] == download for call in report['rpc'])
        assert report['missing_symbol_rows'] == (60 if download else 0)
        assert report['loader_failed'] == (not download)
    if report["case"] in ("empty", "readonly") and (
            not report["rpc"] or reads[0]["returned"] != 60 or reads[0]["closes"] != [4.0]):
        raise ValueError("空盘用例没有返回来自 mock 的 60 根日线")
    if report["case"] == "memory20" and (reads[0]["returned"] != 20 or not reads[0]["loader_calls"]):
        raise ValueError("内存用例未通过原生加载器读到 20 根可见历史")
    if report['case'] == 'memory20':
        last = DAYS[-2] if report['engine'] == 'backtest' else DAYS[-1]
        if fallback != dict(source='qmt', complete=True, count=60, last_day=day_label(last)):
            raise ValueError(f'WT short-cache fallback failed: {fallback}')
    if report["case"] == "local20":
        assert not report["rpc"] and not report["loader_calls"]
        assert reads[-1]["returned"] == 20 and reads[-1]["closes"] == [8.0]
    if report["case"] == "disk20" and not (0 < reads[-1]["returned"] <= 60):
        raise ValueError("磁盘用例没有读出可见的日线")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent / "../../..")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--engine", choices=("live", "backtest"), help=argparse.SUPPRESS)
    parser.add_argument("--case", choices=CASES, help=argparse.SUPPRESS)
    parser.add_argument("--endpoint", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.repo = args.repo.resolve(strict=True)
    args.output = args.output.resolve()
    if args.engine:
        if not args.case or not args.endpoint or not args.endpoint.startswith("127.0.0.1:"):
            parser.error("隔离运行只接受本机 mock 地址")
        sys.path.insert(0, str(args.output / "sdk"))
        run_worker(args)
    else:
        run_suite(args)


if __name__ == "__main__":
    main()
