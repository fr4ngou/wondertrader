"""策略历史配置。WT 原价存储与演示数据严格分开，正式窗口按闭合时间核对。"""
from datetime import date, datetime, time, timedelta, timezone
import json
from math import isfinite
from pathlib import Path
from types import SimpleNamespace

SHANGHAI = timezone(timedelta(hours=8))
PERIODS = {'m1': ('min1', 1), 'm5': ('min5', 5), 'd1': ('day', 0)}


def market_config(manifest, purpose, deployment=None, shared=None):
    declared = (deployment or {}).get('market_data', manifest[purpose].get('market_data'))
    if not isinstance(declared, dict):
        raise ValueError('须显式声明 market_data.mode')
    cfg = {**(shared or {}), **declared}
    mode = cfg.get('mode')
    demo = manifest['id'] in ('dual_thrust_etf', 'hft_if')
    if mode == 'sample_csv':
        if purpose != 'backtest' or not demo or cfg.get('allow_sample_data') is not True:
            raise ValueError('示例数据仅可用于显式选择的演示回测')
        return cfg
    if (mode not in ('wt_local', 'qmt_proxy', 'wt_local_with_qmt') or cfg.get('adjustment') != 'none'
            or cfg.get('allow_sample_data', False) is not False or cfg.get('require_complete', True) is not True):
        raise ValueError('正式行情须指定数据源、原价与完整覆盖，禁止示例数据回退')
    if manifest['id'] == 'resonance_v1' and (
            mode != 'qmt_proxy' or cfg.get('analysis_adjustment') != 'front_ratio'):
        raise ValueError('八 ETF 须使用 qmt_proxy 的 none 与 front_ratio 双序列')
    if manifest['engine'] == 'hft' and purpose == 'backtest' and (
            mode != 'wt_local' or cfg.get('archive_tick') is not True):
        raise ValueError('正式 HFT 回测需要已启用 Tick 归档的本地历史')
    if mode != 'qmt_proxy':
        if not cfg.get('storage_root') or not cfg.get('calendar_file'):
            raise ValueError('本地行情须提供历史根目录与交易日历')
        root = Path(cfg['storage_root']).resolve(strict=True)
        if not (root/'history/his').is_dir() or purpose == 'online' and not (root/'work/market').is_dir():
            raise ValueError('缺少本地 WT 实时或历史目录')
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


def labels(days, period, first, cutoff):
    _, minutes = PERIODS[period]
    for number in days:
        day = datetime.strptime(str(number), '%Y%m%d').replace(tzinfo=SHANGHAI)
        slots = [900] if not minutes else (i for start in (570, 780) for i in range(start+minutes, start+121, minutes))
        for slot in slots:
            close = day + timedelta(minutes=slot)
            if first <= close <= cutoff:
                yield int(close.strftime('%Y%m%d%H%M' if minutes else '%Y%m%d'))


def proxy_days(sdk, code, first, last):
    from qmt.proxy.v1.reference_pb2 import TradingDaysRequest
    exchange = {'SSE': 'SH', 'SZSE': 'SZ'}[code.split('.')[0]]
    query = TradingDaysRequest(exchange=exchange, first_day=int(first.strftime('%Y%m%d')),
                               last_day=int(last.strftime('%Y%m%d')))
    days = list(sdk.reference.GetTradingDays(query, timeout=sdk.timeout).days)
    if days != sorted(set(days)) or any(not query.first_day <= day <= query.last_day for day in days):
        raise ValueError('Proxy 交易日历无效')
    return days


def proxy_bars(source, code, period, target, cutoff):
    minutes = PERIODS[period][1]
    start = datetime.strptime(str(target[0]), '%Y%m%d%H%M' if minutes else '%Y%m%d').replace(tzinfo=SHANGHAI)
    delta = timedelta(minutes=minutes)
    result = source.query(code, period, start-delta, cutoff, as_of=cutoff, adjustment='none')
    actual = [int((b.start+delta).strftime('%Y%m%d%H%M' if minutes else '%Y%m%d')) for b in result.bars]
    if (not result.complete or result.gaps or result.source != 'qmt' or actual != target
            or any(b.start.second or b.start.microsecond or not minutes and b.start.time() != time.min
                   for b in result.bars)):
        raise ValueError('Proxy 原价 K 线覆盖不完整或闭合时间不符')
    return result.bars


