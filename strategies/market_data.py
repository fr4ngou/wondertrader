"""策略历史配置。WT 原价存储与演示数据严格分开，正式窗口按闭合时间核对。"""
from datetime import date, datetime, time, timedelta, timezone
import json
import logging
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

SHANGHAI = timezone(timedelta(hours=8))
PERIODS = {'m1': ('min1', 1), 'm5': ('min5', 5), 'd1': ('day', 0)}


class ReaderSession:
    """在打开映射前登记。只有进程真实退出后，调度器才可移除登记并清理 DMB。"""

    def __init__(self, root, run_id, *, managed, cli=False):
        if __package__:
            from .host.process_identity import atomic_write_json, current_process_record
        else:
            from host.process_identity import atomic_write_json, current_process_record

        self.work = Path(root) / 'work'
        self.cli = cli
        self.managed = managed
        self.started = datetime.now(SHANGHAI).date()
        # 不同状态目录可复用 run_id。按进程实例单独登记，不能相互覆盖。
        record = dict(current_process_record(run_id), reader_id=uuid4().hex)
        atomic_write_json(self.work / 'strategy-readers' / f"{record['reader_id']}.json", record)
        if managed and not (self.work / f'strategy-data-ready-{self.started:%Y%m%d}').is_file():
            raise ValueError('采集器尚未核对今天的盘中缓存，请稍后再启动')
        if self.closing(starting=True):
            raise ValueError('盘中缓存待清理或已收盘，暂停在线策略启动')

    def closing(self, *, starting=False):
        now = datetime.now(SHANGHAI)
        if now.date() != self.started:
            return True
        day = self.started.strftime('%Y%m%d')
        if (self.work / f'strategy-recovery-required-{day}').is_file():
            return True
        if (starting or self.cli) and (self.work / f'strategy-drain-request-{day}').is_file():
            return True
        # 托管进程优先响应观衡的 stop-request，Web 故障时在清理前自行排空。
        cutoff = time(15, 5) if starting or self.cli else time(15, 30)
        return (self.managed and now.time() >= cutoff
                or (self.work / f'strategy-drained-{day}').is_file())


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
        # 在线策略 与采集器统一使用管理器发布的交易日历。
        if not paths.get('calendar_file'):
            raise ValueError('在线策略需要观衡发布的交易日历')
        cfg['calendar_file'] = paths['calendar_file']
        if purpose == 'online' and shared.get('collection_enabled'):
            cfg['storage_root'] = paths['storage_root']
    mode = cfg.get('mode')
    demo = manifest.get('id') in ('dual_thrust_etf', 'go_dual_thrust_demo', 'etf_signal_lab', 'cta_signal_lab', 'hft_if')
    if mode == 'sample_csv':
        if purpose != 'backtest' or not demo or cfg.get('allow_sample_data') is not True:
            raise ValueError('示例数据仅可用于显式选择的演示回测')
        return cfg
    if (mode != 'wt_local' or cfg.get('adjustment') != 'none'
            or cfg.get('allow_sample_data', False) is not False or cfg.get('require_complete', True) is not True):
        raise ValueError('正式行情须使用本地原价并满足策略样本要求，禁止示例数据回退')
    if manifest['engine'] == 'hft' and purpose == 'backtest' and (
            mode != 'wt_local' or cfg.get('archive_tick') is not True):
        raise ValueError('正式 HFT 回测需要已启用 Tick 归档的本地历史')
    if not cfg.get('storage_root') or not cfg.get('calendar_file'):
        raise ValueError('本地行情须提供历史根目录与交易日历')
    root = Path(cfg['storage_root']).resolve(strict=True)
    if not (root/'history/his').is_dir():
        raise ValueError('缺少本地 WT 历史目录')
    cfg['storage_root'] = root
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


def _online_minute(context, now):
    # Tick 回调中的 WT 时钟可能指向当前分钟的结束标签，与 Reader 一样只看已闭合分钟。
    strategy = context.stra_get_date() * 10000 + context.stra_get_time()
    if strategy >= int(now.strftime('%Y%m%d%H%M')):
        return now.replace(second=0, microsecond=0)
    return datetime.strptime(str(strategy), '%Y%m%d%H%M').replace(tzinfo=SHANGHAI)


def _last_minute_close(clock, minutes):
    # SD0930 的闭合标签，按当日零点起算的分钟数表示；午休时保持上午末根。
    for start in (780, 570):
        if clock >= start + minutes:
            return start + min(clock - start, 120) // minutes * minutes
    return None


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
        attempt = _online_minute(context, datetime.now(SHANGHAI))
        if self.attempt != attempt:
            self.attempt = attempt
            # 预热与策略计算共用同一套日历和根数校验。窗口不足时不向 WT 请求更早的线。
            try:
                self.history(context, self.code, self.period, self.count)
            except ValueError as error:
                context.stra_log_text(f'{self.code} {self.period} 主周期预热未完成，后续收到 Tick 时重试。{error}')
            else:
                self.ready = True
        return self.ready


