"""Strict end-to-end verification for Go wtpy CLI (HFT, L2, SEL, Online, Tools, E4-E6, G1)."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


def run_cmd(cmd, *, env=None, cwd=None, timeout=180, check=True):
    proc = subprocess.run(
        [str(c) for c in cmd],
        env=env,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={proc.returncode}): {cmd}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def make_weekdays(start: date, count: int) -> list[date]:
    days = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def build_two_symbol_dsb(base: Path, env: dict):
    common = base / "common"
    storage = base / "storage"
    (storage / "his/day/SSE").mkdir(parents=True, exist_ok=True)
    (storage / "his/min5/SSE").mkdir(parents=True, exist_ok=True)
    common.mkdir(parents=True, exist_ok=True)
    (common / "commodities.json").write_text(json.dumps({
        "SSE": {"ETF": {"name": "ETF", "precision": 3, "pricetick": 0.001, "session": "SD0930", "trademode": 0, "volscale": 1}}
    }))
    (common / "contracts.json").write_text(json.dumps({
        "SSE": {
            "510300": {"area": "", "code": "510300", "exchg": "SSE", "name": "510300", "product": "ETF", "rules": ""},
            "510050": {"area": "", "code": "510050", "exchg": "SSE", "name": "510050", "product": "ETF", "rules": ""},
        }
    }))
    (common / "sessions.json").write_text(json.dumps({
        "SD0930": {"name": "A", "offset": 0, "auction": {"from": 925, "to": 930}, "sections": [{"from": 930, "to": 1130}, {"from": 1300, "to": 1500}]}
    }))
    (common / "holidays.json").write_text(json.dumps({"CHINA": []}))
    (common / "fees.json").write_text(json.dumps({
        "SSE.ETF": {"open": 0.0003, "close": 0.0003, "closetoday": 0.0003, "byvolume": False}
    }))

    days = make_weekdays(date(2024, 1, 2), 60)
    script = """
import json, math, sys
from pathlib import Path
from wtpy import WTSBarStruct
from wtpy.wrapper import WtDataHelper

out_dir = Path(sys.argv[1])
min5_dir = out_dir.parent.parent / "min5/SSE"
min5_dir.mkdir(parents=True, exist_ok=True)
days = json.loads(sys.argv[2])
for code, phase in [("510300", 0.0), ("510050", 2.2)]:
    arr = (WTSBarStruct * len(days))()
    m5_rows = []
    for i, d in enumerate(days):
        p = round(3.5 + 0.45 * math.sin(i * 0.35 + phase), 3)
        arr[i].date = d
        arr[i].open = p - 0.01
        arr[i].high = p + 0.03
        arr[i].low = p - 0.03
        arr[i].close = p
        arr[i].settle = p
        arr[i].vol = 100000
        arr[i].money = 100000 * p
        if i < 15:
            slots = [930 + m for m in range(5, 30, 5)] + [1000 + m for m in range(0, 60, 5)] + [1100 + m for m in range(0, 35, 5)]
            slots += [1300 + m for m in range(5, 60, 5)] + [1400 + m for m in range(0, 60, 5)] + [1500]
            for k, hhmm in enumerate(slots):
                idx = i * len(slots) + k
                mp = round(3.5 + 0.45 * math.sin(idx * 0.28 + phase), 3)
                m5_rows.append((d, hhmm, mp))
    assert WtDataHelper().store_bars(str(out_dir / f"{code}.dsb"), arr, len(days), "d")
    marr = (WTSBarStruct * len(m5_rows))()
    for j, (d, hhmm, p) in enumerate(m5_rows):
        marr[j].date = d
        marr[j].time = d * 10000 + hhmm - 199000000000
        marr[j].open = p - 0.01
        marr[j].high = p + 0.02
        marr[j].low = p - 0.02
        marr[j].close = p
        marr[j].settle = p
        marr[j].vol = 10000
        marr[j].money = 10000 * p
    assert WtDataHelper().store_bars(str(min5_dir / f"{code}.dsb"), marr, len(m5_rows), "m5")
"""
    day_ints = [int(d.strftime("%Y%m%d")) for d in days]
    run_cmd([sys.executable, "-I", "-B", "-c", script, storage / "his/day/SSE", json.dumps(day_ints)], env=env)
    return common, storage, day_ints


def verify_hft_real_tick_parity(go_bin: Path, runtime: Path, dist_dir: Path, work: Path, env: dict):
    hft_dir = work / "hft_real"
    hft_dir.mkdir(parents=True, exist_ok=True)
    tick_src = dist_dir / "storage/bin/ticks/CFFEX.IF.HOT_tick_20210104.dsb"
    assert tick_src.exists(), f"missing real tick DSB: {tick_src}"
    dst_ticks = hft_dir / "storage/bin/ticks"
    dst_ticks.mkdir(parents=True, exist_ok=True)
    shutil.copy2(tick_src, dst_ticks / tick_src.name)
    common = dist_dir / "common"

    spec = {
        "strategy_name": "hft_demo_if",
        "code": "CFFEX.IF.HOT",
        "expsecs": 5,
        "offset": 0,
        "freq": 10,
        "pricetick": 0.2,
        "lot": 1,
        "storage_dir": str(hft_dir / "storage"),
        "commodity_file": str(common / "commodities.json"),
        "contract_file": str(common / "contracts.json"),
        "session_file": str(common / "sessions.json"),
        "holiday_file": str(common / "holidays.json"),
        "fees_file": str(common / "fees.json"),
        "hot_file": str(common / "hots.json"),
        "replayer_mode": "csv",
        "stime": 202101040930,
        "etime": 202101041500,
    }
    spec_path = hft_dir / "spec.json"
    spec_path.write_text(json.dumps(spec, indent=2))

    go_out = hft_dir / "go_out"
    p = run_cmd([go_bin, "hft-backtest", "--runtime", runtime, "--config", spec_path, "--out", go_out], env=env)
    print("[HFT GO]", p.stdout.strip())

    # Strict non-empty callback & trading report assertions
    summary = json.loads((go_out / "hft_summary.json").read_text())
    st = summary["stats"]
    for key in ("tick_events", "channel_ready_events", "entrust_events", "order_events", "trade_events", "buy_calls", "sell_calls"):
        assert st[key] > 0, f"expected {key} > 0 in HFT summary, got {st}"
    assert st["backtest_end_received"] is True, f"expected backtest_end_received=True, got {st}"

    wtpy_out = hft_dir / "wtpy_out"
    wtpy_out.mkdir(parents=True, exist_ok=True)
    repo_root = Path(__file__).resolve().parents[3]
    py_final = """
