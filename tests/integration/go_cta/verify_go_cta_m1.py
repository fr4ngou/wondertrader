"""End-to-end M1 acceptance verification for Go CTA host on real DSB vs wtpy."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

SHANGHAI = timezone(timedelta(hours=8))
CODE = "SSE.ETF.510300"
CSV_FILES = ("signals.csv", "trades.csv", "closes.csv", "positions.csv", "funds.csv")


def run_cmd(cmd, *, cwd=None, env=None, timeout=120, check=True):
    proc = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={proc.returncode}): {cmd}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_weekdays(start: date, count: int) -> list[date]:
    days = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def generate_daily_bars(start: date, count: int, *, spike_after_idx: int | None = None):
    days = build_weekdays(start, count)
    rows = []
    for i, d in enumerate(days):
        # Clear oscillating wave so MA(5) and DualThrust(5) cross multiple times.
        base = 3.50 + 0.35 * math.sin(i * 0.65) + 0.01 * (i % 7)
        if spike_after_idx is not None and i > spike_after_idx:
            base += 50.0
        o = round(base - 0.04, 3)
        c = round(base + 0.08 * math.sin(i * 0.9), 3)
        h = round(max(o, c) + 0.12, 3)
        l = round(min(o, c) - 0.12, 3)
        when = datetime(d.year, d.month, d.day, 0, 0, tzinfo=SHANGHAI)
        rows.append((when, o, h, l, c, 100000.0 + i * 100.0))
    return rows


def generate_m5_bars(start: date, num_days: int, *, spike_after_date: date | None = None):
    days = build_weekdays(start, num_days)
    rows = []
    idx = 0
    for d in days:
        slots = []
        # SD0930 session: 09:35..11:30 (24 bars) and 13:05..15:00 (24 bars)
        for m in range(5, 125, 5):
            slots.append(datetime(d.year, d.month, d.day, 9, 30, tzinfo=SHANGHAI) + timedelta(minutes=m))
        for m in range(5, 125, 5):
            slots.append(datetime(d.year, d.month, d.day, 13, 0, tzinfo=SHANGHAI) + timedelta(minutes=m))
        for when in slots:
            base = 3.50 + 0.25 * math.sin(idx * 0.22) + 0.04 * math.cos(idx * 0.53)
            if spike_after_date is not None and d > spike_after_date:
                base += 80.0
            o = round(base - 0.015, 3)
            c = round(base + 0.03 * math.sin(idx * 0.45), 3)
            h = round(max(o, c) + 0.045, 3)
            l = round(min(o, c) - 0.045, 3)
            rows.append((when, o, h, l, c, 5000.0 + idx * 10.0))
            idx += 1
    return rows


def store_dsb(dsb_path: Path, rows, period: str, env: dict):
    dsb_path.parent.mkdir(parents=True, exist_ok=True)
    payload = [
        [when.strftime("%Y%m%d%H%M"), o, h, l, c, v]
        for (when, o, h, l, c, v) in rows
    ]
    helper_script = """
import json, sys
from wtpy import WTSBarStruct
from wtpy.wrapper import WtDataHelper

out_path, period, data_path = sys.argv[1], sys.argv[2], sys.argv[3]
rows = json.loads(open(data_path, 'r', encoding='utf-8').read())
arr = (WTSBarStruct * len(rows))()
for i, (ts, o, h, l, c, v) in enumerate(rows):
    ymd = int(ts[:8])
    arr[i].date = ymd
    if period != 'd':
        arr[i].time = int(ts) - 199000000000
    arr[i].open = o
    arr[i].high = h
    arr[i].low = l
    arr[i].close = c
    arr[i].settle = c
    arr[i].vol = v
    arr[i].money = v * c
ok = WtDataHelper().store_bars(out_path, arr, len(rows), period)
assert ok, f'store_bars failed for {out_path}'
"""
    with TemporaryDirectory() as td:
        data_file = Path(td) / "rows.json"
        data_file.write_text(json.dumps(payload), encoding="utf-8")
        wt_period = "d" if period == "d1" else period
        run_cmd([sys.executable, "-I", "-B", "-c", helper_script, dsb_path, wt_period, data_file], env=env)


def run_wtpy_backtest(spec: dict, out_dir: Path, env: dict):
    out_dir.mkdir(parents=True, exist_ok=True)
    spec_path = out_dir / "wtpy_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
    runner = """
import json, os, sys
from pathlib import Path
from wtpy import EngineType, WtBtEngine