def online_bars(cfg, context, code, period, count):
    """主周期要求足够的样本、严格递增的时间和当前已闭合信号，不强求历史连续。"""
    if period not in PERIODS or count < 1:
        raise ValueError('无效 K 线周期或数量')
    cutoff = _online_minute(context, datetime.now(SHANGHAI))
    today = cutoff.date()
    trading = local_days(cfg['calendar'], today, today)
    day = int(today.strftime('%Y%m%d'))
    minutes = PERIODS[period][1]
    # 只核对今天最新应到的闭合标签。开盘前及日线收盘前允许历史末日因停牌等原因提前。
    latest = None
    if trading:
        clock = cutoff.hour * 60 + cutoff.minute
        if minutes:
            close = _last_minute_close(clock, minutes)
            if close is not None:
                latest = day * 10000 + close // 60 * 100 + close % 60
        elif clock >= 900:
            latest = day
    native = context.stra_get_bars(code, period, count, isMain=True)
    times = [int(t) for t in native.bartimes] if native is not None else []
    actual = len(native.closes) if native is not None else 0
    if actual != count or len(times) != count:
        raise ValueError(f'{code} {period} 本地 WT K 线窗口不完整，预期 {count} 根，读到 {actual} 根')
    if any(a >= b for a, b in zip(times, times[1:])):
        raise ValueError(f'{code} {period} WT K 线时间乱序或重复')
    if latest is not None and times[-1] != latest:
        raise ValueError(f'{code} {period} 末根 K 线时间应为 {latest}，读到 {times[-1]}')
    if latest is None and times[-1] >= (day * 10000 if minutes else day):
        raise ValueError(f'{code} {period} WT K 线尚未闭合')
    return native


def online_store(market, template=None):
    """原生 Reader 在共享目录下分别读取 rt 和 his。"""
    store = dict(template or {})
    store.pop('his_path', None)
    store['path'] = str(market['storage_root'] / 'history')
    return store


def configure_backtest(engine, manifest, values, args, output, *, assets=Path('.'), timelines=None):
    shared_path = getattr(args, 'market_data_config', None)
    shared = json.loads(shared_path.read_bytes()) if shared_path else None
    cfg = market_config(manifest, 'backtest', values, shared)
    options = {} if timelines is None else {'timelines': timelines}
    _configure_replay(engine, manifest, values, args, output, cfg, assets, **options)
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


def _check_replay_bars(helper, path, period, first, last, *, days=None, timelines=None, code=None):
    # 原生 HisDataReplayer 不再提供工程扩展的历史错误查询接口。
    if not path.is_file():
        raise ValueError(f'缺少本地回测 K 线文件 {path}')
    bars = helper.read_dsb_bars(str(path))
    if bars is None or not len(bars.ndarray):
        raise ValueError(f'无法读取本地回测 K 线 {path}')
    labels = bars.ndarray['date'] if period == 'd1' else bars.ndarray['time'] + 199000000000
    if (labels[1:] <= labels[:-1]).any():
        raise ValueError(f'本地回测 K 线时间乱序或重复 {path}')
    divisor = 1 if period == 'd1' else 10000
    start = labels.searchsorted(first * divisor)
    if start == len(labels) or int(labels[start]) // divisor > last:
        raise ValueError(f'本地 K 线未覆盖回测区间 {path}')
    if timelines is not None:
        end = labels.searchsorted((last + 1) * divisor)
        timelines[code] = labels[start:end].copy()
    if days is None:
        return

    # 按交易日定位首根记录，避免按分钟展开全量日历。停牌或上市前无行情均可正常回放。
    starts = labels.searchsorted([day * divisor for day in days])
    missing = {day for day, index in zip(days, starts)
               if index == len(labels) or int(labels[index]) // divisor != day}
    if not missing:
        return
    if len(missing) == len(days):
        raise ValueError(f'本地 K 线未覆盖回测交易日 {path}')

    # 仅在归档记录与当前文件摘要匹配、且明确记载有该日数据时判定矛盾。
    root = path.parents[3]
    evidence = root / '.coverage' / path.relative_to(root).with_suffix('.json')
    try:
        record = json.loads(evidence.read_bytes())
    except (OSError, ValueError):
        record = None
    if isinstance(record, dict) and isinstance(record.get('days'), list):
        conflict = missing.intersection(day for day in record['days'] if type(day) is int)
        if conflict and record.get('sha256') == sha256(path.read_bytes()).hexdigest():
            raise ValueError(f'本地 K 线缺少归档已核实的交易日 {min(conflict)} {path}')
    edges = sorted(missing.intersection((first, last)))
    if edges:
        logging.getLogger(__name__).warning('回测边界 %s 无 K 线，可能停牌或未覆盖，按实际数据回放 %s', edges, path)


def _configure_replay(engine, manifest, values, args, output, cfg, assets, timelines=None):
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
    instruments = (values or {}).get('instruments', spec.get('instruments', manifest.get('instruments')))
    if not isinstance(instruments, (list, tuple)) or not instruments:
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
        if period is not None:
            from wtpy.wrapper import WtDataHelper
            helper = WtDataHelper()
            for code, exchange, symbol in parsed_codes:
                path = cfg['storage_root'] / 'history/his' / PERIODS[period][0] / exchange / (symbol + '.dsb')
                _check_replay_bars(helper, path, period, days[0], days[-1], days=days,
                                   timelines=timelines, code=code)
    storage = str(cfg['storage_root']/'history')
    replay.update(store=dict(path=storage), path=storage)
    engine.init_with_config(str(common), data)