def online_bars(cfg, source, context, code, period, count, history_days):
    """每次检查 WT 实际返回值，短缓存、重复、漏柱时在混合模式重查整段。"""
    if period not in PERIODS or count < 1 or history_days < 1:
        raise ValueError('无效 K 线周期、数量或预热日期')
    cutoff = datetime.strptime(f'{context.stra_get_date():08d}{context.stra_get_time():04d}',
                               '%Y%m%d%H%M').replace(tzinfo=SHANGHAI)
    first = cutoff - timedelta(days=history_days)
    if cfg['mode'] == 'qmt_proxy':
        days = proxy_days(source.sdk, code, first.date(), cutoff.date())
    else:
        days = local_days(cfg['calendar'], first.date(), cutoff.date())
    target = list(labels(days, period, first, cutoff))[-count:]
    if len(target) != count:
        raise ValueError('历史预热窗口不足')
    if cfg['mode'] != 'qmt_proxy':
        native = context.stra_get_bars(code, period, count, isMain=True)
        if native is not None and [int(t) for t in native.bartimes] == target and len(native.closes) == count:
            return native
        if cfg['mode'] == 'wt_local':
            raise ValueError('本地 WT 缺少闭合 K 线')
        if days != proxy_days(source.sdk, code, first.date(), cutoff.date()):
            raise ValueError('本地与 Proxy 交易日历不一致')
    rows = proxy_bars(source, code, period, target, cutoff)
    return SimpleNamespace(**{key+'s': [getattr(b, key) for b in rows] for key in ('open','high','low','close')})


def _sdk(args, stack):
    import sys
    if not args.stubs or not args.client:
        raise ValueError('回测数据源需要 Proxy 连接与协议目录')
    sys.path[:0] = [str(args.adapters.resolve(strict=True)), str(args.stubs.resolve(strict=True))]
    import grpc
    from qmt.proxy.v1 import history_pb2_grpc, reference_pb2_grpc
    cfg = json.loads(args.client.read_bytes())
    creds = grpc.ssl_channel_credentials(*[(args.client.parent/cfg[key]).read_bytes()
                                           for key in ('ca_file', 'key_file', 'cert_file')])
    channel = stack.enter_context(grpc.secure_channel(cfg['endpoint'], creds))
    return SimpleNamespace(history=history_pb2_grpc.HistoryServiceStub(channel),
                           reference=reference_pb2_grpc.ReferenceDataServiceStub(channel),
                           timeout=cfg['timeout_ms']/1000)


def _check_local(cfg, code, period, target):
    from wtpy.wrapper import WtDataHelper
    exchange, _, symbol = code.split('.')
    path = cfg['storage_root']/'history/his'/PERIODS[period][0]/exchange/(symbol+'.dsb')
    stored = WtDataHelper().read_dsb_bars(str(path)) if path.is_file() else None
    if stored is None:
        return False
    rows = []
    for row in stored.ndarray:
        label = int(row['date']) if period == 'd1' else int(row['time'])+199000000000
        if target[0] <= label <= target[-1]:
            if not all(isfinite(row[k]) and row[k] > 0 for k in ('open', 'high', 'low', 'close')):
                return False
            rows.append(label)
    return rows == target


def _proxy_loader(sdk, code, period, target, start, cutoff):
    from history.bars import HistorySource
    from history.wtpy_loader import QmtHistoryLoader

    class Validated(HistorySource):
        def query(self, symbol, interval, *args, **kwargs):
            if (symbol, interval) != (code, period) or kwargs.get('adjustment', 'none') != 'none':
                raise ValueError('回测历史请求标的、周期或复权方式发生变化')
            rows = proxy_bars(HistorySource(sdk), code, period, target, cutoff)
            return SimpleNamespace(bars=rows, complete=True)

    return QmtHistoryLoader(Validated(sdk), start, cutoff, as_of=cutoff)


def configure_backtest(engine, manifest, values, args, output, stack):
    cfg = market_config(manifest, 'backtest', values)
    loader = _configure_replay(engine, manifest, values, args, output, stack, cfg)
    # sample_csv 是 WT 的回放模式，随包的 HFT 逐笔样本实际为 DSB。
    # 混合模式只走一条历史读取通道，须记录检查本地覆盖后的选择。
    if cfg['mode'] == 'sample_csv':
        source = 'sample_tick_dsb' if manifest['engine'] == 'hft' else 'sample_csv'
    else:
        source = 'qmt_proxy' if loader is not None else 'wt_local'
    replay = dict(source=source)
    if args.start:
        replay.update(start=int(args.start.strftime('%Y%m%d0930')), end=int(args.end.strftime('%Y%m%d1500')))
        engine.configBacktest(replay['start'], replay['end'])
    if values is not None:
        settings = dict(values, replay=replay)
        (output/'run-settings.json').write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf8')
    return loader


