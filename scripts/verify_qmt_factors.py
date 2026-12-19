"""只读对账 510300 日线，两个原生 CTA Porter 均通过才可启用八 ETF 的 WT 复权。"""
import argparse
from contextlib import closing
from datetime import date, datetime, time, timedelta
import json
from math import isclose, isfinite
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from traceback import print_exc
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
ETF = ROOT / 'strategies/strategy_v1_wtpy'
CODE = 'SSE.ETF.510300'
FIELDS = ('open', 'high', 'low', 'close', 'volume', 'amount')


def bootstrap(stubs):
    sys.path[:0] = [str(stubs), str(ROOT/'src/QmtAdapters'), str(ETF),
                    str(ROOT/'apps/guanheng_manager'), str(ROOT/'connectors/qmt_shm/host'),
                    str(ROOT/'connectors/qmt_shm/agent')]


def compare(reference, original, observed):
    if (not reference or [row[0] for row in reference] != [row[0] for row in original]
            or [row[0] for row in reference] != [row[0] for row in observed]):
        raise ValueError('WT 与 QMT 的闭合日线日期不一致')
    if any(not all(isfinite(price) and price > 0 for price in row[1:5])
           for series in (reference, original, observed) for row in series):
        raise ValueError('对账日线存在无效价格')
    anchor = reference[-1][4] / original[-1][4]
    if not isclose(observed[-1][4], original[-1][4], rel_tol=1e-12):
        raise ValueError('WT 前复权窗口的末日未锚定于原价')
    error = 0.
    for vendor, native in zip(reference, observed):
        error = max(error, *(abs(qmt / anchor - wt) for qmt, wt in zip(vendor[1:5], native[1:5])))
        if any(not isclose(qmt, wt, rel_tol=1e-12) for qmt, wt in zip(vendor[5:], native[5:])):
            raise ValueError(f'{vendor[0]} 复权前后成交量或成交额不一致')
    # 510300 的价格精度为 0.001 元。容许 QMT 在该精度四舍五入的一半。
    if not error <= .00050001:
        raise ValueError(f'510300 前复权 OHLC 差额超过半个价格档位：{error:.9f}')
    return error