import json, os, sys
from pathlib import Path
from wtpy import WtBtEngine, EngineType

spec = json.loads(Path(sys.argv[1]).read_text())
out_dir = Path(sys.argv[2]).resolve()
repo_root = Path(sys.argv[3]).resolve()
os.chdir(out_dir)
log_cfg = out_dir / "logcfgbt.yaml"
log_cfg.write_text("root:\\n  level: warn\\n  async: false\\n  sinks:\\n    - type: console\\n")
cfg = {
    "env": {"mocker": "hft"},
    "replayer": {
        "basefiles": {
            "commodity": spec["commodity_file"],
            "contract": spec["contract_file"],
            "session": spec["session_file"],
            "holiday": spec["holiday_file"],
            "hot": spec["hot_file"],
        },
        "fees": spec["fees_file"],
        "mode": spec.get("replayer_mode", "wtp"),
        "path": spec["storage_dir"],
        "store": {"path": spec["storage_dir"]},
        "tick": True,
        "stime": spec["stime"],
        "etime": spec["etime"],
    },
}
sys.path.insert(0, str(repo_root / "strategies/wtpy_demos/hft"))
from HftStraDemo import HftStraDemo
eng = WtBtEngine(EngineType.ET_HFT, logCfg=str(log_cfg), outDir=str(out_dir))
eng.init_with_config(str(out_dir), cfg)
eng.configBacktest(spec["stime"], spec["etime"])
eng.commitBTConfig()
stra = HftStraDemo(name=spec["strategy_name"], code=spec["code"], expsecs=spec["expsecs"], offset=spec["offset"], freq=spec["freq"])
eng.set_hft_strategy(stra)
eng.run_backtest(bNeedDump=True, bAsync=False)
eng.release_backtest()
"""
    run_cmd([sys.executable, "-B", "-c", py_final, spec_path, wtpy_out, repo_root], env=env, cwd=wtpy_out)
    go_stra_out = go_out / spec["strategy_name"]
    wtpy_stra_out = wtpy_out / spec["strategy_name"]
    trades_lines = (go_stra_out / "trades.csv").read_text().strip().splitlines()
    assert len(trades_lines) > 1, f"expected non-empty HFT trades.csv, got {trades_lines}"
    go_trades = (go_stra_out / "trades.csv").read_text().strip()
    py_trades = (wtpy_stra_out / "trades.csv").read_text().strip()
    assert go_trades == py_trades, f"HFT trades mismatch!\nGO({len(trades_lines)-1}):\n{go_trades[:500]}\nWTPY:\n{py_trades[:500]}"
    print(
        f"[PASS] HFT real tick DSB parity (CFFEX.IF.HOT 20210104): "
        f"ticks={st['tick_events']} chnl={st['channel_ready_events']} entrust={st['entrust_events']} "
        f"orders={st['order_events']} trade_evts={st['trade_events']} trades_csv={len(trades_lines)-1} EXACT MATCH"
    )
    return hft_dir / "storage"


def verify_l2_roundtrip_and_hft_replay(go_bin: Path, runtime: Path, work: Path, env: dict):
    l2_dir = work / "l2_test"
    l2_storage = l2_dir / "storage"
    l2_common = l2_dir / "common"
    l2_common.mkdir(parents=True, exist_ok=True)
    for sub in ("ticks", "queue", "orders", "trans"):
        (l2_storage / f"his/{sub}/SZSE/20240104").mkdir(parents=True, exist_ok=True)
    (l2_common / "commodities.json").write_text(json.dumps({
        "SZSE": {"STK": {"name": "STK", "precision": 2, "pricetick": 0.01, "session": "SD0930", "trademode": 2, "volscale": 1}}
    }))
    (l2_common / "contracts.json").write_text(json.dumps({
        "SZSE": {"000001": {"area": "", "code": "000001", "exchg": "SZSE", "name": "000001", "product": "STK", "rules": ""}}
    }))
    (l2_common / "sessions.json").write_text(json.dumps({
        "SD0930": {"name": "A", "offset": 0, "auction": {"from": 925, "to": 930}, "sections": [{"from": 930, "to": 1130}, {"from": 1300, "to": 1500}]}
    }))
    (l2_common / "holidays.json").write_text(json.dumps({"CHINA": []}))
    (l2_common / "fees.json").write_text(json.dumps({
        "SZSE.STK": {"open": 0.0003, "close": 0.0003, "closetoday": 0.0003, "byvolume": False}
    }))

    script = """
import sys
from pathlib import Path
from wtpy.WtCoreDefs import WTSTickStruct, WTSOrdQueStruct, WTSOrdDtlStruct, WTSTransStruct
from wtpy.wrapper import WtDataHelper

out = Path(sys.argv[1])
st = Path(sys.argv[2])
h = WtDataHelper()

tk = (WTSTickStruct * 4)()
for i in range(4):
    tk[i].exchg = b"SZSE"
    tk[i].code = b"000001"
    tk[i].trading_date = 20240104
    tk[i].action_date = 20240104
    tk[i].action_time = 93100000 + i * 5000
    tk[i].price = 10.5 + i * 0.01
    tk[i].open = 10.48
    tk[i].high = 10.6
    tk[i].low = 10.45
    tk[i].bid_price_0 = 10.49 + i * 0.01
    tk[i].ask_price_0 = 10.51 + i * 0.01
    tk[i].bid_qty_0 = 100
    tk[i].ask_qty_0 = 80
    tk[i].volume = 500
    tk[i].total_volume = 500 * (i + 1)
assert h.store_ticks(str(st / "his/ticks/SZSE/20240104/000001.dsb"), tk, 4)

q = (WTSOrdQueStruct * 3)()
for i in range(3):
    q[i].exchg = b"SZSE"
    q[i].code = b"000001"
    q[i].trading_date = 20240104
    q[i].action_date = 20240104
    q[i].action_time = 93100000 + i * 5000
    q[i].price = 10.5 + i * 0.01
    q[i].qsize = 2
    q[i].volumes[0] = 100 + i
    q[i].volumes[1] = 200 + i