def _configure_replay(engine, manifest, values, args, output, stack, cfg):
    mode = cfg['mode']
    if mode == 'sample_csv':
        engine.init('../common', 'configbt.yaml')
        return None
    import yaml
    spec = manifest['backtest']
    start = args.start or date.fromisoformat(spec['start'])
    end = args.end or date.fromisoformat(spec['end'])
    cutoff = datetime.combine(end, time(15), SHANGHAI)
    if cutoff > datetime.now(SHANGHAI):
        raise ValueError('正式回测时段尚未收盘')
    hft = manifest['engine'] == 'hft'
    code, = (values or {}).get('instruments', manifest['instruments'])
    exchange, product, symbol = code.split('.')
    contracts = json.loads(Path('../common/qmt_contracts.json').read_bytes())
    if (exchange not in ('SSE', 'SZSE') or product not in ('ETF', 'STK')
            or contracts.get(exchange, {}).get(symbol, {}).get('product') != product):
        raise ValueError('正式回测标的缺少本地沪深合约资料')
    warmup = cfg.get('history_days', 30)
    if type(warmup) is not int or not 1 <= warmup <= 3660:
        raise ValueError('须指定有效的预热天数')
    first = start if hft else start - timedelta(days=warmup)
    sdk = _sdk(args, stack) if mode != 'wt_local' else None
    days = proxy_days(sdk, code, first, end) if mode == 'qmt_proxy' else local_days(cfg['calendar'], first, end)
    if not days or days[-1] < int(start.strftime('%Y%m%d')):
        raise ValueError('回测范围内缺少交易日')
    data = yaml.safe_load(Path('configbt.yaml').read_text(encoding='utf8'))
    replay = data['replayer']
    holidays = output/'holidays.json'
    sessions = set(days)
    closed = [day.strftime('%Y%m%d') for i in range((end-first).days+1)
              if (day := first+timedelta(days=i)).weekday() < 5 and int(day.strftime('%Y%m%d')) not in sessions]
    holidays.write_text(json.dumps({'CHINA': closed}), encoding='utf8')
    replay.update(mode='wtp', fees='../common/fees_etf.json', basefiles=dict(
        commodity='../common/qmt_commodities.json', contract='../common/qmt_contracts.json',
        session='../common/sessions.json', holiday=str(holidays)))
    loader = None
    if hft:
        from wtpy.wrapper import WtDataHelper
        helper = WtDataHelper()
        for day in days:
            path = cfg['storage_root']/'history/his/ticks'/exchange/str(day)/(symbol+'.dsb')
            ticks = helper.read_dsb_ticks(str(path)) if path.is_file() else None
            if ticks is None or not len(ticks) or any(int(row['trading_date']) != day for row in ticks.ndarray):
                raise ValueError(f'缺少本地 Tick 或交易日不符 {code} {day}')
    else:
        params = (values or {}).get('parameters') or {k: v['default'] for k,v in manifest['parameters'].items()}
        period, count = params['period'], params['barCnt']
        if period not in PERIODS or count < params['days']:
            raise ValueError('正式回测周期或预热根数无效')
        begin = datetime.combine(first, time.min, SHANGHAI)
        all_labels = list(labels(days, period, begin, cutoff))
        boundary = int(start.strftime('%Y%m%d' if period == 'd1' else '%Y%m%d0000'))
        prior = sum(n < boundary for n in all_labels)
        if prior < count:
            raise ValueError('正式回测缺少预热交易日')
        target = all_labels[prior-count:]
        if mode == 'qmt_proxy' or not _check_local(cfg, code, period, target):
            if mode == 'wt_local':
                raise ValueError('本地历史不足，指定范围存在缺口')
            if mode == 'wt_local_with_qmt' and days != proxy_days(sdk, code, first, end):
                raise ValueError('本地与 Proxy 交易日历不一致')
            loader = _proxy_loader(sdk, code, period, target, begin, cutoff)
    storage = str(output/'storage' if loader else cfg['storage_root']/'history')
    replay.update(store=dict(path=storage), path=storage)
    engine.init_with_config('../common', data)
    if loader:
        engine.set_extended_data_loader(loader, bAutoTrans=False)
    return loader
