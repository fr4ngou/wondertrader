"""复用已冻结的八 ETF 回放输入和同一批基础资料，在当前 QMT 后端独立重跑。"""
import argparse
from datetime import date, datetime, time, timedelta, timezone
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def inspect_archive(archive):
    value = json.loads((archive / "input.json").read_bytes())
    request = value["request"]
    raw = request["history"]["observations"]
    indexed = {(row["symbol"], row["trade_date"]) for row in raw}
    adjusted = [bar["observation"] for bar in request["analysis"]["bars"]]
    if len(indexed) != len(raw) or len(adjusted) != len(raw) or indexed != {
            (row["symbol"], row["trade_date"]) for row in adjusted}:
        raise ValueError("冻结原价与分析价格的证券、日期不逐一匹配")
    symbols = sorted({s for s, _ in indexed})
    if len(symbols) != 8 or "510300.SH" not in symbols:
        raise ValueError("此入口需要八 ETF 策略及沪深 300 调度证券")
    dates = sorted(date.fromisoformat(day) for s, day in indexed if s == "510300.SH")
    if len(dates) < 2 or dates[-1].isoformat() != request["analysis"]["basis_date"]:
        raise ValueError("缺少连续回放的起止日期或基准日")
    counts = {field: sum(row.get(field) is not None for row in raw) for field in (
        "shares_delta_yi", "share_probability", "turnover_percentile", "margin_percentile")}
    report = dict(first_day=dates[0].isoformat(), last_day=dates[-1].isoformat(),
                  schedule_dates=len(dates), symbols=symbols, raw_rows=len(raw), adjusted_rows=len(adjusted),
                  auxiliary_non_null_rows=counts, volume_unit=value.get("volume_unit", "share"))
    return report, dates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True, help="含 input.json 与五个 WT 基础文件的原回放目录")
    parser.add_argument("--inspect-only", action="store_true", help="只显示日期、数量与辅助来源覆盖")
    parser.add_argument("--loader", type=Path, help="已验通的 QMT 历史 loader.json")
    parser.add_argument("--built-porter", type=Path, help="与此 wtpy 环境一致的 WtBtPorter")
    parser.add_argument("--log", type=Path, help="WT logcfgbt.yaml")
    parser.add_argument("--output", type=Path, help="将要创建的全新结果目录")
    parser.add_argument("--archive-root", type=Path, help="可选，观衡回测归档的发布根目录")
    parser.add_argument("--decision-days", type=int, help="只回放最后若干个调度日；沿用完整冻结历史预热")
    parser.add_argument("--history-origin", choices=("qmt_terminal", "local_archive", "unspecified"),
                        default="unspecified", help="声明本次历史端点后面的行情来源")
    args = parser.parse_args()
    archive = args.archive.resolve(strict=True)
    report, dates = inspect_archive(archive)
    print(json.dumps(report, ensure_ascii=True), flush=True)
    if args.inspect_only:
        return
    if not (args.loader and args.built_porter and args.log and args.output):
        parser.error("运行回测需要 --loader、--built-porter、--log 和 --output")
    if args.decision_days is not None and not 1 <= args.decision_days <= len(dates) - 1:
        parser.error("--decision-days 需位于归档的可回放交易日内，第一日留作引擎预热")
    if sys.platform == "win32" and globals().get("_wt_preloaded_build") != args.built_porter.resolve():
        parser.error("Windows 归档回放请通过 wtpy_windows.py 启动，--porter 与 --built-porter 指定同一构建")
    from run_backtest import run
    config = {"env": {"mocker": "cta"}, "replayer": {"basefiles": {
        role: str((archive / (name + ".json")).resolve(strict=True)) for role, name in
        (("session", "sessions"), ("commodity", "commodities"), ("contract", "contracts"), ("holiday", "holidays"))
    }, "fees": str((archive / "fees.json").resolve(strict=True))}}
    loader = json.loads(args.loader.read_text(encoding="utf-8-sig"))
    if loader.get("source") != "qmt_proxy":
        parser.error("历史后端需要 source=qmt_proxy")
    zone = timezone(timedelta(hours=8))
    first = dates[-args.decision_days] if args.decision_days else dates[1]
    # 历史查询包含冻结的预热数据；调度窗口仅决定从哪一天交付策略收盘。
    symbols = report["symbols"]
    loader.update(symbols=[{"SH": "SSE", "SZ": "SZSE"}[s[-2:]] + ".ETF." + s[:6] for s in symbols],
                  window_start_ms=int(datetime.combine(dates[0], time(), zone).timestamp()) * 1000,
                  window_end_ms=int(datetime.combine(dates[-1] + timedelta(days=1), time(), zone).timestamp()) * 1000,
                  allow_download_if_missing=False)
    with TemporaryDirectory() as directory:
        config_file = Path(directory) / "replay.json"
        loader_file = Path(directory) / "loader.json"
        config_file.write_text(json.dumps(config), encoding="utf-8")
        loader_file.write_text(json.dumps(loader), encoding="utf-8")
        run(argparse.Namespace(config=config_file, loader=loader_file, retained=archive / "input.json",
                               start=int(first.strftime("%Y%m%d")) * 10000 + 930,
                               end=int(dates[-1].strftime("%Y%m%d")) * 10000 + 1500,
                               built_porter=args.built_porter, log=args.log, output=args.output, archive_root=args.archive_root,
                               source_bars=None, callback_diagnostic=False, history_origin=args.history_origin))


if __name__ == "__main__":
    main()
