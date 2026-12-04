"""用标准 wtpy CTA 和冻结原版信号运行历史回测，原生引擎负责持仓、限价条件和撮合。"""
from bisect import bisect_right
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from pathlib import Path

from wtpy import EngineType, WtBtEngine, WTSBarStruct
from wtpy.ExtModuleDefs import BaseExtDataLoader
from wtpy.wrapper.PlatformHelper import PlatformHelper

from guanheng_strategy_native.wtpy_port import CheckedStrategy, WtpyPort
from guanheng_wt_runtime.original_native_contracts import LEGACY_VERSION, MAX_BYTES, OPEN_VERSION
from guanheng_wt_runtime.original_native_replay import OriginalNativeSession, STATE_KEY
from guanheng_wt_runtime.original_opening_replay import OpeningSession, reconcile_opening_trades, verify_opening_fees
from guanheng_wt_runtime.strategy_porter import BacktestConfig, Bar
from guanheng_wt_runtime.strategy_replay_facts import _native_json, admit_native_files


class FrozenBars(BaseExtDataLoader):
    """按证券交付已核验的原始 WT bar，保留分钟撮合所用的原时间。"""

    def __init__(self, series, period):
        self.series = series
        self.period = period

    def load_raw_his_bars(self, stdCode, period, feeder):
        rows = self.series.get(stdCode)
        if period != self.period or not rows:
            return False
        native = (WTSBarStruct * len(rows))()
        for target, row in zip(native, rows):
            target.date, target.time = row.date, row.time
            target.open, target.high, target.low = row.open, row.high, row.low
            target.close, target.settle = row.close, row.settle
            target.vol, target.money = row.vol, row.money
        feeder(native, len(native))
        return True

    load_final_his_bars = load_raw_his_bars


class OriginalStrategy(CheckedStrategy):
    """WT 回调驱动原有逐日及开盘组合规则；会话只使用当前模拟上下文。"""

    def __init__(self, frozen, config, porter_digest):
        super().__init__(config.name)
        self.opening = frozen['strategy']['strategy_version'] == OPEN_VERSION
        if self.opening:
            session = OpeningSession(frozen)
            self.mapping = session.mapping
            self.loader = FrozenBars(session.series, 'm1')
            self.expected_days = session.days
        else:
            session = OriginalNativeSession(frozen)
            self.mapping = session._mapping
            self.loader = FrozenBars(session._series, 'd1')
            self.expected_days = session._days[1:]
            self.bar_days = {symbol: [bar.date for bar in series] for symbol, series in session._series.items()}
        self.session = session
        identities, files = admit_native_files(self.mapping, config)
        self.files = files
        input_id = session.input_id if self.opening else session._input_id
        # 身份绑定本次实际载入的构建和五个冻结配置文件。
        identity = [input_id, str(config.cwd), config.start, config.end, config.name, identities, porter_digest]
        session_id = sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()
        if self.opening:
            verify_opening_fees(session.fee_mode, files['fees'])
            session.session_id = session_id
        else:
            session._fees = json.loads(files['fees'])
            if frozen['strategy']['strategy_version'] != LEGACY_VERSION:
                if any(not fee['byvolume'] and max(fee['close'], fee['closetoday']) >= 1 for fee in session._fees.values()):
                    raise ValueError('原版限价模型费用无效')
            session._session_id = session_id

    def initialize(self, context):
        self.port = WtpyPort(context, self.mapping.values(), 'share')
        if not self.opening:
            self.session._porter = self.port
            self.session._started = True
        self.session._initialize(self.port)

    def calculate(self, context):
        day, minute = context.stra_get_date(), context.stra_get_time()
        if not self.opening and minute == 1500:
            # wtpy 对初始化时没有任何历史的证券，会跳过首次 on_bar。
            # 收盘时只用当前原生时间切片核对缺少的闭合通知，再交给既有核验逻辑。
            for symbol, dates in self.bar_days.items():
                end = bisect_right(dates, day)
                if end and dates[end - 1] not in self.session._closed_dates[symbol]:
                    bars = self.port.get_bars(symbol, 'd1', 1).bars
                    if bars and bars[-1].date == dates[end - 1]:
                        self.session._on_bar(self.port, symbol, 'd1', bars[-1])
        self.session._calculate(self.port, day, minute)

    def on_bar(self, context, stdCode, period, newBar):
        self.dispatch(self.bar, context, stdCode, period, newBar)

    def bar(self, context, symbol, period, raw):
        if self.opening:
            bar = Bar(int(raw['date']), int(raw['time']), raw['open'], raw['high'], raw['low'],
                      raw['close'], raw['settle'], raw['money'], raw['vol'])
        else:
            bar = self.port.daily_bar(raw, raw['vol'], raw['money'])
        self.session._on_bar(self.port, symbol, period, bar)

    def complete(self, native):
        self.check_end()
        records = self.session.records if self.opening else self.session._records
        if tuple(row['trading_date'] for row in records) != tuple(self.expected_days):
            raise ValueError('原版 wtpy 回测未覆盖全部预期调度日')
        if self.opening:
            if self.session.open_row is not None:
                raise ValueError('末日开盘计划未结算')
            with (native / 'trades.csv').open(encoding='utf-8-sig', newline='') as stream:
                reconcile_opening_trades({'records': records}, stream, self.session.fee_mode, check=lambda: None)
        else:
            saved = json.loads((native / ('ud_' + native.name + '.json')).read_bytes())
            if saved != {STATE_KEY: self.session._last_userdata}:
                raise ValueError('wtpy 回测保存的尾日策略状态与读回结果不符')
        return records