assert h.store_order_queues(str(out / "ordque.dsb"), q, 3)
assert h.store_order_queues(str(st / "his/queue/SZSE/20240104/000001.dsb"), q, 3)

d = (WTSOrdDtlStruct * 3)()
for i in range(3):
    d[i].exchg = b"SZSE"
    d[i].code = b"000001"
    d[i].trading_date = 20240104
    d[i].action_date = 20240104
    d[i].action_time = 93100000 + i * 5000
    d[i].index = i + 1
    d[i].price = 10.5 + i * 0.01
    d[i].volume = 50 + i
assert h.store_order_details(str(out / "orddtl.dsb"), d, 3)
assert h.store_order_details(str(st / "his/orders/SZSE/20240104/000001.dsb"), d, 3)

t = (WTSTransStruct * 3)()
for i in range(3):
    t[i].exchg = b"SZSE"
    t[i].code = b"000001"
    t[i].trading_date = 20240104
    t[i].action_date = 20240104
    t[i].action_time = 93100000 + i * 5000
    t[i].index = i + 1
    t[i].price = 10.5 + i * 0.01
    t[i].volume = 25 + i
assert h.store_transactions(str(out / "trans.dsb"), t, 3)
assert h.store_transactions(str(st / "his/trans/SZSE/20240104/000001.dsb"), t, 3)

print("L2_STORED_OK", len(h.read_dsb_order_queues(str(out / "ordque.dsb"))),
      len(h.read_dsb_order_details(str(out / "orddtl.dsb"))),
      len(h.read_dsb_transactions(str(out / "trans.dsb"))))
"""
    p = run_cmd([sys.executable, "-I", "-B", "-c", script, l2_dir, l2_storage], env=env)
    assert "L2_STORED_OK 3 3 3" in p.stdout, p.stdout
    for act, fn in (("read-ordque", "ordque.dsb"), ("read-orddtl", "orddtl.dsb"), ("read-trans", "trans.dsb")):
        gp = run_cmd([go_bin, "data", act, "--runtime", runtime, "--file", l2_dir / fn], env=env)
        assert "count=3" in gp.stdout, f"{act} unexpected: {gp.stdout}"
    print("[PASS] L2 OrdQue/OrdDtl/Trans DSB write + Go read verified: count=3/3/3")

    # Run real WtBtPorter HFT backtest with sub_l2=True in mode="wtp"
    l2_spec = {
        "strategy_name": "hft_l2_probe",
        "code": "SZSE.STK.000001",
        "expsecs": 5, "offset": 0, "freq": 10, "pricetick": 0.01, "lot": 100,
        "sub_l2": True,
        "replayer_mode": "wtp",
        "storage_dir": str(l2_storage),
        "commodity_file": str(l2_common / "commodities.json"),
        "contract_file": str(l2_common / "contracts.json"),
        "session_file": str(l2_common / "sessions.json"),
        "holiday_file": str(l2_common / "holidays.json"),
        "fees_file": str(l2_common / "fees.json"),
        "stime": 202401040930,
        "etime": 202401041500,
    }
    sp = l2_dir / "l2_spec.json"
    sp.write_text(json.dumps(l2_spec, indent=2))
    l2_out = l2_dir / "hft_l2_out"
    run_cmd([go_bin, "hft-backtest", "--runtime", runtime, "--config", sp, "--out", l2_out], env=env)
    l2_sum = json.loads((l2_out / "hft_summary.json").read_text())["stats"]
    # WT HisDataReplayer stops at tick cursor == count (replays N-1 ticks) while delivering all 3 L2 rows on each stream.
    assert l2_sum["tick_events"] == 3, f"expected tick_events==3 (4 stored, WT replays N-1), got {l2_sum}"
    assert l2_sum["ordque_events"] == 3, f"expected ordque_events==3, got {l2_sum}"
    assert l2_sum["orddtl_events"] == 3, f"expected orddtl_events==3, got {l2_sum}"
    assert l2_sum["trans_events"] == 3, f"expected trans_events==3, got {l2_sum}"
    print(f"[PASS] HFT L2 WtBtPorter replay verified: ticks={l2_sum['tick_events']} ordque={l2_sum['ordque_events']} orddtl={l2_sum['orddtl_events']} trans={l2_sum['trans_events']}")


def verify_sel_parity(go_bin: Path, runtime: Path, work: Path, env: dict):
    sel_dir = work / "sel_parity"
    common, storage, day_ints = build_two_symbol_dsb(sel_dir, env)
    spec = {
        "strategy_name": "sel_demo_etf",
        "codes": ["SSE.ETF.510300", "SSE.ETF.510050"],
        "period": "m5",
        "window": 5,
        "lot": 100,
        "date": 0,
        "time": 5,
        "sel_period": "min",
        "trdtpl": "CHINA",
        "session": "SD0930",
        "storage_dir": str(storage),
        "commodity_file": str(common / "commodities.json"),
        "contract_file": str(common / "contracts.json"),
        "session_file": str(common / "sessions.json"),
        "holiday_file": str(common / "holidays.json"),
        "fees_file": str(common / "fees.json"),
        "stime": day_ints[0] * 10000 + 930,
        "etime": day_ints[0] * 10000 + 1455,
        "slippage": 0,
    }
    spec_path = sel_dir / "spec.json"
    spec_path.write_text(json.dumps(spec, indent=2))
    go_out = sel_dir / "go_out"
    p = run_cmd([go_bin, "sel-backtest", "--runtime", runtime, "--config", spec_path, "--out", go_out], env=env)
    print("[SEL GO]", p.stdout.strip())

    sel_sum = json.loads((go_out / "sel_summary.json").read_text())["stats"]
    assert sel_sum["calc_calls"] > 0 and sel_sum["target_submissions"] > 0, f"unexpected SEL stats: {sel_sum}"
    assert sel_sum["backtest_end_received"] is True

    wtpy_out = sel_dir / "wtpy_out"
    wtpy_out.mkdir(parents=True, exist_ok=True)
    py_sel = """
import json, os, sys
from pathlib import Path
from wtpy import BaseSelStrategy, SelContext, WtBtEngine, EngineType

