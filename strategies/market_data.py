"""策略历史配置。WT 原价存储与演示数据严格分开，正式窗口按闭合时间核对。"""
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import sys

SHANGHAI = timezone(timedelta(hours=8))
PERIODS = {'m1': ('min1', 1), 'm5': ('min5', 5), 'd1': ('day', 0)}


def cta_session_file(shared, *, required=False):
    path = (shared or {}).get('session_file')
    if path:
        return Path(path).resolve(strict=True)
    if required:
        raise ValueError('观衡尚未发布共享交易时段，请重新加载部署配置')
    return (Path(__file__).resolve().parents[1] / 'dist/common/sessions.json').resolve(strict=True)


def _manifest_market_section(manifest, purpose):
    if isinstance(manifest.get(purpose), dict) and 'market_data' in manifest[purpose]:
        return manifest[purpose].get('market_data')
    md = manifest.get('market_data')
    if isinstance(md, dict) and purpose in md:
        return md.get(purpose)
    if isinstance(manifest.get(purpose), dict):
        return manifest[purpose].get('market_data')
    return None


def market_config(manifest, purpose, deployment=None, shared=None, *, shared_calendar=False):
    declared = (deployment or {}).get('market_data', _manifest_market_section(manifest, purpose))
    if not isinstance(declared, dict):
        raise ValueError('须显式声明 market_data.mode')
    # 管理器仅提供共享路径，不改变策略清单声明的行情模式和复权口径。
    paths = {key: shared[key] for key in ('storage_root', 'calendar_file') if shared and key in shared}
    cfg = {**paths, **declared}
    if shared_calendar:
        # 常驻 CTA 与采集器统一使用管理器发布的交易日历。
        if not paths.get('calendar_file'):
            raise ValueError('在线策略需要观衡发布的交易日历')
        cfg['calendar_file'] = paths['calendar_file']
    mode = cfg.get('mode')
    demo = manifest.get('id') in ('dual_thrust_etf', 'etf_signal_lab', 'cta_signal_lab', 'hft_if')
    if mode == 'sample_csv':
        if purpose != 'backtest' or not demo or cfg.get('allow_sample_data') is not True:
            raise ValueError('示例数据仅可用于显式选择的演示回测')
        return cfg
    if (mode != 'wt_local' or cfg.get('adjustment') != 'none'
            or cfg.get('allow_sample_data', False) is not False or cfg.get('require_complete', True) is not True):
        raise ValueError('正式行情须指定数据源、原价与完整覆盖，禁止示例数据回退')
    if manifest['id'] == 'resonance_v1' and cfg.get('analysis_adjustment') != 'front_ratio':
        raise ValueError('八 ETF 需要 WT 本地原价日线与等比前复权日线')
    if manifest['engine'] == 'hft' and purpose == 'backtest' and (
            mode != 'wt_local' or cfg.get('archive_tick') is not True):
        raise ValueError('正式 HFT 回测需要已启用 Tick 归档的本地历史')
    if not cfg.get('storage_root') or not cfg.get('calendar_file'):
        raise ValueError('本地行情须提供历史根目录与交易日历')
    root = Path(cfg['storage_root']).resolve(strict=True)
    if not (root/'history/his').is_dir() or purpose == 'online' and not (root/'work/market').is_dir():
        raise ValueError('缺少本地 WT 实时或历史目录')
    cfg['storage_root'] = root
    if manifest['id'] == 'resonance_v1':
        from proxy.exchange_calendar import load_calendar

        cfg['calendar'] = load_calendar(cfg['calendar_file'])
    else:
        cfg['calendar'] = json.loads(Path(cfg['calendar_file']).read_bytes())
    return cfg


def local_days(calendar, first, last):
    if not calendar.get('version') or first > last:
        raise ValueError('缺少有效版本的本地交易日历')
    common = None
    for exchange in ('SH', 'SZ'):
        low, high = calendar['calendar_coverage'][exchange]
        if not low <= int(first.strftime('%Y%m%d')) <= int(last.strftime('%Y%m%d')) <= high:
            raise ValueError('交易日历未覆盖历史窗口')
        closed = calendar['calendar_weekday_closures'][exchange]
        if not isinstance(closed, list) or any(type(n) is not int or not low <= n <= high for n in closed):
            raise ValueError('休市清单无效')
        days = [int(day.strftime('%Y%m%d')) for offset in range((last-first).days+1)
                if (day := first+timedelta(days=offset)).weekday() < 5 and int(day.strftime('%Y%m%d')) not in closed]
        if common is not None and common != days:
            raise ValueError('沪深日历不一致')
        common = days
    return common