def worker(purpose, directory):
    from native_runtime import check_wheel
    check_wheel('WtPorter' if purpose == 'online' else 'WtBtPorter', 'WtDataStorage', 'WtDtHelper', runtime=directory)
    from history.bars import Bar, SHANGHAI, from_day
    from history.wtpy_loader import QmtHistoryLoader, prepare_live_history
    from native_history import porter_digest
    from wtpy import BaseCtaStrategy, EngineType, WtBtEngine, WtEngine

    here = Path.cwd()
    evidence = json.loads((here/'input.json').read_bytes())
    raw = evidence['raw']
    end = datetime.combine(from_day(raw[-1][0]), time.min, SHANGHAI)
    bars = tuple(Bar(datetime.combine(from_day(row[0]), time.min, SHANGHAI), *row[1:]) for row in raw)
    archive = SimpleNamespace(query=lambda code, period, start, end, **kw: SimpleNamespace(
        bars=tuple(bar for bar in bars if start <= bar.time < end), complete=True))
    loader = QmtHistoryLoader(archive, as_of=end.replace(hour=15))
    online = purpose == 'online'

    def save_result(rows):
        if not rows or loader.failures:
            raise ValueError(f'{purpose} WT 没有返回有效历史数据')
        result = {'rows': rows, 'porter': porter_digest(engine)}
        if online:
            result['reader'] = digest
        (here/'result.json').write_text(json.dumps(result), encoding='ascii')

    class Probe(BaseCtaStrategy):
        def __init__(self):
            super().__init__('factor_probe')
            self.rows = []

        def on_init(self, context):
            if online:
                try:
                    self.capture(context)
                    save_result(self.rows)
                except Exception:
                    print_exc()
                    os._exit(1)
                # Windows 的行情与交易插件留空。取证后直接退出，避免原生引擎继续启动在线线程。
                os._exit(0)
            else:
                context.stra_prepare_bars(CODE, 'd1', len(raw) - 1, isMain=True)
                context.stra_prepare_bars(CODE + '-', 'd1', len(raw) - 1)

        def on_calculate(self, context):
            if not online:
                self.capture(context)

        def capture(self, context):
            self.rows = []
            for code in (CODE, CODE + '-'):
                found = context.stra_get_bars(code, 'd1', len(raw))
                fields = (*FIELDS[:-1], 'turnover')
                self.rows.append([[int(row['date']), *(float(row[k]) for k in fields)]
                                  for row in found.ndarray] if found is not None else [])

    base = ETF/'basefiles'
    basefiles = dict(session=str(ROOT/'dist/common/sessions.json'), commodity=str(base/'commodities.json'),
                     contract=str(base/'contracts.json'), holiday=str(here/'holidays.json'))
    storage = {'path': str(here/'storage'), 'adjfactor': str(here/'adjfactors.json')}
    probe = Probe()
    if online:
        shutil.copy2(ROOT/'dist/WtRunnerCta/logcfg.yaml', here/'logcfg.yaml')
        engine = WtEngine(EngineType.ET_CTA, logCfg='logcfg.yaml',
                          genDir=str(here/'generated'))
        config = dict(basefiles=basefiles, data=dict(store=dict(module='WtDataStorage', **storage)),
                      env=dict(name='cta', mode='product', product=dict(session='SD0930')),
                      parsers=[], traders=[], executers=[])
        # 让在线 Reader 在历史样本的最后一个收盘时点取线，不向真实账户发起请求。
        from proxy.exchange_calendar import calendar_version
        from history.bars import day_number
        today = datetime.now(SHANGHAI).date()
        closed = [int(d) for d in json.loads((here/'holidays.json').read_bytes())['CHINA']]
        closed.extend(day_number(end.date()+timedelta(days=i)) for i in range(1, (today-end.date()).days+1)
                      if (end.date()+timedelta(days=i)).weekday() < 5)
        calendar = dict(calendar_coverage={k: [raw[0][0], day_number(today)] for k in ('SH', 'SZ')},
                        calendar_weekday_closures={k: closed for k in ('SH', 'SZ')})
        calendar['version'] = calendar_version(calendar)
        digest = prepare_live_history(engine, config, calendar, directory)
        engine.set_extended_data_loader(loader)
        (here/'wt.json').write_text(json.dumps(config), encoding='ascii')
        engine.init(str(base), str(here/'wt.json'))
        engine.commitConfig()
        engine.add_cta_strategy(probe)
        engine.run(False)
        raise RuntimeError('WT 未触发在线策略初始化回调')
    else:
        engine = WtBtEngine(EngineType.ET_CTA, logCfg=str(ROOT/'dist/WtBtRunner/logcfgbt.yaml'), outDir=str(here))
        day = raw[-1][0] * 10000
        config = dict(env=dict(mocker='cta'), replayer=dict(mode='wtp', tick=False, stime=day+930, etime=day+1500,
                      basefiles=basefiles, fees=str(base/'fees.json'), store=storage, **storage))
        engine.init_with_config(str(base), config)
        engine.set_extended_data_loader(loader)
        engine.commitBTConfig()
        engine.set_cta_strategy(probe)
        engine.run_backtest(bAsync=False)
        engine.release_backtest()
        save_result(probe.rows)