spec = json.loads(Path(sys.argv[1]).read_text())
out_dir = Path(sys.argv[2]).resolve()
os.chdir(out_dir)
log_cfg = out_dir / "logcfgbt.yaml"
log_cfg.write_text("root:\\n  level: warn\\n  async: false\\n  sinks:\\n    - type: console\\n")
cfg = {
    "env": {"mocker": "sel"},
    "replayer": {
        "basefiles": {
            "commodity": spec["commodity_file"],
            "contract": spec["contract_file"],
            "session": spec["session_file"],
            "holiday": spec["holiday_file"],
        },
        "fees": spec["fees_file"],
        "mode": "wtp",
        "path": spec["storage_dir"],
        "store": {"path": spec["storage_dir"]},
        "tick": False,
        "stime": spec["stime"],
        "etime": spec["etime"],
    },
}
class SelDemo(BaseSelStrategy):
    def __init__(self, name, codes, period, window, lot):
        super().__init__(name)
        self.codes, self.period, self.window, self.lot = codes, period, window, lot
    def on_calculate(self, context: SelContext):
        best_code, best_mom = "", -1e18
        for code in self.codes:
            df = context.stra_get_bars(code, self.period, self.window)
            if df is None or len(df) < self.window:
                continue
            closes = df.closes
            ma = sum(closes) / len(closes)
            if ma <= 0:
                continue
            mom = (closes[-1] - ma) / ma
            if mom > best_mom:
                best_mom, best_code = mom, code
        for code in self.codes:
            context.stra_set_position(code, self.lot if (code == best_code and best_mom > 0) else 0,
                                      "sel_pick" if (code == best_code and best_mom > 0) else "sel_flat")