def labels(days, period, first, cutoff):
    _, minutes = PERIODS[period]
    for number in days:
        day = datetime.strptime(str(number), '%Y%m%d').replace(tzinfo=SHANGHAI)
        slots = [900] if not minutes else (i for start in (570, 780) for i in range(start+minutes, start+121, minutes))
        for slot in slots:
            close = day + timedelta(minutes=slot)
            if first <= close <= cutoff:
                yield int(close.strftime('%Y%m%d%H%M' if minutes else '%Y%m%d'))


def _online_minute(context):
    # Tick 回调中的 WT 时钟可能指向当前分钟的结束标签，与 Reader 一样只看已闭合分钟。
    strategy = context.stra_get_date() * 10000 + context.stra_get_time()
    return min(strategy, int(datetime.now(SHANGHAI).strftime('%Y%m%d%H%M')))


class MainBars:
    """原版 Porter 在首次有数据时才建立主周期调度。失败后由 Tick 限频重试。"""
    def __init__(self, code, period, count, history):
        self.code, self.period, self.count = code, period, count
        self.history = history
        self.ready = False
        self.attempt = None

    def prepare(self, context):
        if self.ready:
            return True
        minute = _online_minute(context)
        if minute != self.attempt:
            self.attempt = minute
            # 预热与策略计算共用同一套日历和根数校验。窗口不足时不向 WT 请求更早的线。
            try:
                self.history(context, self.code, self.period, self.count)
            except ValueError as error:
                context.stra_log_text(f'{self.code} {self.period} 主周期预热未完成，下一分钟收到 Tick 后重试。{error}')
            else:
                self.ready = True
        return self.ready


def online_bars(cfg, context, code, period, count, history_days):
    """按交易日历核对 WT 提供的已闭合窗口。"""
    if period not in PERIODS or count < 1 or history_days < 1:
        raise ValueError('无效 K 线周期、数量或预热日期')
    cutoff = datetime.strptime(str(_online_minute(context)), '%Y%m%d%H%M').replace(tzinfo=SHANGHAI)
    first = cutoff - timedelta(days=history_days)
    days = local_days(cfg['calendar'], first.date(), cutoff.date())
    target = list(labels(days, period, first, cutoff))[-count:]
    if len(target) != count:
        raise ValueError('历史预热窗口不足')
    native = context.stra_get_bars(code, period, count, isMain=True)
    times = [int(t) for t in native.bartimes] if native is not None else []
    if times != target or len(native.closes) != count:
        actual = len(native.closes) if native is not None else 0
        present = set(times)
        missing = next((stamp for stamp in target if stamp not in present), None)
        detail = f'，首根缺失时间 {missing}' if missing else '，请核对闭合时间顺序和重复项'
        raise ValueError(f'{code} {period} 本地 WT K 线窗口不完整，预期 {count} 根，读到 {actual} 根{detail}')
    return native


class BacktestQmtSource:
    """在第一次取缺口时建立客户端，由回测生命周期关闭。"""

    def __init__(self, config, stubs, stack):
        self.config, self.stubs, self.stack = config, stubs, stack
        self.source = None

    def _source(self):
        if self.source is None:
            sys.path.insert(0, str(Path(self.stubs).resolve(strict=True)))
            from history.bars import HistorySource
            from sdk.python_client import Client

            self.source = HistorySource(self.stack.enter_context(closing(Client(self.config))))
        return self.source

    def query(self, *args, **kwargs):
        return self._source().query(*args, **kwargs)

    def query_daily_suspensions(self, *args):
        return self._source().query_daily_suspensions(*args)


def register_backtest_history(engine, calendar, as_of, stack):
    adapter = os.environ.get('GUANHENG_BACKTEST_ADAPTER_PATH')
    if adapter is None:
        adapter = Path(__file__).resolve().parents[1] / 'src' / 'QmtAdapters'
    sys.path.insert(0, str(adapter))
    from history.wtpy_loader import QmtHistoryLoader

    config = os.environ.get('GUANHENG_BACKTEST_QMT_CONFIG')
    stubs = os.environ.get('GUANHENG_BACKTEST_QMT_STUBS')
    source = BacktestQmtSource(config, stubs, stack) if config and stubs else None
    engine.set_extended_data_loader(QmtHistoryLoader(source, as_of=as_of, calendar=calendar))


