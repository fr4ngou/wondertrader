"""原版独立CLI；只在显式新路径保存输入与报告。"""

import argparse
import json
from pathlib import Path
import sqlite3

from .reference import MAX_BYTES, canonical, export_database, run_reference


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="原版共振 wtpy 回测与上游信号核对")
    sub = parser.add_subparsers(dest="command", required=True)
    replay = sub.add_parser("run", help="用 wtpy 回放冻结信号，输出原生资金和成交")
    replay.add_argument("--input", required=True, type=Path, help="冻结的 guanheng.original-native-replay-input.v1")
    replay.add_argument("--basefiles", required=True, type=Path, help="五份 WT 基础资料目录")
    replay.add_argument("--built-porter", required=True, type=Path, help="与本环境加载库核对的 WtBtPorter")
    replay.add_argument("--log", required=True, type=Path, help="WT 日志配置")
    replay.add_argument("--output", required=True, type=Path, help="全新回测目录")
    replay.add_argument("--archive-root", type=Path, help="可选的观衡公开归档根目录")
    export = sub.add_parser("export", help="只读冻结原SQLite业务字段")
    export.add_argument("--database", type=Path, required=True)
    export.add_argument("--codes", help="逗号分隔原六位代码；默认原组合九证券")
    export.add_argument("--output", type=Path, required=True)
    prepare = sub.add_parser("prepare", help="将冻结快照和参考信号合成为 wtpy 日线现金执行输入")
    prepare.add_argument("--input", type=Path, required=True, help="export 的源快照")
    prepare.add_argument("--reference-report", type=Path, required=True, help="reference 的输出")
    prepare.add_argument("--output", type=Path, required=True)
    run = sub.add_parser("reference", help="运行固定上游源码，产生供核对的信号和组合")
    run.add_argument("--source", type=Path, required=True)
    run.add_argument("--input", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--timeout-seconds", type=float, default=120)
    args = parser.parse_args(argv)
    if args.command == "run":
        from .wtpy_replay import run_backtest

        return run_backtest(args)
    try:
        if args.output.exists():
            raise ValueError("输出路径已存在，请指定新文件")
        if args.command == "export":
            options = {"codes": tuple(args.codes.split(","))} if args.codes else {}
            value = export_database(args.database, **options)
        elif args.command == "prepare":
            from guanheng_wt_runtime.original_native_contracts import MAX_BYTES as REPORT_BYTES, build_input
            from guanheng_wt_runtime.strategy_replay_facts import _native_json

            if args.input.stat().st_size > MAX_BYTES or args.reference_report.stat().st_size > REPORT_BYTES:
                raise ValueError("快照或参考报告超过回放输入预算")
            value = build_input(_native_json(args.input.read_bytes()), _native_json(args.reference_report.read_bytes()))
        else:
            if args.input.stat().st_size > MAX_BYTES:
                raise ValueError("输入超过32MiB")
            value = run_reference(args.source, json.loads(args.input.read_text(encoding="utf-8")), args.timeout_seconds)
        # 独占创建，避免覆盖并行任务或原始数据；失败文件不作为完成报告。
        content = canonical(value)
        with args.output.open("xb") as stream:
            stream.write(content)
        print(json.dumps({"status": "complete", "output": str(args.output), "schema": value["schema"]}, ensure_ascii=False))
    except sqlite3.Error:
        print(json.dumps({"status": "failed", "error": "原SQLite结构或读取失败"}, ensure_ascii=False))
        return 1
    except (OSError, ValueError, TimeoutError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