def verify(args):
    from guanheng_manager.state import write
    from history.bars import HistorySource, SHANGHAI, day_number, from_day
    from history.factors import FIRST_DAY, PROOF, query_events, read_snapshot, wt_document, wt_rows
    from qmt.proxy.v1.reference_pb2 import RuntimeInfoRequest, TradingDaysRequest
    from sdk.python_client import Client

    archive = args.storage_root.resolve() / 'factors'
    snapshot = read_snapshot(archive)
    record = snapshot['records'][CODE]
    cutoff = day_number(args.end)
    start = datetime.combine(args.start, time.min, SHANGHAI)
    end = datetime.combine(args.end, time(15), SHANGHAI)
    if not start < end <= datetime.now(SHANGHAI):
        raise ValueError('对账须使用已经收盘的日期范围')
    events = wt_rows(record, cutoff)
    if not any(day_number(args.start) < event['date'] <= cutoff for event in events):
        raise ValueError('510300 对账样本须包含除权日及其之前的日线')

    with closing(Client(args.client)) as sdk:
        info = sdk.reference.GetRuntimeInfo(RuntimeInfoRequest(), timeout=sdk.timeout)
        if not (info.role == 'business' and info.agent_ready) or info.account.writes_enabled:
            raise ValueError('对账须使用已握手的业务 Proxy 只读客户端')
        source = HistorySource(sdk)
        actual_events, _ = query_events(sdk, CODE, FIRST_DAY, args.end)
        if actual_events != [row for row in record['events'] if row[0] <= cutoff]:
            raise ValueError('全推归档因子与业务 QMT 查询的事件不一致')
        request = TradingDaysRequest(exchange='SH', first_day=day_number(args.start), last_day=cutoff)
        days = list(sdk.reference.GetTradingDays(request, timeout=sdk.timeout).days)
        all_rows = []
        for adjust in ('none', 'front_ratio'):
            result = source.query(CODE, 'd1', start, end, as_of=end, adjustment=adjust)
            rows = [[day_number(row.time.date()), *(getattr(row, key) for key in FIELDS)]
                    for row in result.bars]
            if not result.complete or [row[0] for row in rows] != days:
                raise ValueError(f'510300 {adjust} 样本日线覆盖不完整')
            all_rows.append(rows)

    raw, front = all_rows
    if (not raw or raw[-1][0] != cutoff or not any(abs(wt[4] / qmt[4] - front[-1][4] / raw[-1][4]) > 1e-5
                                                  for wt, qmt in zip(front, raw))):
        raise ValueError('对账区间须以交易日结束，并含实际发生前复权变化的样本')
    porters, errors = {}, {}
    build = ROOT/'build'
    build.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=build, prefix='verify-510300-') as directory:
        for purpose in ('online', 'backtest'):
            path = Path(directory)/purpose
            path.mkdir()
            write(path/'input.json', {'raw': raw})
            write(path/'adjfactors.json', wt_document({CODE: record}, cutoff))
            holidays = [day for offset in range((args.end-args.start).days+1)
                        if (day := day_number(args.start + timedelta(days=offset))) not in days
                        and from_day(day).weekday() < 5]
            write(path/'holidays.json', {'CHINA': list(map(str, holidays))})
            subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--stubs', str(args.stubs.resolve()),
                            '--reader-dir', str(args.reader_dir.resolve()), '--worker', purpose], cwd=path, check=True, timeout=90)
            result = json.loads((path/'result.json').read_bytes())
            wt_raw, wt_front = result['rows']
            if compare(raw, raw, wt_raw) > 1e-10:
                raise ValueError(f'{purpose} WT 原价与 QMT 不一致')
            errors[purpose] = compare(front, raw, wt_front)
            porters[purpose] = result['porter']
            if purpose == 'online':
                reader = result['reader']
    proof = dict(schema=1, code=CODE, source_id=snapshot['source_id'], factors=events, through=cutoff,
                 porters=porters, reader=reader, rows=len(raw), max_ohlc_error=errors)
    if args.activate:
        current = read_snapshot(archive)
        if (current['source_id'] != snapshot['source_id']
                or wt_rows(current['records'][CODE], cutoff) != events):
            raise ValueError('对账期间全推复权因子发生变化，请重试')
        write(archive/PROOF, proof)
    print(json.dumps(proof, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stubs', type=Path, required=True)
    parser.add_argument('--client', type=Path)
    parser.add_argument('--storage-root', type=Path)
    parser.add_argument('--start', type=date.fromisoformat)
    parser.add_argument('--end', type=date.fromisoformat)
    parser.add_argument('--activate', action='store_true', help='两种原生读取都通过后写入启用凭证')
    parser.add_argument('--reader-dir', type=Path, default=ROOT/'build/wt-native/runtime')
    parser.add_argument('--worker', choices=('online', 'backtest'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    bootstrap(args.stubs.resolve(strict=True))
    if args.worker:
        worker(args.worker, args.reader_dir)
    elif not all((args.client, args.storage_root, args.start, args.end)):
        parser.error('须指定 --client、--storage-root、--start 和 --end')
    else:
        verify(args)


if __name__ == '__main__':
    main()