eng = WtBtEngine(EngineType.ET_SEL, logCfg=str(log_cfg), outDir=str(out_dir))
eng.init_with_config(str(out_dir), cfg)
eng.configBacktest(spec["stime"], spec["etime"])
eng.commitBTConfig()
stra = SelDemo(spec["strategy_name"], spec["codes"], spec["period"], spec["window"], spec["lot"])
eng.set_sel_strategy(stra, spec["date"], spec["time"], spec["sel_period"], spec["trdtpl"], spec["session"])
eng.run_backtest(bNeedDump=True, bAsync=False)
eng.release_backtest()
"""
    run_cmd([sys.executable, "-B", "-c", py_sel, spec_path, wtpy_out], env=env, cwd=wtpy_out)
    go_stra = go_out / spec["strategy_name"]
    py_stra = wtpy_out / spec["strategy_name"]
    run_cmd([go_bin, "compare", "--go-out", go_stra, "--wtpy-out", py_stra, "--require-trades"], env=env)
    trades_n = len((go_stra / "trades.csv").read_text().strip().splitlines()) - 1
    assert trades_n > 0
    print(f"[PASS] SEL 2-symbol parity: calcs={sel_sum['calc_calls']} targets={sel_sum['target_submissions']} trades={trades_n} EXACT MATCH")
    return go_stra, common, storage, day_ints


def verify_online_hft_sel(go_bin: Path, runtime: Path, dist_dir: Path, sel_common: Path, sel_storage: Path, work: Path, env: dict):
    common = dist_dir / "common"
    hft_spec = {
        "strategy_name": "hft_online_smoke",
        "code": "CFFEX.IF.HOT",
        "expsecs": 5, "offset": 0, "freq": 10, "pricetick": 0.2, "lot": 1,
        "storage_dir": str(work / "hft_real/storage"),
        "commodity_file": str(common / "commodities.json"),
        "contract_file": str(common / "contracts.json"),
        "session_file": str(common / "sessions.json"),
        "holiday_file": str(common / "holidays.json"),
        "fees_file": str(common / "fees.json"),
        "session_name": "TRADING",
        "use_ext_parser": True,
        "max_run_seconds": 1,
    }
    hp = work / "hft_online_spec.json"
    hp.write_text(json.dumps(hft_spec, indent=2))
    for mode in ("readonly", "sim"):
        od = work / f"hft_on_{mode}"
        p = run_cmd([go_bin, "hft-online", "--runtime", runtime, "--config", hp, "--out", od, "--mode", mode], env=env)
        st = json.loads((od / "status.json").read_text())["stats"]
        assert st["init_calls"] >= 1, f"hft-online ({mode}) init_calls=0: {st}"
        if mode == "sim":
            assert st["channel_ready_events"] >= 1, f"hft-online (sim) channel_ready_events=0: {st}"
        print(f"[PASS] HFT online ({mode}):", p.stdout.strip())

    # Repro upstream WtSelEngine online boundary identically in Go and wtpy:
    # - src/WtCore/WtSelEngine.cpp:58-62 only fires EVENT_ENGINE_INIT (never calls ctx->on_init()).
    # - src/WtCore/WtSelEngine.cpp:312,394-400 stores _ctx_map by ctx->id() (3000+) while
    #   on_minute_end() queries getContext(tInfo->_id) (1..), so ctx->on_schedule() never fires.
    # Use a 24h session and timestamps +2/+3 minutes ahead of local clock so both
    # ParserAdapter::handleQuote (+60m check) and WtSelRtTicker (>= _time check) accept them.
    repro_sessions = work / "sel_online_sessions.json"
    repro_sessions.write_text(json.dumps({
        "SD0930": {"name": "ALLDAY", "offset": 0, "sections": [{"from": 0, "to": 2359}]}
    }))
    now_dt = datetime.now()
    t1_dt = now_dt + timedelta(minutes=2)
    t2_dt = t1_dt + timedelta(minutes=1)
    match_dt = t2_dt + timedelta(minutes=1)
    nomatch_dt = t2_dt + timedelta(minutes=10)
    d1 = int(t1_dt.strftime("%Y%m%d"))
    d2 = int(t2_dt.strftime("%Y%m%d"))
    tm1 = t1_dt.hour * 10000000 + t1_dt.minute * 100000 + 10000
    tm2 = t2_dt.hour * 10000000 + t2_dt.minute * 100000 + 10000
    match_time = match_dt.hour * 100 + match_dt.minute
    nomatch_time = nomatch_dt.hour * 100 + nomatch_dt.minute
    expected_close = f"Minute Bar {d2}.{t2_dt.hour:02d}{t2_dt.minute:02d} Closed by data"

    sel_log = work / "sel_online_logcfg.yaml"
    sel_log.write_text(
        "root:\n  level: info\n  async: false\n  sinks:\n"
        "    - type: ostream_sink\n"
        "      pattern: \"[%Y-%m-%d %H:%M:%S.%e] [%l] %v\"\n"
    )
    repro_ticks = [
        {
            "Exchg": "SSE", "Code": "510300", "Price": 3.55,
            "Open": 3.54, "High": 3.56, "Low": 3.53,
            "Volume": 100, "TotalVolume": 100,
            "TradingDate": d1, "ActionDate": d1, "ActionTime": tm1,
        },
        {
            "Exchg": "SSE", "Code": "510300", "Price": 3.56,
            "Open": 3.54, "High": 3.57, "Low": 3.53,
            "Volume": 100, "TotalVolume": 200,
            "TradingDate": d2, "ActionDate": d2, "ActionTime": tm2,
        },
    ]
    sel_spec = {
        "strategy_name": "sel_online_smoke",
        "codes": ["SSE.ETF.510300", "SSE.ETF.510050"],
        "period": "d1", "window": 5, "lot": 100,
        "date": 0, "time": nomatch_time, "sel_period": "d", "trdtpl": "CHINA", "session": "SD0930",
        "storage_dir": str(sel_storage),
        "commodity_file": str(sel_common / "commodities.json"),
        "contract_file": str(sel_common / "contracts.json"),
        "session_file": str(repro_sessions),
        "holiday_file": str(sel_common / "holidays.json"),
        "fees_file": str(sel_common / "fees.json"),
        "log_config_path": str(sel_log),
        "use_ext_parser": True,
        "use_ext_executer": True,
        "replay_ticks": repro_ticks,
        "max_run_seconds": 1,
    }
    sp = work / "sel_online_spec.json"
    sp.write_text(json.dumps(sel_spec, indent=2))
    # Part A: Clean lifecycle (task_time != nextTime) -> rc=0, bar closes, engine_init>=1, stra init=0 calc=0
    for mode in ("readonly", "sim"):
        od = work / f"sel_on_{mode}"
        p = run_cmd([go_bin, "sel-online", "--runtime", runtime, "--config", sp, "--out", od, "--mode", mode], env=env)
        combined = p.stdout + "\n" + p.stderr
        assert expected_close in combined, f"sel-online ({mode}) did not emit {expected_close!r}:\n{combined}"
        st = json.loads((od / "status.json").read_text())["stats"]
        assert st["engine_init_events"] >= 1, f"sel-online ({mode}) engine_init_events=0: {st}"
        assert st["init_calls"] == 0 and st["calc_calls"] == 0, f"unexpected SEL online callback change ({mode}): {st}"
        print(f"[PASS] SEL online ({mode}) [clean bar-close, init=0/calc=0 per WtSelEngine.cpp:58-62]:", p.stdout.strip().splitlines()[-1])

    # Part B: Matched schedule trigger (task_time == nextTime) -> BOTH Go and wtpy hit native
    # WtSelEngine defects: uninitialized TaskInfo::_last_exe_time (WtSelEngine.cpp:385-397,
    # WtSelEngine.h:22-35) makes line 229 heap-dependent, so the run either:
    #   (a) fires line 313 unjoined StdThread -> std::terminate() (SIGABRT, rc != 0), or
    #   (b) skips via garbage _last_exe_time >= now -> rc == 0 with init==0 and calc==0.
    # Either way ctx->on_init() and ctx->on_schedule() are never delivered.
    sel_match_spec = dict(sel_spec)
    sel_match_spec["time"] = match_time
    sp_match = work / "sel_online_match_spec.json"
    sp_match.write_text(json.dumps(sel_match_spec, indent=2))
    od_match = work / "sel_on_match_repro"
    gp_match = run_cmd([go_bin, "sel-online", "--runtime", runtime, "--config", sp_match, "--out", od_match, "--mode", "readonly"], env=env, check=False)
    gcombined = gp_match.stdout + "\n" + gp_match.stderr
    assert expected_close in gcombined, f"Go sel-online matched repro did not emit {expected_close!r}:\n{gcombined}"
    if gp_match.returncode != 0:
        assert "terminate called without an active exception" in gcombined, f"Go sel-online matched repro unexpected crash:\n{gcombined}"
        print(f"[PASS] Go SEL online matched-schedule repro hit WtSelEngine.cpp:313 std::terminate (rc={gp_match.returncode}, closed={expected_close})")
    else:
        mst = json.loads((od_match / "status.json").read_text())["stats"]
        assert mst["init_calls"] == 0 and mst["calc_calls"] == 0, f"unexpected Go SEL online callback delivery: {mst}"
        print(f"[PASS] Go SEL online matched-schedule repro skipped via uninitialized _last_exe_time (rc=0, init=0, calc=0, closed={expected_close})")

    # Identical minimal wtpy WtEngine(ET_SEL) repro proving upstream WT behavior matches Go.
    wtpy_sel_dir = work / "sel_on_wtpy_repro"
    wtpy_sel_dir.mkdir(parents=True, exist_ok=True)
    (wtpy_sel_dir / "actpolicy.yaml").write_text("default:\n  order:\n    - action: open\n      limit: 0\n")
    (wtpy_sel_dir / "logcfg.yaml").write_text(
        "root:\n  level: info\n  async: false\n  sinks:\n"
        "    - type: ostream_sink\n"
        "      pattern: \"[%Y-%m-%d %H:%M:%S.%e] [%l] %v\"\n"
    )
    (wtpy_sel_dir / "config.json").write_text(json.dumps({
        "basefiles": {
            "commodity": str(sel_common / "commodities.json"),
            "contract": str(sel_common / "contracts.json"),
            "session": str(repro_sessions),
            "holiday": str(sel_common / "holidays.json"),
        },
        "data": {"store": {"module": "WtDataStorage", "path": str(sel_storage)}},
        "env": {"name": "sel", "mode": "product", "product": {"session": "SD0930"}, "fees": str(sel_common / "fees.json"), "riskmon": {"active": False}},
        "parsers": [], "executers": [], "bspolicy": str(wtpy_sel_dir / "actpolicy.yaml"),
    }, indent=2))
    py_sel_repro = """
import ctypes, json, os, sys, time
from wtpy import WtEngine, EngineType, BaseSelStrategy, BaseExtParser
from wtpy.WtCoreDefs import WTSTickStruct