def configure_backtest(engine, manifest, values, args, output, *, stack, assets=Path('.')):
    shared_path = getattr(args, 'market_data_config', None)
    shared = json.loads(shared_path.read_bytes()) if shared_path else None
    cfg = market_config(manifest, 'backtest', values, shared)
    _configure_replay(engine, manifest, values, args, output, cfg, assets, stack)
    # sample_csv 是 WT 的回放模式，随包的 HFT 逐笔样本实际为 DSB。
    if cfg['mode'] == 'sample_csv':
        source = 'sample_tick_dsb' if manifest['engine'] == 'hft' else 'sample_csv'
    else:
        source = 'wt_local'
    replay = dict(source=source)
    if args.start:
        replay.update(start=int(args.start.strftime('%Y%m%d0930')), end=int(args.end.strftime('%Y%m%d1500')))
        engine.configBacktest(replay['start'], replay['end'])
    if values is not None:
        settings = dict(values, replay=replay)
        (output/'run-settings.json').write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf8')


def _configure_replay(engine, manifest, values, args, output, cfg, assets, stack):
    mode = cfg['mode']
    common = assets/'../common'
    replay_config = assets/'configbt.yaml'
    if mode == 'sample_csv':
        engine.init(str(common), str(replay_config))
        return None
    import yaml
    spec = manifest.get('backtest') or (manifest.get('market_data') or {}).get('backtest') or {}
    start = args.start or date.fromisoformat(spec['start'])
    end = args.end or date.fromisoformat(spec['end'])
    cutoff = datetime.combine(end, time(15), SHANGHAI)
    if cutoff > datetime.now(SHANGHAI):
        raise ValueError('正式回测时段尚未收盘')
    hft = manifest['engine'] == 'hft'
    instruments = list((values or {}).get('instruments', manifest['instruments']))
    if not instruments:
        raise ValueError('正式回测缺少有效的回测标的')
    contracts = json.loads((common/'qmt_contracts.json').read_bytes())
    parsed_codes = []
    for code in instruments:
        parts = code.split('.')
        if len(parts) != 3:
            raise ValueError(f'正式回测标的代码格式无效: {code}')
        exchange, product, symbol = parts
        if (exchange not in ('SSE', 'SZSE') or product not in ('ETF', 'STK')
                or contracts.get(exchange, {}).get(symbol, {}).get('product') != product):
            raise ValueError(f'正式回测标的缺少本地沪深合约资料: {code}')
        parsed_codes.append((code, exchange, symbol))
    calendar = cfg['calendar']
    days = local_days(calendar, start, end)
    if not days:
        raise ValueError('回测范围内缺少交易日')
    data = yaml.safe_load(replay_config.read_text(encoding='utf8'))
    replay = data['replayer']
    holidays = output/'holidays.json'
    sh, sz = (calendar['calendar_weekday_closures'][exchg] for exchg in ('SH', 'SZ'))
    if sh != sz:
        raise ValueError('沪深日历不一致')
    holidays.write_text(json.dumps({'CHINA': list(map(str, sh))}), encoding='utf8')
    replay.update(mode='wtp', fees=str(common/'fees_etf.json'), basefiles=dict(
        commodity=str(common/'qmt_commodities.json'), contract=str(common/'qmt_contracts.json'),
        session=str(common/'sessions.json'), holiday=str(holidays)))
    if hft:
        from wtpy.wrapper import WtDataHelper
        helper = WtDataHelper()
        for code, exchange, symbol in parsed_codes:
            for day in days:
                path = cfg['storage_root']/'history/his/ticks'/exchange/str(day)/(symbol+'.dsb')
                ticks = helper.read_dsb_ticks(str(path)) if path.is_file() else None
                if ticks is None or not len(ticks) or any(int(row['trading_date']) != day for row in ticks.ndarray):
                    raise ValueError(f'缺少本地 Tick 或交易日不符 {code} {day}')
    else:
        params = (values or {}).get('parameters') or {
            k: v['default'] for k, v in (manifest.get('parameters') or {}).items() if 'default' in v
        }
        period = params.get('period') if 'period' in params else cfg.get('period')
        if period is not None and period not in PERIODS:
            raise ValueError('正式回测周期无效')
        if 'barCnt' in params and 'days' in params and params['barCnt'] < params['days']:
            raise ValueError('正式回测预热根数无效')
        register_backtest_history(engine, calendar, cutoff, stack)
    storage = str(cfg['storage_root']/'history')
    replay.update(store=dict(path=storage), path=storage)
    engine.init_with_config(str(common), data)