spec = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
out_dir = Path(sys.argv[2]).resolve()
repo_root = Path(sys.argv[3]).resolve()
os.chdir(out_dir)

log_cfg = out_dir / 'logcfgbt.yaml'
log_cfg.write_text(
    'root:\\n  level: warn\\n  async: false\\n  sinks:\\n'
    '    - type: console\\n      pattern: "[%Y-%m-%d %H:%M:%S.%e] [%l] %v"\\n',
    encoding='utf-8',
)

cfg = {
    'env': {'mocker': 'cta'},
    'replayer': {
        'basefiles': {
            'commodity': spec['commodity_file'],
            'contract': spec['contract_file'],
            'session': spec['session_file'],
            'holiday': spec['holiday_file'],
        },
        'fees': spec['fees_file'],
        'mode': 'wtp',
        'path': spec['storage_dir'],
        'store': {'path': spec['storage_dir']},
        'tick': bool(spec.get('enable_tick', False)),
        'stime': spec['stime'],
        'etime': spec['etime'],
    },
}
cfg_path = out_dir / 'configbt.json'
cfg_path.write_text(json.dumps(cfg, indent=2), encoding='utf-8')

if spec['strategy'] == 'signallab':
    sys.path.insert(0, str(repo_root / 'strategies/wtpy_demos/cta_signal_lab'))
    from strategy import SignalObserver
    stra = SignalObserver(
        name=spec['strategy_name'],
        code=spec['code'],
        rule=spec['rule'],
        days=spec['days'],
        period=spec['period'],
        barCnt=spec['bar_cnt'],
        isForStk=True,
        lot=int(spec['lot']),
    )
elif spec['strategy'] == 'dualthrust':
    sys.path.insert(0, str(repo_root / 'strategies/wtpy_demos/cta'))
    from DualThrust import StraDualThrust
    stra = StraDualThrust(
        name=spec['strategy_name'],
        code=spec['code'],
        barCnt=spec['bar_cnt'],
        period=spec['period'],
        days=spec['days'],
        k1=spec['k1'],
        k2=spec['k2'],
        isForStk=bool(spec['is_for_stk']),
        lot=int(spec['lot']),
    )
else:
    raise ValueError(f"unsupported wtpy strategy: {spec['strategy']}")