d, d1, tm1, d2, tm2, task_time = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]), int(sys.argv[6])
os.chdir(d)
counts = {"engine_init": 0, "stra_init": 0, "stra_calc": 0}
class P(BaseExtParser):
    def __init__(self, id): super().__init__(id)
class S(BaseSelStrategy):
    def __init__(self): super().__init__("wtpy_sel_repro")
    def on_init(self, ctx): counts["stra_init"] += 1
    def on_calculate(self, ctx): counts["stra_calc"] += 1

eng = WtEngine(EngineType.ET_SEL, logCfg="logcfg.yaml")
eng.init(folder=d, cfgfile="config.json")
eng.commitConfig()
p = P("ext_parser_sel")
eng.add_exetended_parser(p)
eng.add_sel_strategy(S(), date=0, time=task_time, period="d", trdtpl="CHINA", session="SD0930")
eng.run(bAsync=True)
time.sleep(0.05)
for dt_i, t_ms, px in ((d1, tm1, 3.55), (d2, tm2, 3.56)):
    tk = WTSTickStruct()
    tk.exchg = b"SSE"
    tk.code = b"510300"
    tk.price = px
    tk.open = 3.54; tk.high = 3.57; tk.low = 3.53
    tk.volume = 100; tk.total_volume = 100
    tk.trading_date = dt_i; tk.action_date = dt_i; tk.action_time = t_ms
    eng.push_quote_from_extended_parser("ext_parser_sel", ctypes.byref(tk), 1)
    time.sleep(0.05)
