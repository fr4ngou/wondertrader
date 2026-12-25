"""CLI entry point for ``python -m strategies.screener``."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from ..wtdtservo import WtDtServoContext, load_universe
from . import list_screeners, run_pipeline


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m strategies.screener",
        description="Run registered screeners against WtDtServo local storage.",
    )
    parser.add_argument("--list", action="store_true", help="List registered screeners")
    parser.add_argument("--screeners", default="", help="Comma-separated screener names to chain")
    parser.add_argument("--storage", default=None, help="Path to storage/history directory")
    parser.add_argument("--adjfactor", default=None, help="Path to adjfactors.json")
    parser.add_argument("--commodities", default=None, help="Path to commodities.json")
    parser.add_argument("--contracts", default=None, help="Path to contracts.json")
    parser.add_argument("--sessions", default=None, help="Path to sessions.json")
    parser.add_argument("--holidays", default=None, help="Path to holidays.json")
    parser.add_argument("--log", default=None, help="Path to WtDtServo logcfg.yaml")
    parser.add_argument("--codes", default=None, help="Comma-separated standard codes")
    parser.add_argument("--universe-file", default=None, help="Path to newline-delimited universe file")
    parser.add_argument("--date", type=int, default=0, help="Trading date (YYYYMMDD)")
    parser.add_argument("--end-time", type=int, default=0, help="End time cutoff for WtDtServo")
    parser.add_argument("--period", default="d1", help="Bar period (default: d1)")
    parser.add_argument("--adjust", default="hfq", help="Adjust mode: hfq | qfq | none")
    parser.add_argument("--top", type=int, default=0, help="Keep top N results (0 = all)")
    parser.add_argument("--exclude-today", action="store_true", help="Exclude unclosed current-day bar")
    parser.add_argument("--params", default=None, help="JSON object of flat or per-screener params")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list:
        screeners = [
            {"name": s.name, "description": s.description}
            for s in list_screeners()
        ]
        if args.json:
            print(json.dumps(screeners, ensure_ascii=False, indent=2))
        else:
            for item in screeners:
                print(f"{item['name']}\t{item['description']}")
        return 0

    screener_names = [s.strip() for s in args.screeners.split(",") if s.strip()]
    if not screener_names:
        parser.error("--screeners is required unless --list is given")

    params: dict[str, Any] | None = None
    if args.params:
        parsed = json.loads(args.params)
        if not isinstance(parsed, dict):
            parser.error("--params must be a JSON object")
        params = parsed

    universe = load_universe(
        codes=args.codes,
        contracts_path=args.contracts,
        universe_file=args.universe_file,
    )
    if not universe:
        parser.error("universe is empty; provide --codes, --contracts, or --universe-file")

    ctx = WtDtServoContext(
        storage_path=args.storage,
        adjfactor_path=args.adjfactor,
        commodities_path=args.commodities,
        contracts_path=args.contracts,
        sessions_path=args.sessions,
        holidays_path=args.holidays,
        log_cfg=args.log,
        trade_date=args.date,
        end_time=args.end_time,
    )

    picks = run_pipeline(
        screener_names,
        ctx,
        universe,
        period=args.period,
        adjust=args.adjust,
        top_n=args.top,
        exclude_current_day=args.exclude_today,
        params=params,
    )
    if args.json:
        print(json.dumps([p.to_dict() for p in picks], ensure_ascii=False, indent=2))
    else:
        for p in picks:
            print(f"{p.code}\t{p.score:.4f}\t{p.reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
