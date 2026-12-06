"""按交易日期运行八 ETF 的标准 wtpy CTA 回测。历史加载、账户和撮合均由 WT 承担。"""
import argparse
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import sys


def day_number(day):
    return int(day.strftime('%Y%m%d'))


def backtest(args):
    from date_replay import DateReplayStrategy
    from guanheng_strategy_v1 import SYMBOLS
    from guanheng_wt_runtime.strategy_replay_facts import admit_native_files
    from observe import SHANGHAI, wt_symbol
    from result_archive import publish_result
    from run_backtest import count_rows, public_decisions, run_cta_engine, verify_porter

    start, end = args.start, args.end
    if start > end:
        raise ValueError('回测起始日应早于或等于结束日')
    capital, reserve = Decimal(args.initial_capital_cny), Decimal(args.fee_reserve_cny)
    if not (capital.is_finite() and reserve.is_finite() and capital > reserve >= 0 and 0 < args.budget_fraction <= .95):
        raise ValueError('请核对模拟本金、费用预留及预算比例（上限 0.95）')
    root = args.output.resolve()
    archive = args.archive_root.resolve() if args.archive_root else None
    if archive and (root.is_relative_to(archive) or archive.is_relative_to(root)):
        raise ValueError('回测输出目录与归档目录须独立')
    base = args.base_dir.resolve(strict=True)
    warmup = start - timedelta(days=365)
    coverage = base / 'calendar_coverage.json'
    if coverage.exists():
        span = json.loads(coverage.read_bytes())
        first, last = date.fromisoformat(span['first_day']), date.fromisoformat(span['last_day'])
        if not first <= start <= end <= last:
            raise ValueError('回测日期超出本套 WT 交易日历，请配置覆盖指定日期的 backtest_base_dir')
        warmup = max(first, warmup)
    symbols = {s: wt_symbol(s) for s in SYMBOLS}
    roles = dict(session='sessions', holiday='holidays', commodity='commodities', contract='contracts')
    paths = {n: base / (n+'.json') for n in (*roles.values(), 'fees')}
    _, basefiles = admit_native_files(symbols, SimpleNamespace(**paths))
    holidays = json.loads(basefiles['holidays'])
    products = json.loads(basefiles['commodities'])
    holiday_sets = [{int(d) for d in holidays[products[exchange]['ETF']['holiday']]} for exchange in ('SSE','SZSE')]
    if holiday_sets[0] != holiday_sets[1]:
        raise ValueError('八 ETF 回测需要一致的沪深休市日历')
    days = [start + timedelta(days=n) for n in range((end-start).days+1)]
    expected = [day_number(d) for d in days if d.weekday()<5 and day_number(d) not in holiday_sets[0]]
    if not expected:
        raise ValueError('所选区间内没有沪深交易日')
    loader_file = (args.loader or args.client_config).resolve(strict=True)
    connection = json.loads(loader_file.read_text(encoding='utf-8-sig'))
    loader = connection if args.loader else dict(source='qmt_proxy', proxy=connection)
    if loader.get('source') != 'qmt_proxy':
        raise ValueError('history_loader 需要 source=qmt_proxy')
    for key in ('ca_file', 'cert_file', 'key_file'):
        loader['proxy'][key] = str((loader_file.parent / loader['proxy'][key]).resolve(strict=True))
    loader.update(symbols=list(symbols.values()),
                  window_start_ms=int(datetime.combine(warmup, time.min, SHANGHAI).timestamp()*1000),
                  window_end_ms=int(datetime.combine(end+timedelta(days=1), time.min, SHANGHAI).timestamp()*1000),
                  allow_download_if_missing=False)
    log = str(args.log.resolve(strict=True))
    porter_hash = verify_porter(args.built_porter)
    start_minute, end_minute = day_number(start)*10000+930, day_number(end)*10000+1500
    fees = json.loads(basefiles['fees'])
    strategy = DateReplayStrategy(day_number(start), day_number(end), str(capital), str(reserve),
                                  args.budget_fraction, fees=fees)
    root.mkdir(parents=True, exist_ok=False)
    data = root/'basefiles'
    data.mkdir()
    for key, content in basefiles.items():
        (data/(key+'.json')).write_bytes(content)
    storage = root/'storage'
    storage.mkdir()
    config = dict(env=dict(mocker='cta'), replayer=dict(
        stime=start_minute, etime=end_minute, tick=False, mode='wtp', history_loader=loader,
        basefiles={role: str(data/(name+'.json')) for role,name in roles.items()},
        fees=str(data/'fees.json'), path=str(storage), store=dict(path=str(storage))))
    previous = Path.cwd()
    try:
        os.chdir(root)
        run_cta_engine(root, config, log, strategy)
    finally:
        os.chdir(previous)
    result = strategy.summary()
    if list(strategy.days) != expected:
        raise RuntimeError('WT 策略收盘回调未覆盖所选区间的全部交易日，请核对日线和交易日历')
    native = root/'outputs_bt'/strategy.name()
    funds = count_rows(native/'funds.csv')
    trades = count_rows(native/'trades.csv')
    if funds != len(expected):
        raise RuntimeError('原生资金曲线与预期调度日数不符')
    provenance = dict(kind=args.history_origin, snapshot_sha256=result['market_sha256'],
                      adjustment='front_ratio', history_start=day_number(warmup), history_end=day_number(end),
                      fees_sha256=hashlib.sha256(basefiles['fees']).hexdigest(),
                      parameters=dict(period='d1', execution_adjustment='none', volume_unit='share',
                                      budget_fraction=args.budget_fraction, fee_reserve_cny=str(reserve)))
    result.update(porter_sha256=porter_hash, source='qmt_proxy', strategy=strategy.name(),
                  funds_rows=funds, trades_rows=trades, provenance=provenance)
    (root/'decisions.json').write_text(json.dumps(strategy.records, ensure_ascii=False, allow_nan=False), encoding='utf8')
    if archive:
        report = publish_result(archive, native, strategy_id=result['strategy_id'], strategy_version=result['strategy_version'],
                                strategy_name=strategy.name(), display_name='八 ETF 共振',
                                initial_capital_cny=str(capital), start=start_minute, end=end_minute,
                                porter_sha256=porter_hash, source='qmt_proxy', provenance=provenance,
                                expected_days=expected, expected_counts={'funds.csv':funds,'trades.csv':trades},
                                decisions=public_decisions(strategy.records))
        print('ARCHIVE', report)
    (root/'result.json').write_text(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2), encoding='utf8')
    print('PASS', root/'result.json')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('start','end'):
        parser.add_argument('--'+key, required=True, type=date.fromisoformat, metavar='YYYY-MM-DD')
    for key in ('base-dir','built-porter','log','output'):
        parser.add_argument('--'+key, required=True, type=Path)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--loader', type=Path)
    source.add_argument('--client-config', type=Path)
    parser.add_argument('--archive-root', type=Path)
    parser.add_argument('--initial-capital-cny', default='1000000')
    parser.add_argument('--fee-reserve-cny', default='5')
    parser.add_argument('--budget-fraction', default=.8, type=float)
    parser.add_argument('--history-origin', choices=('qmt_terminal','local_archive','unspecified'), default='unspecified')
    args = parser.parse_args()
    if sys.platform == 'win32' and globals().get('_wt_preloaded_build') != args.built_porter.resolve():
        parser.error('Windows 请通过 Backtest.cmd 启动，并使用同一构建的 WtBtPorter.dll')
    backtest(args)


if __name__ == '__main__':
    main()
