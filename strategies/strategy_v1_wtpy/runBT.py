"""八 ETF 日线 CTA 回测。策略通过 WT 读取日线，QMT 仅提供历史与交易日历。"""
import argparse
from hashlib import sha256
import json
import os
import sys
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent))
from backtest_paths import backtest_run
from market_data import market_config

sys.path.insert(0, str(ROOT / 'src' / 'QmtAdapters'))


def replay_calendar(calendar, start, end):
    """优先取一年预热日历。若配对覆盖较短，仅收窄预热，回测起止日保持原样。"""
    import grpc

    first = start - timedelta(days=365)
    try:
        return first, list(calendar(first, end))
    except grpc.RpcError as error:
        if error.code() != grpc.StatusCode.FAILED_PRECONDITION:
            raise
    # 实际回测区间也被拒绝时，保留上游错误。只在已知可查询的边界内找最早预热日。
    accepted = start
    days = list(calendar(accepted, end))
    rejected = first
    while (accepted - rejected).days > 1:
        middle = rejected + timedelta(days=(accepted - rejected).days // 2)
        try:
            candidate = list(calendar(middle, end))
        except grpc.RpcError as error:
            if error.code() != grpc.StatusCode.FAILED_PRECONDITION:
                raise
            rejected = middle
        else:
            accepted, days = middle, candidate
    return accepted, days


def run(start, end, source, calendar, *, capital='1000000', reserve='5', budget=.8, settings=None):
    market_config(json.loads((HERE/'strategy.json').read_bytes()), 'backtest', settings)
    from wtpy import EngineType, WtBtEngine
    from history.bars import SHANGHAI, day_number
    from history.wtpy_loader import QmtHistoryLoader
    from strategy import DateReplayStrategy
    if start > end or not (Decimal(capital).is_finite() and Decimal(reserve).is_finite()
                           and Decimal(capital) > Decimal(reserve) >= 0 and 0 < budget <= .95):
        raise ValueError('日期范围、本金、预留费用或预算比例无效')
    warmup, days = replay_calendar(calendar, start, end)
    if not days or days != sorted(set(days)) or not warmup <= days[0] <= days[-1] <= end:
        raise ValueError('交易日历为空、乱序或超出查询范围')
    expected = [day_number(d) for d in days if start <= d]
    if not expected:
        raise ValueError('回测区间没有交易日')
    with backtest_run('resonance_v1') as output:
        sessions = set(days)
        holidays = [str(day_number(d)) for n in range((end-warmup).days+1)
                    if (d := warmup + timedelta(days=n)).weekday() < 5 and d not in sessions]
        (output/'holidays.json').write_text(json.dumps({'CHINA': holidays}), encoding='utf8')
        base = HERE / 'basefiles'
        files = {k: str(base/(v+'.json')) for k,v in (
            ('session','sessions'), ('commodity','commodities'), ('contract','contracts'))}
        files['holiday'] = str(output/'holidays.json')
        fees_path = base/'fees.json'
        storage = str(output/'storage')
        config = dict(env=dict(mocker='cta'), replayer=dict(stime=day_number(start)*10000+930,
            etime=day_number(end)*10000+1500, tick=False, mode='wtp', basefiles=files,
            fees=str(fees_path), store=dict(path=storage), path=storage))

        class EtfLoader(QmtHistoryLoader):
            def load_final_his_bars(self, stdCode, period, feeder):
                if stdCode.endswith('-'):
                    return self._load_series(stdCode, stdCode[:-1], period, feeder, adjustment='front_ratio')
                return self._load_series(stdCode, stdCode, period, feeder, adjustment='none')

        until = datetime.combine(end+timedelta(days=1), time.min, SHANGHAI)
        loader = EtfLoader(source, datetime.combine(warmup, time.min, SHANGHAI), until,
                           as_of=min(until, datetime.now(SHANGHAI)))
        strategy = DateReplayStrategy(day_number(start), day_number(end), capital, reserve, budget,
                                      sessions=[day_number(d) for d in days], fees=json.loads(fees_path.read_bytes()))
        previous = Path.cwd()
        os.chdir(output)
        try:
            engine = WtBtEngine(EngineType.ET_CTA, logCfg=str(ROOT/'dist/WtBtRunner/logcfgbt.yaml'),
                                outDir=str(output))
            try:
                porter_hash = sha256(Path(engine.__wrapper__.api._name).read_bytes()).hexdigest()
                engine.init_with_config(str(base), config)
                engine.set_extended_data_loader(loader, bAutoTrans=False)
                engine.commitBTConfig()
                slippage = (settings or {}).get('slippage', {})
                engine.set_cta_strategy(strategy, slippage=slippage.get('value', 0),
                                        isRatioSlp=slippage.get('unit') == 'bps')
                engine.run_backtest(bAsync=False)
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
        summary.update(start=config['replayer']['stime'], end=config['replayer']['etime'], source='qmt_proxy',
                       porter_sha256=porter_hash, raw_adjustment='none', adjustment='front_ratio', history_start=day_number(warmup),
                       history_end=day_number(end), fees_sha256=sha256(fees_path.read_bytes()).hexdigest(),
                       parameters=dict(budget_fraction=budget, fee_reserve_cny=reserve))
        (output/'result.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf8')
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', required=True, type=date.fromisoformat)
    parser.add_argument('--end', required=True, type=date.fromisoformat)
    parser.add_argument('--client', required=True, type=Path, help='当前配对的 SDK 客户端配置')
    parser.add_argument('--stubs', required=True, type=Path, help='生成的 Python 协议桩目录')
    parser.add_argument('--capital', type=float)
    parser.add_argument('--fee-reserve', type=float)
    parser.add_argument('--budget-fraction', type=float)
    parser.add_argument('--settings', type=Path)
    args = parser.parse_args()
    from launch_settings import effective_settings
    settings = effective_settings(args.settings, dict(capital=args.capital, fee_reserve=args.fee_reserve,
                                                     budget_fraction=args.budget_fraction))
    params = settings['parameters']
    sys.path.insert(0, str(args.stubs.resolve(strict=True)))
    import grpc
    from qmt.proxy.v1 import history_pb2_grpc, reference_pb2 as ref, reference_pb2_grpc
    from history.bars import HistorySource, day_number, from_day
    config = json.loads(args.client.read_bytes())
    creds = grpc.ssl_channel_credentials(*[(args.client.parent/config[k]).read_bytes()
                                           for k in ('ca_file', 'key_file', 'cert_file')])
    with grpc.secure_channel(config['endpoint'], creds) as channel:
        sdk = SimpleNamespace(history=history_pb2_grpc.HistoryServiceStub(channel),
                              reference=reference_pb2_grpc.ReferenceDataServiceStub(channel),
                              timeout=config['timeout_ms']/1000)

        def calendar(first, last):
            def exchange_days(exchange):
                request = ref.TradingDaysRequest(exchange=exchange, first_day=day_number(first),
                                                 last_day=day_number(last))
                return [from_day(n) for n in sdk.reference.GetTradingDays(request, timeout=sdk.timeout).days]
            days = exchange_days('SH')
            if days != exchange_days('SZ'):
                raise ValueError('沪深交易日历不一致')
            return days

        print(run(args.start, args.end, HistorySource(sdk), calendar,
                  capital=str(params['capital']),
                  reserve=str(params['fee_reserve']),
                  budget=params['budget_fraction'], settings=settings))


if __name__ == '__main__':
    main()
