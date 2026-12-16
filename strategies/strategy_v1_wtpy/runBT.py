"""八 ETF 日线 CTA 回测，使用 WT 本地归档与复权因子。"""
import argparse
from hashlib import sha256
import json
import os
import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent))
from backtest_paths import ReplayTrace, backtest_run
from market_data import market_config

sys.path.insert(0, str(ROOT / 'src' / 'QmtAdapters'))


def replay_calendar(calendar, first_day, start, end):
    """交易日历只限制预热范围，实际回测起止日由调用者指定。"""
    if start < first_day:
        raise ValueError('本地交易日历未覆盖回测起始日')
    warmup = max(first_day, start - timedelta(days=365))
    return warmup, calendar(warmup, end)


def run(start, end, *, capital='1000000', reserve='5', budget=.8, settings=None, shared=None):
    from launch_settings import native_config
    manifest = json.loads((HERE/'strategy.json').read_bytes())
    market = market_config(manifest, 'backtest', settings, shared)
    from wtpy import EngineType, WtBtEngine
    from history.bars import SHANGHAI, day_number
    from native_history import FactorHistoryLoader, FactorInput, RawDaily, factor_archive, porter_digest, saved_calendar
    from strategy import DateReplayStrategy
    if start > end or not (Decimal(capital).is_finite() and Decimal(reserve).is_finite()
                           and Decimal(capital) > Decimal(reserve) >= 0 and 0 < budget <= .95):
        raise ValueError('日期范围、本金、预留费用或预算比例无效')
    if datetime.combine(end, time(15), SHANGHAI) > datetime.now(SHANGHAI):
        raise ValueError('正式回测时段尚未收盘')
    storage = market['storage_root']/'history'
    archive = factor_archive(market['storage_root'])
    history_days, first_day = saved_calendar(market['calendar_file'])
    warmup, days = replay_calendar(history_days, first_day, start, end)
    if not days or days != sorted(set(days)) or not warmup <= days[0] <= days[-1] <= end:
        raise ValueError('交易日历为空、乱序或超出查询范围')
    expected = [day_number(d) for d in days if start <= d]
    if not expected:
        raise ValueError('回测区间没有交易日')
    factors = FactorInput(archive, manifest['instruments'], day_number(days[-1]))
    with backtest_run('resonance_v1') as output:
        sessions = set(days)
        holidays = [str(day_number(d)) for n in range((end-warmup).days+1)
                    if (d := warmup + timedelta(days=n)).weekday() < 5 and d not in sessions]
        (output/'holidays.json').write_text(json.dumps({'CHINA': holidays}), encoding='utf8')
        base = native_config(HERE / 'basefiles', output)
        log_config = native_config(ROOT/'dist/WtBtRunner/logcfgbt.yaml', output)
        files = {k: str(base/(v+'.json')) for k,v in (
            ('session','sessions'), ('commodity','commodities'), ('contract','contracts'))}
        files['holiday'] = str(output/'holidays.json')
        fees_path = base/'fees.json'
        config = dict(env=dict(mocker='cta'), replayer=dict(stime=day_number(start)*10000+930,
            etime=day_number(end)*10000+1500, tick=False, mode='wtp', basefiles=files,
            fees=str(fees_path), store=dict(path=str(storage)), path=str(storage),
            adjfactor=factors.write(output/'adjfactors.json')))
        until = datetime.combine(end+timedelta(days=1), time.min, SHANGHAI)
        source = RawDaily(storage, history_days)
        loader = FactorHistoryLoader(source, datetime.combine(warmup, time.min, SHANGHAI), until,
                                     as_of=min(until, datetime.now(SHANGHAI)), document=factors.document)
        strategy = DateReplayStrategy(day_number(start), day_number(end), capital, reserve, budget,
                                      sessions=[day_number(d) for d in days], fees=json.loads(fees_path.read_bytes()))
        previous = Path.cwd()
        os.chdir(output)
        try:
            engine = WtBtEngine(EngineType.ET_CTA, logCfg=str(log_config),
                                outDir=str(output))
            try:
                porter_hash = porter_digest(engine)
                factors.check_porter(engine, 'backtest')
                engine.init_with_config(str(base), config)
                engine.set_extended_data_loader(loader, bAutoTrans=False)
                engine.commitBTConfig()
                slippage = (settings or {}).get('slippage', {})
                engine.set_cta_strategy(strategy, slippage=slippage.get('value', 0),
                                        isRatioSlp=slippage.get('unit') == 'bps')
                strategy.replay = ReplayTrace(output, 'd1', capital=capital)
                engine.run_backtest(bAsync=False)
                strategy.replay.finish()
            finally:
                engine.release_backtest()
        finally:
            os.chdir(previous)
        strategy.check_end()
        if settings:
            (output/'run-settings.json').write_text(json.dumps(settings, ensure_ascii=False), encoding='utf8')
        if strategy.days != expected or loader.failures:
            raise RuntimeError(f'交易日回调或历史加载不完整 {loader.failures}')
        summary = strategy.summary()
        (output/'decisions.json').write_text(json.dumps(strategy.records, ensure_ascii=False, allow_nan=False), encoding='utf8')
        summary.update(start=config['replayer']['stime'], end=config['replayer']['etime'],
                       source='wt_local',
                       porter_sha256=porter_hash, raw_adjustment='none', adjustment='front_ratio', history_start=day_number(warmup),
                       history_end=day_number(end), fees_sha256=sha256(fees_path.read_bytes()).hexdigest(),
                       parameters=dict(budget_fraction=budget, fee_reserve_cny=reserve))
        (output/'result.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf8')
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', required=True, type=date.fromisoformat)
    parser.add_argument('--end', required=True, type=date.fromisoformat)
    parser.add_argument('--capital', type=float)
    parser.add_argument('--fee-reserve', type=float)
    parser.add_argument('--budget-fraction', type=float)
    parser.add_argument('--settings', type=Path)
    parser.add_argument('--market-data-config', type=Path, help='观衡行情存储配置')
    args = parser.parse_args()
    from launch_settings import effective_settings
    settings = effective_settings(args.settings, dict(capital=args.capital, fee_reserve=args.fee_reserve,
                                                     budget_fraction=args.budget_fraction))
    params = settings['parameters']
    shared = json.loads(args.market_data_config.read_bytes()) if args.market_data_config else None
    print(run(args.start, args.end, shared=shared, capital=str(params['capital']),
              reserve=str(params['fee_reserve']), budget=params['budget_fraction'], settings=settings))


if __name__ == '__main__':
    main()