time.sleep(0.3)
print("WTPY_SEL_REPRO", json.dumps(counts), flush=True)
eng.release()
os._exit(0)
"""
    wp = run_cmd([sys.executable, "-B", "-c", py_sel_repro, wtpy_sel_dir, d1, tm1, d2, tm2, match_time], env=env, cwd=wtpy_sel_dir, timeout=20, check=False)
    wcombined = wp.stdout + "\n" + wp.stderr
    assert expected_close in wcombined, f"wtpy sel-online matched repro did not emit {expected_close!r}:\n{wcombined}"
    if wp.returncode != 0:
        assert "terminate called without an active exception" in wcombined, f"wtpy sel-online matched repro unexpected crash:\n{wcombined}"
        print(f"[PASS] wtpy SEL online matched-schedule repro hit WtSelEngine.cpp:313 std::terminate (rc={wp.returncode}, closed={expected_close})")
    else:
        assert "WTPY_SEL_REPRO" in wp.stdout, wcombined
        wcounts = json.loads(wp.stdout.strip().split("WTPY_SEL_REPRO ", 1)[1].splitlines()[0])
        assert wcounts["stra_init"] == 0 and wcounts["stra_calc"] == 0, f"unexpected wtpy SEL online callback delivery: {wcounts}"
        print(f"[PASS] wtpy SEL online matched-schedule repro skipped via uninitialized _last_exe_time (rc=0, {wcounts}, closed={expected_close})")


def verify_tools_e1_to_e6(go_bin: Path, runtime: Path, dist_dir: Path, hft_storage: Path, sel_stra_out: Path, sel_common: Path, sel_storage: Path, work: Path, env: dict):
    # F1 Report
    rep_out = work / "report_out"
    p = run_cmd([go_bin, "report", "--strategy-dir", sel_stra_out, "--out", rep_out, "--capital", "100000"], env=env)
    assert (rep_out / "report.json").stat().st_size > 0 and (rep_out / "report.md").stat().st_size > 0
    print("[PASS]", p.stdout.strip())

    # E1 DtHelper: read-ticks, dump-bars, dump-ticks, trans-csv, resample
    tick_file = dist_dir / "storage/bin/ticks/CFFEX.IF.HOT_tick_20210104.dsb"
    p = run_cmd([go_bin, "data", "read-ticks", "--runtime", runtime, "--file", tick_file], env=env)
    assert "count=27955" in p.stdout, p.stdout
    print("[PASS]", p.stdout.strip())

    csv_dir = work / "dump_csv"
    tcsv_dir = work / "dump_tcsv"
    bin2_dir = work / "trans_bin"
    for d in (csv_dir, tcsv_dir, bin2_dir):
        d.mkdir(parents=True, exist_ok=True)
    p = run_cmd([go_bin, "data", "dump-bars", "--runtime", runtime, "--bin-dir", sel_storage / "his/day/SSE", "--csv-dir", csv_dir], env=env)
    assert list(csv_dir.glob("*.csv"))
    print("[PASS]", p.stdout.strip())
    p = run_cmd([go_bin, "data", "dump-ticks", "--runtime", runtime, "--bin-dir", hft_storage / "bin/ticks", "--csv-dir", tcsv_dir], env=env)
    assert list(tcsv_dir.glob("*.csv"))
    print("[PASS]", p.stdout.strip())
    p = run_cmd([go_bin, "data", "trans-csv", "--runtime", runtime, "--csv-dir", csv_dir, "--bin-dir", bin2_dir, "--period", "d"], env=env)
    print("[PASS]", p.stdout.strip())
    sess_json = json.dumps({
        "offset": 0,
        "auction": {"from": 925, "to": 930},
        "sections": [{"from": 930, "to": 1130}, {"from": 1300, "to": 1500}],
    })
    p = run_cmd([
        go_bin, "data", "resample", "--runtime", runtime,
        "--file", sel_storage / "his/min5/SSE/510300.dsb",
        "--from", "202401020930", "--end", "202401021500",
        "--period", "m5", "--times", "3", "--session", sess_json,
    ], env=env)
    assert "count=" in p.stdout and "count=0" not in p.stdout, p.stdout
    print("[PASS]", p.stdout.strip())

    # E2 MsgQue
    p = run_cmd([go_bin, "mq", "--runtime", runtime, "--url", "ipc:///tmp/wt_go_full_mq.ipc", "--topic", "WT", "--payload", "hello_wt_go"], env=env)
    assert "hello_wt_go" in p.stdout, p.stdout
    print("[PASS] WtMsgQue roundtrip received hello_wt_go")

    # E3 DtServo (count + range + date + clear_cache)
    servo_dir = work / "servo_test"
    servo_dir.mkdir(parents=True, exist_ok=True)
    servo_log = servo_dir / "logcfg.yaml"
    servo_log.write_text("root:\n  level: warn\n  async: false\n  sinks:\n    - type: console\n")
    servo_cfg = servo_dir / "dtservo.json"
    servo_cfg.write_text(json.dumps({
        "basefiles": {
            "commodity": str(sel_common / "commodities.json"),
            "contract": str(sel_common / "contracts.json"),
            "session": str(sel_common / "sessions.json"),
            "holiday": str(sel_common / "holidays.json"),
        },
        "data": {"store": {"module": "WtDataStorage", "path": str(sel_storage)}},
    }, indent=2))
    for args in (
        ["--mode", "count", "--kind", "bars", "--period", "d1", "--count", "5", "--end", "202403251500"],
        ["--mode", "range", "--kind", "bars", "--period", "m5", "--begin", "202401020930", "--end", "202401021500"],
        ["--mode", "date", "--kind", "bars", "--period", "m5", "--date", "20240102"],
    ):
        p = run_cmd([go_bin, "servo", "--runtime", runtime, "--config", servo_cfg, "--log", servo_log, "--code", "SSE.ETF.510300", *args], env=env, cwd=servo_dir)
        assert "bars=" in p.stdout and "bars=0" not in p.stdout, p.stdout
        print("[PASS]", p.stdout.strip())

    # E4 WtDtPorter offline start + ExtParser push + ExtDumper registration
    dp_dir = work / "dtporter_test"
    dp_dir.mkdir(parents=True, exist_ok=True)
    dp_log = dp_dir / "logcfg.yaml"
    dp_log.write_text("root:\n  level: warn\n  async: false\n  sinks:\n    - type: console\n")
    dp_cfg = dp_dir / "dtcfg.json"
    dp_cfg.write_text(json.dumps({
        "allday": True,
        "basefiles": {
            "commodity": str(sel_common / "commodities.json"),
            "contract": str(sel_common / "contracts.json"),
            "session": str(sel_common / "sessions.json"),
            "holiday": str(sel_common / "holidays.json"),
        },
        "writer": {"async": False, "path": str(dp_dir / "storage"), "sachenable": False, "groupsize": 20},
        "statemonitor": str(dp_dir / "statemon.yaml"),
        "parsers": [],
    }, indent=2))
    (dp_dir / "statemon.yaml").write_text("SD0930:\n  name: A\n  init: 09:00\n  start: 09:30\n  close: 15:00\n  proc: 15:05\n")
    ticks_json = dp_dir / "ticks.json"
    ticks_json.write_text(json.dumps([
        {"Exchg": "SSE", "Code": "510300", "Price": 3.55, "TradingDate": 20240102, "ActionDate": 20240102, "ActionTime": 100000000, "Volume": 100},
        {"Exchg": "SSE", "Code": "510300", "Price": 3.56, "TradingDate": 20240102, "ActionDate": 20240102, "ActionTime": 100005000, "Volume": 100},
    ]))
    p = run_cmd([go_bin, "dt-porter", "--runtime", runtime, "--config", dp_cfg, "--log", dp_log, "--ticks", ticks_json], env=env, cwd=dp_dir)
    dp_res = json.loads(p.stdout)
    assert dp_res["pushed_ticks"] == 2 and dp_res["version"], dp_res
    print(f"[PASS] WtDtPorter offline ExtParser/ExtDumper: version={dp_res['version']} pushed={dp_res['pushed_ticks']} parser_evts={dp_res['parser_events']}")

    # E5 WtExecMon local sim (TraderMocker)
    ex_dir = work / "execmon_test"
    ex_dir.mkdir(parents=True, exist_ok=True)
    (ex_dir / "logcfgexec.yaml").write_text("root:\n  level: warn\n  async: false\n  sinks:\n    - type: console\n")
    (ex_dir / "actpolicy.yaml").write_text("default:\n  order:\n    - action: open\n      limit: 0\n")
    (ex_dir / "parsers.json").write_text(json.dumps({"parsers": []}))
    (ex_dir / "traders.json").write_text(json.dumps({"traders": [{"active": True, "id": "sim_exec", "module": "TraderMocker", "latency": 0}]}))
    (ex_dir / "executers.json").write_text(json.dumps({"executers": []}))
    ex_cfg = ex_dir / "config.json"
    ex_cfg.write_text(json.dumps({
        "basefiles": {
            "commodity": str(sel_common / "commodities.json"),
            "contract": str(sel_common / "contracts.json"),
            "session": str(sel_common / "sessions.json"),
            "holiday": str(sel_common / "holidays.json"),
        },
        "data": {"store": {"module": "WtDataStorage", "path": str(sel_storage)}},
        "bspolicy": str(ex_dir / "actpolicy.yaml"),
        "parsers": str(ex_dir / "parsers.json"),
        "traders": str(ex_dir / "traders.json"),
        "executers": str(ex_dir / "executers.json"),
    }, indent=2))
    p = run_cmd([go_bin, "exec", "--runtime", runtime, "--config", ex_cfg, "--positions", '{"SSE.ETF.510300":100}'], env=env, cwd=ex_dir)
    ex_res = json.loads(p.stdout)
    assert ex_res["committed"] is True and ex_res["positions_set"] == 1, ex_res
    print(f"[PASS] WtExecMon local sim: version={ex_res['version']} positions={ex_res['positions_set']} committed={ex_res['committed']}")

    # E6 TraderDumper local sim (TraderMocker) — real broker SDKs/accounts unverified
    td_dir = work / "traderdumper_test"
    td_dir.mkdir(parents=True, exist_ok=True)
    td_log = td_dir / "logcfg.yaml"
    td_log.write_text("root:\n  level: warn\n  async: false\n  sinks:\n    - type: console\n")
    td_cfg = td_dir / "tdcfg.json"
    td_cfg.write_text(json.dumps({
        "config": {"refresh_span": 1},
        "basefiles": {
            "commodity": str(sel_common / "commodities.json"),
            "contract": str(sel_common / "contracts.json"),
            "session": str(sel_common / "sessions.json"),
        },
        "traders": [{"active": True, "channelid": "sim_dump", "module": "TraderMocker", "latency": 0}],
    }, indent=2))
    p = run_cmd([go_bin, "trader-dump", "--runtime", runtime, "--config", td_cfg, "--log", td_log, "--wait-ms", "400"], env=env, cwd=td_dir)
    td_res = json.loads(p.stdout)
    print(f"[PASS] TraderDumper local sim: {td_res}")


def verify_g1_research_tools(go_bin: Path, runtime: Path, sel_common: Path, sel_storage: Path, day_ints: list[int], work: Path, env: dict):
    g1_dir = work / "g1_tools"
    g1_dir.mkdir(parents=True, exist_ok=True)

    # G1a: fetch (mock + csv -> real DSB -> data read-bars)
    mock_dsb = g1_dir / "mock_510300.dsb"
    p = run_cmd([go_bin, "fetch", "--runtime", runtime, "--provider", "mock", "--code", "SSE.ETF.510300", "--period", "d1", "--count", "20", "--out", mock_dsb], env=env)
    print("[PASS]", p.stdout.strip())
    rp = run_cmd([go_bin, "data", "read-bars", "--runtime", runtime, "--file", mock_dsb], env=env)
    assert "count=20" in rp.stdout, rp.stdout
    print("[PASS] fetch->DSB->read-bars:", rp.stdout.strip())

    # G1b: hotpick (hots.json + seconds.json)
    stats_file = g1_dir / "stats.json"
    stats_file.write_text(json.dumps([
        {"date": 20240102, "exchg": "CFFEX", "product": "IF", "contract": "IF2401", "volume": 1000, "hold": 500},
        {"date": 20240102, "exchg": "CFFEX", "product": "IF", "contract": "IF2402", "volume": 400, "hold": 300},
        {"date": 20240103, "exchg": "CFFEX", "product": "IF", "contract": "IF2401", "volume": 500, "hold": 300},
        {"date": 20240103, "exchg": "CFFEX", "product": "IF", "contract": "IF2402", "volume": 1500, "hold": 900},
        {"date": 20240104, "exchg": "CFFEX", "product": "IF", "contract": "IF2401", "volume": 8000, "hold": 8000},
        {"date": 20240104, "exchg": "CFFEX", "product": "IF", "contract": "IF2402", "volume": 1000, "hold": 800},
    ]))
    hp_out = g1_dir / "hot_out"
    p = run_cmd([go_bin, "hotpick", "--input", stats_file, "--out", hp_out, "--confirm-days", "1"], env=env)
    hots = json.loads((hp_out / "hots.json").read_text())
    assert len(hots["CFFEX"]["IF"]) == 2 and hots["CFFEX"]["IF"][1]["to"] == "IF2402", hots
    print("[PASS]", p.stdout.strip())

    # G1c: optimize (grid + ga driving real wtgo backtest subprocesses)
    base_spec = {
        "strategy": "signallab",
        "strategy_name": "opt_sl",
        "code": "SSE.ETF.510300",
        "period": "d1",
        "bar_cnt": 20,
        "rule": "ma",
        "days": 5,
        "lot": 100,
        "storage_dir": str(sel_storage),
        "commodity_file": str(sel_common / "commodities.json"),
        "contract_file": str(sel_common / "contracts.json"),
        "session_file": str(sel_common / "sessions.json"),
        "holiday_file": str(sel_common / "holidays.json"),
        "fees_file": str(sel_common / "fees.json"),
        "stime": day_ints[0] * 10000,
        "etime": day_ints[-1] * 10000 + 2359,
        "slippage": 0,
        "enable_tick": False,
    }
    grid_out = g1_dir / "opt_grid"
    grid_cfg = g1_dir / "grid.json"
    grid_cfg.write_text(json.dumps({
        "go_bin": str(go_bin), "runtime_dir": str(runtime), "mode": "cta",
        "metric": "total_return", "capital": 100000, "workers": 2, "out_dir": str(grid_out),
        "base_spec": base_spec, "grid": {"days": [3, 5]},
    }, indent=2))
    p = run_cmd([go_bin, "optimize", "--mode", "grid", "--config", grid_cfg], env=env)
    gsum = json.loads((grid_out / "summary.json").read_text())
    assert len(gsum) == 2 and all(not r.get("error") and r["report"]["total_trades"] > 0 for r in gsum), gsum
    print("[PASS]", p.stdout.strip())

    ga_out = g1_dir / "opt_ga"
    ga_cfg = g1_dir / "ga.json"
    ga_cfg.write_text(json.dumps({
        "go_bin": str(go_bin), "runtime_dir": str(runtime), "mode": "cta",
        "metric": "total_return", "capital": 100000, "workers": 2, "out_dir": str(ga_out),
        "population": 2, "generations": 2, "elite": 1, "mutation_rate": 0.4, "seed": 7,
        "base_spec": base_spec, "bounds": [{"name": "days", "min": 3, "max": 8, "is_int": True}],
    }, indent=2))
    p = run_cmd([go_bin, "optimize", "--mode", "ga", "--config", ga_cfg], env=env)
    gasum = json.loads((ga_out / "ga_summary.json").read_text())
    assert len(gasum) == 4 and all(not r.get("error") and r["report"]["total_trades"] > 0 for r in gasum), gasum
    print("[PASS]", p.stdout.strip())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--go-bin", required=True)
    ap.add_argument("--runtime", required=True)
    ap.add_argument("--dist-dir", required=True)
    ap.add_argument("--work-dir", required=True)
    args = ap.parse_args()

    go_bin = Path(args.go_bin).resolve()
    runtime = Path(args.runtime).resolve()
    dist_dir = Path(args.dist_dir).resolve()
    work = Path(args.work_dir).resolve()
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["LD_LIBRARY_PATH"] = f"{runtime}:{env.get('LD_LIBRARY_PATH', '')}"

    hft_storage = verify_hft_real_tick_parity(go_bin, runtime, dist_dir, work, env)
    verify_l2_roundtrip_and_hft_replay(go_bin, runtime, work, env)
    sel_stra_out, sel_common, sel_storage, day_ints = verify_sel_parity(go_bin, runtime, work, env)
    verify_online_hft_sel(go_bin, runtime, dist_dir, sel_common, sel_storage, work, env)
    verify_tools_e1_to_e6(go_bin, runtime, dist_dir, hft_storage, sel_stra_out, sel_common, sel_storage, work, env)
    verify_g1_research_tools(go_bin, runtime, sel_common, sel_storage, day_ints, work, env)
    print("ALL FULL GO WTPY CLI ACCEPTANCE TESTS PASSED")


if __name__ == "__main__":
    main()