def run_backtest(args):
    with args.input.open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('冻结 WT 输入超过协议容量')
    value = _native_json(raw)
    root = args.output.resolve()
    archive = args.archive_root.resolve() if args.archive_root else None
    if archive and (archive.is_relative_to(root) or root.is_relative_to(archive)):
        raise ValueError('运行和发布目录应相互独立')
    if archive:
        try:
            from wtpy_backtest_archive import publish_result
        except ModuleNotFoundError as exc:
            if exc.name != 'wtpy_backtest_archive':
                raise
            raise ValueError('发布观衡归档需要将本工程的 strategies 目录加入 PYTHONPATH') from exc
    actual = Path(find_spec('wtpy.wrapper.WtBtWrapper').origin).parent / PlatformHelper.getModule('WtBtPorter')
    digest = sha256(args.built_porter.read_bytes()).hexdigest()
    if sha256(actual.read_bytes()).hexdigest() != digest:
        raise ValueError('wtpy 加载库与指定构建摘要不一致')
    days = [int(day.replace('-', '')) for day in value['calendar']]
    # 分钟回放在首个执行日上午启动，前日 OHLC 仍由 loader 提供预热。
    # 把引擎时钟放在暖机日收盘前会让 WT 结算暖机日，产生重复资金行。
    start_day = days[1] if value['strategy']['strategy_version'] == OPEN_VERSION else days[0]
    start = start_day * 10000 + 930
    end = days[-1] * 10000 + 1500
    base = args.basefiles.resolve()
    cfg = BacktestConfig(root, root / 'outputs_bt', root / 'storage',
                         *(base / (name + '.json') for name in ('sessions','commodities','contracts','holidays','fees')),
                         start, end, 'original_wtpy')
    strategy = OriginalStrategy(value, cfg, digest)
    native = cfg.output / cfg.name
    log = args.log.resolve(strict=True)
    root.mkdir(parents=True, exist_ok=False)
    base = root / 'basefiles'
    base.mkdir()
    for name, data in strategy.files.items():
        (base / (name + '.json')).write_bytes(data)
    cfg.storage.mkdir()
    files = {key: str(base / (name + '.json')) for key, name in (
        ('session','sessions'),('commodity','commodities'),('contract','contracts'),('holiday','holidays'))}
    config = {'env': {'mocker': 'cta'}, 'replayer': {'stime': start, 'etime': end, 'mode': 'csv',
              'tick': False, 'basefiles': files, 'fees': str(base / 'fees.json'),
              'store': {'path': str(cfg.storage)}, 'path': str(cfg.storage)}}
    prior = Path.cwd()
    try:
        os.chdir(root)
        engine = WtBtEngine(EngineType.ET_CTA, logCfg=str(log), outDir=str(cfg.output))
        try:
            engine.init_with_config(str(root), config)
            engine.set_extended_data_loader(strategy.loader, bAutoTrans=False)
            engine.commitBTConfig()
            engine.set_cta_strategy(strategy)
            engine.run_backtest(bAsync=False)
        finally:
            engine.release_backtest()
        records = strategy.complete(native)
    finally:
        os.chdir(prior)
    (root / 'decisions.json').write_text(json.dumps(records, ensure_ascii=False, allow_nan=False), encoding='utf-8')
    if archive:
        decisions = [{key: row[key] for key in ('trading_date','status','reason','signals','submit_vector')} for row in records]
        path = publish_result(archive, native, strategy_id=value['strategy']['strategy_id'],
                  strategy_version=value['strategy']['strategy_version'], strategy_name=cfg.name,
                  display_name='原版共振', initial_capital_cny=value['policy']['initial_capital_cny'],
                  start=start, end=end, porter_sha256=digest, source='wtpy_callback', expected_days=strategy.expected_days,
                  provenance=dict(kind='local_archive', snapshot_sha256=sha256(raw).hexdigest(),
                      adjustment=value['price_basis'], history_start=days[0], history_end=days[-1],
                      fees_sha256=sha256(strategy.files['fees']).hexdigest(),
                      parameters=dict(algorithm=value['strategy']['algorithm_id'], fee_reserve_cny=value['fee_reserve_cny'])),
                  decisions=decisions)
        print('ARCHIVE', path)
    print('PASS', native)
    return 0