engine = WtBtEngine(EngineType.ET_CTA, logCfg=str(log_cfg), outDir=str(out_dir))
engine.init_with_config(str(out_dir), cfg)
engine.configBacktest(spec['stime'], spec['etime'])
engine.commitBTConfig()
engine.set_cta_strategy(stra, slippage=int(spec.get('slippage', 0)), persistData=True, isRatioSlp=bool(spec.get('ratio_slippage', False)))
engine.run_backtest(bAsync=False, bNeedDump=True)
engine.release_backtest()
"""
    repo_root = Path(__file__).resolve().parents[3]
    run_cmd([sys.executable, "-B", "-c", runner, spec_path, out_dir, repo_root], env=env, cwd=out_dir)
    return out_dir / spec["strategy_name"]


def run_go_backtest(go_bin: Path, runtime_dir: Path, spec: dict, out_dir: Path, env: dict, *, expect_ok=True):
    out_dir.mkdir(parents=True, exist_ok=True)
    spec_path = out_dir / "go_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
    proc = run_cmd(
        [go_bin, "backtest", "--runtime", runtime_dir, "--config", spec_path, "--out", out_dir],
        env=env,
        cwd=out_dir,
        check=expect_ok,
        timeout=60,
    )
    return proc, out_dir / spec["strategy_name"]


def count_rows(csv_path: Path) -> int:
    lines = [ln for ln in csv_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return max(0, len(lines) - 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--go-bin", type=Path, required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    args = parser.parse_args()

    go_bin = args.go_bin.resolve(strict=True)
    runtime_dir = args.runtime.resolve(strict=True)
    work_dir = args.work_dir.resolve()
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)

    repo_root = Path(__file__).resolve().parents[3]
    fixtures = repo_root / "tests/integration/qmt_cpp_adapters/fixtures/native_history"

    env = os.environ.copy()
    env["TZ"] = "Asia/Shanghai"
    env["LD_LIBRARY_PATH"] = str(runtime_dir) + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")

    # 1. ABI 12 verification
    manifest = json.loads((runtime_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest.get("wtpy_abi_revision") == 12, f"Expected ABI 12, got {manifest.get('wtpy_abi_revision')}"
    print(f"[1] PASS manifest check: wtpy_abi_revision=12 system={manifest['system']} arch={manifest['architecture']}", flush=True)

    vproc = run_cmd([sys.executable, "-IB", repo_root / "scripts/project_support/wt_native_verify.py", "--runtime", runtime_dir], env=env)
    print(f"[1] {vproc.stdout.strip()}", flush=True)

    aproc = run_cmd([go_bin, "abi-check", "--runtime", runtime_dir], env=env)
    print(f"[1] {aproc.stdout.strip()}", flush=True)

    # Prepare basefiles & holidays
    holidays_file = work_dir / "holidays.json"
    holidays_file.write_text('{"CHINA":[]}', encoding="utf-8")

    # T+0 commodity config derived from fixture for DualThrust long/short parity
    # (T+1 close-bar asymmetry between CtaMocker::stra_set_position and stra_exit_long
    # is explicitly documented in the M1 report; SignalObserver covers T+1 ETF directly.)
    comm_t0 = json.loads((fixtures / "commodities.json").read_text(encoding="utf-8"))
    comm_t0["SSE"]["ETF"]["trademode"] = 0
    comm_t0["SSE"]["ETF"]["minlots"] = 1
    comm_t0["SSE"]["ETF"]["lotstick"] = 1
    comm_t0_file = work_dir / "commodities_t0.json"
    comm_t0_file.write_text(json.dumps(comm_t0, indent=2), encoding="utf-8")

    # Prepare real DSB storages
    storage_main = work_dir / "storage_main"
    daily_rows = generate_daily_bars(date(2024, 1, 2), 45)
    m5_rows = generate_m5_bars(date(2024, 3, 4), 6)
    store_dsb(storage_main / "his/day/SSE/510300.dsb", daily_rows, "d1", env)
    store_dsb(storage_main / "his/min5/SSE/510300.dsb", m5_rows, "m5", env)

    d_start = int(daily_rows[12][0].strftime("%Y%m%d0930"))
    d_end = int(daily_rows[40][0].strftime("%Y%m%d1500"))
    m_start = int(m5_rows[24][0].strftime("%Y%m%d0930"))
    m_end = int(m5_rows[-48][0].strftime("%Y%m%d1500"))

    base_spec = {
        "code": CODE,
        "storage_dir": str(storage_main),
        "commodity_file": str(fixtures / "commodities.json"),
        "contract_file": str(fixtures / "contracts.json"),
        "session_file": str(fixtures / "sessions.json"),
        "holiday_file": str(holidays_file),
        "fees_file": str(fixtures / "fees.json"),
        "enable_tick": False,
    }

    # 2. Real DSB parity tests vs wtpy (all MUST produce non-empty trades)
    parity_cases = [
        dict(base_spec, strategy="signallab", strategy_name="parity_sl_d1", period="d1", bar_cnt=12, rule="ma", days=5, lot=100, slippage=0, stime=d_start, etime=d_end),
        dict(base_spec, strategy="signallab", strategy_name="parity_sl_d1_bo", period="d1", bar_cnt=12, rule="breakout", days=5, lot=100, slippage=0, stime=d_start, etime=d_end),
        dict(base_spec, strategy="signallab", strategy_name="parity_sl_m5", period="m5", bar_cnt=12, rule="ma", days=5, lot=100, slippage=0, stime=m_start, etime=m_end),
        dict(base_spec, commodity_file=str(comm_t0_file), strategy="dualthrust", strategy_name="parity_dt_d1", period="d1", bar_cnt=12, days=5, k1=0.1, k2=0.1, is_for_stk=False, lot=1, slippage=1, stime=d_start, etime=d_end),
        dict(base_spec, commodity_file=str(comm_t0_file), strategy="dualthrust", strategy_name="parity_dt_m5", period="m5", bar_cnt=20, days=10, k1=0.1, k2=0.1, is_for_stk=False, lot=1, slippage=1, stime=m_start, etime=m_end),
    ]

    for spec in parity_cases:
        name = spec["strategy_name"]
        go_proc, go_strat_dir = run_go_backtest(go_bin, runtime_dir, spec, work_dir / f"go_{name}", env)
        py_strat_dir = run_wtpy_backtest(spec, work_dir / f"py_{name}", env)
        cmp_proc = run_cmd([go_bin, "compare", "--go-out", go_strat_dir, "--wtpy-out", py_strat_dir, "--require-trades"], env=env)
        sig_n = count_rows(go_strat_dir / "signals.csv")
        trd_n = count_rows(go_strat_dir / "trades.csv")
        cls_n = count_rows(go_strat_dir / "closes.csv")
        pos_n = count_rows(go_strat_dir / "positions.csv")
        fnd_n = count_rows(go_strat_dir / "funds.csv")
        print(f"[2] PASS parity {name}: signals={sig_n} trades={trd_n} closes={cls_n} positions={pos_n} funds={fnd_n}", flush=True)
        print(f"    {go_proc.stdout.strip()}", flush=True)
        sample_trades = (go_strat_dir / "trades.csv").read_text(encoding="utf-8").splitlines()[:4]
        for line in sample_trades:
            print(f"    trade> {line}", flush=True)

    # 3. No-lookahead test: mutate bars strictly AFTER etime
    storage_spiked = work_dir / "storage_spiked"
    daily_spiked = generate_daily_bars(date(2024, 1, 2), 45, spike_after_idx=40)
    store_dsb(storage_spiked / "his/day/SSE/510300.dsb", daily_spiked, "d1", env)

    sl_base_dir = work_dir / "go_parity_sl_d1" / "parity_sl_d1"
    parity_by_name = {c["strategy_name"]: c for c in parity_cases}
    spec_spiked = dict(parity_by_name["parity_sl_d1"], storage_dir=str(storage_spiked), strategy_name="parity_sl_d1")
    _, sl_spiked_dir = run_go_backtest(go_bin, runtime_dir, spec_spiked, work_dir / "go_lookahead_spiked", env)
    for fname in CSV_FILES:
        h1 = sha256_file(sl_base_dir / fname)
        h2 = sha256_file(sl_spiked_dir / fname)
        assert h1 == h2, f"Lookahead mismatch on {fname}: {h1} != {h2}"
    print("[3] PASS no-lookahead: all 5 CSV files byte-for-byte identical after spiking future bars", flush=True)

    # 4. Native DSB gap test (missing intermediate bars)
    storage_gap = work_dir / "storage_gap"
    m5_gap_rows = [r for i, r in enumerate(m5_rows) if i not in (60, 61, 62, 110)]
    store_dsb(storage_gap / "his/min5/SSE/510300.dsb", m5_gap_rows, "m5", env)
    spec_gap = dict(parity_by_name["parity_sl_m5"], storage_dir=str(storage_gap), strategy_name="gap_sl_m5")
    _, go_gap_dir = run_go_backtest(go_bin, runtime_dir, spec_gap, work_dir / "go_gap_m5", env)
    py_gap_dir = run_wtpy_backtest(spec_gap, work_dir / "py_gap_m5", env)
    run_cmd([go_bin, "compare", "--go-out", go_gap_dir, "--wtpy-out", py_gap_dir, "--require-trades"], env=env)
    gap_summary = json.loads((work_dir / "go_gap_m5" / "host_summary.json").read_text(encoding="utf-8"))
    assert gap_summary["result"]["stats"]["backtest_end_received"] is True
    assert gap_summary["result"]["stats"]["future_bar_violations"] == 0
    print(f"[4] PASS native DSB gap parity: stats={gap_summary['result']['stats']}", flush=True)

    # 5. Slice ownership & deep-copy probe (d1 & m5)
    for per, st, et in (("d1", d_start, d_end), ("m5", m_start, m_end)):
        pspec = dict(base_spec, strategy="probe", strategy_name=f"probe_{per}", period=per, bar_cnt=20, stime=st, etime=et)
        p_out = work_dir / f"go_probe_{per}"
        run_go_backtest(go_bin, runtime_dir, pspec, p_out, env)
        prep = json.loads((p_out / "probe_report.json").read_text(encoding="utf-8"))
        assert prep["retained_slices"] > 0 and prep["retained_bars_total"] > 0 and prep["on_bar_count"] > 0, prep
        assert not prep.get("integrity_errors"), prep
        assert not prep.get("lookahead_errors"), prep
        assert prep["max_bar_close_time"] <= prep["max_schedule_time"], prep
        print(f"[5] PASS slice ownership & deep-copy probe ({per}): {prep}", flush=True)

    # 6. Sync completion & repeated fresh-process exit stress + error exit
    for i in range(5):
        out_i = work_dir / f"go_exit_stress_{i}"
        run_go_backtest(go_bin, runtime_dir, parity_by_name["parity_sl_d1"], out_i, env)
        summary = json.loads((out_i / "host_summary.json").read_text(encoding="utf-8"))
        assert summary["result"]["stats"]["backtest_end_received"] is True
    print("[6] PASS 5 consecutive fresh-process backtest exits (all rc=0, EVENT_BACKTEST_END received)", flush=True)

    err_spec = dict(base_spec, strategy="probe", strategy_name="probe_err", period="d1", bar_cnt=12, fail_on_calc_n=3, submit_on_calc=True, stime=d_start, etime=d_end)
    err_proc, err_strat_dir = run_go_backtest(go_bin, runtime_dir, err_spec, work_dir / "go_err_calc", env, expect_ok=False)
    assert err_proc.returncode != 0, "Expected non-zero exit when strategy returns error in OnCalculate"
    err_sum = json.loads((work_dir / "go_err_calc" / "host_summary.json").read_text(encoding="utf-8"))
    err_stats = err_sum["result"]["stats"]
    assert "injected probe error on calc #3" in err_sum.get("error", ""), err_sum
    assert err_stats["backtest_end_received"] is True, err_sum
    assert err_stats["calc_calls"] == 3, err_sum
    assert err_stats["target_submissions"] == 2, err_sum
    assert err_stats["suppressed_after_error"] > 0, err_sum
    err_sig_n = count_rows(err_strat_dir / "signals.csv")
    assert err_sig_n == 2, f"Expected only 2 signals before error on calc #3, got {err_sig_n}"
    print(f"[6] PASS callback error halt: rc={err_proc.returncode} calcs=3 targets=2 signals=2 suppressed={err_stats['suppressed_after_error']}", flush=True)

    panic_spec = dict(base_spec, strategy="probe", strategy_name="probe_panic", period="d1", bar_cnt=12, panic_on_calc_n=3, submit_on_calc=True, stime=d_start, etime=d_end)
    panic_proc, panic_strat_dir = run_go_backtest(go_bin, runtime_dir, panic_spec, work_dir / "go_panic_calc", env, expect_ok=False)
    assert panic_proc.returncode != 0, "Expected non-zero exit when strategy panics in OnCalculate"
    panic_sum = json.loads((work_dir / "go_panic_calc" / "host_summary.json").read_text(encoding="utf-8"))
    panic_stats = panic_sum["result"]["stats"]
    assert "panic in callback OnCalculate: injected probe panic on calc #3" in panic_sum.get("error", ""), panic_sum
    assert panic_stats["backtest_end_received"] is True, panic_sum
    assert panic_stats["calc_calls"] == 3, panic_sum
    assert panic_stats["target_submissions"] == 2, panic_sum
    assert panic_stats["suppressed_after_error"] > 0, panic_sum
    panic_sig_n = count_rows(panic_strat_dir / "signals.csv")
    assert panic_sig_n == 2, f"Expected only 2 signals before panic on calc #3, got {panic_sig_n}"
    print(f"[6] PASS callback panic halt: rc={panic_proc.returncode} calcs=3 targets=2 signals=2 suppressed={panic_stats['suppressed_after_error']}", flush=True)

    # Missing DSB storage MUST exit non-zero with diagnostic error while preserving summary and releasing engine cleanly.
    empty_storage = work_dir / "storage_empty"
    empty_storage.mkdir(parents=True, exist_ok=True)
    missing_spec = dict(base_spec, storage_dir=str(empty_storage), strategy="probe", strategy_name="probe_missing_dsb", period="d1", bar_cnt=12, stime=d_start, etime=d_end)
    miss_proc, _ = run_go_backtest(go_bin, runtime_dir, missing_spec, work_dir / "go_missing_dsb", env, expect_ok=False)
    assert miss_proc.returncode != 0, "Expected non-zero exit when DSB is missing and 0 calculations ran"
    miss_sum = json.loads((work_dir / "go_missing_dsb" / "host_summary.json").read_text(encoding="utf-8"))
    miss_stats = miss_sum["result"]["stats"]
    assert miss_stats["backtest_end_received"] is True, miss_sum
    assert miss_stats["calc_calls"] == 0, miss_sum
    assert "no effective strategy calculation scheduled" in miss_sum.get("error", ""), miss_sum
    print(f"[6] PASS missing-DSB diagnostic non-zero exit: rc={miss_proc.returncode} calcs=0 backtest_end=True error={miss_sum['error']}", flush=True)

    print("ALL M1 NATIVE ACCEPTANCE TESTS PASSED", flush=True)


if __name__ == "__main__":
    main()
