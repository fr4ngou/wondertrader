"""直接读取 WT 的 CTA / HFT 输出。目录相对路径标识运行，原件内容摘要标识版本。"""
import csv
from datetime import datetime
from hashlib import sha256
import json
import re

from guanheng_market_client.runtime_status import _open_status_file
from . import wtpy_archive as archive
from .backtest_performance import _fraction, _money, preview_navs
from .job_publication import JOINT_CTA_STRATEGY, PORTFOLIO_FILE, visible
from .backtest_replay import Replay


# 早期运行编号只记录到秒，新运行还包含六位微秒。
RUN_NAME = re.compile(r'(\d{8}-\d{6})(?:-(\d{6}))?-[0-9a-f]{12}')


def _started_at(name):
    match = RUN_NAME.fullmatch(name)
    if match:
        try:
            stamp = datetime.strptime(match[1] + (match[2] or '000000'), '%Y%m%d-%H%M%S%f')
            return stamp.isoformat(timespec='microseconds')
        except ValueError:
            pass
    return None


HFT_TRADES = ('code', 'time', 'direct', 'action', 'price', 'qty', 'fee', 'usertag')
HFT_SIGNALS = ('time', 'action', 'position', 'price')
HFT_CLOSES = archive.DATASETS['closes'][1][:-2]
DEMO_ENGINES = {'dual_thrust_etf': 'CTA', 'etf_signal_lab': 'CTA', 'hft_if': 'HFT'}
DEMO_SOURCES = {
    'sample_csv': ('local_csv', 'WT 示例 CSV'),
    'sample_tick_dsb': ('local_archive', 'WT 示例逐笔 DSB'),
    'wt_local': ('local_archive', 'WT 本地 DSB'),
    'qmt_proxy': ('qmt_terminal', 'qmt_proxy'),
}


def _replay_inputs(settings, engine):
    """原生目录可能没有附加配置。只保留可重放的公开选项。"""
    result = {}
    for field in ('instruments', 'benchmarks'):
        codes = settings.get(field)
        if (isinstance(codes, list) and len(codes) <= 128 and (codes or field == 'benchmarks')
                and all(isinstance(code, str) and re.fullmatch(r'[A-Za-z0-9_+.@-]{1,80}', code) for code in codes)):
            result[field] = codes
    slip = settings.get('slippage')
    if (engine == 'CTA' and isinstance(slip, dict) and slip.get('unit') in ('ticks', 'bps')
            and type(slip.get('value')) is int and 0 <= slip['value'] <= 2**31-1):
        result['slippage'] = dict(value=slip['value'], unit=slip['unit'])
    return result


def _demo_metadata(settings, strategy, engine):
    """仅公开本次运行记录的字段，旧归档不从当前安装的清单补版本或来源。"""
    if not isinstance(settings, dict):
        raise ValueError('回测设置与 WT 原件不符')
    if strategy in DEMO_ENGINES:
        expected_engine = DEMO_ENGINES[strategy]
    elif settings.get('engine') is not None:
        expected_engine = settings.get('engine')
    else:
        expected_engine = engine
    if strategy in DEMO_ENGINES:
        strategy_ok = settings.get('strategy', strategy) == strategy
    else:
        strategy_ok = (
            settings.get('strategy', strategy) == strategy
            or settings.get('instance_name') == strategy
        )
    if strategy in DEMO_ENGINES:
        params_ok = 'parameters' in settings and isinstance(settings['parameters'], dict)
        params_val = settings.get('parameters')
    elif 'parameters' not in settings:
        params_ok = True
        params_val = {}
    else:
        params_ok = isinstance(settings['parameters'], dict)
        params_val = settings.get('parameters')
    if (not strategy_ok
            or not isinstance(expected_engine, str) or expected_engine.upper() != engine
            or not params_ok):
        raise ValueError('回测设置与 WT 原件不符')
    meta = dict(parameters=params_val)
    if 'strategy' in settings and archive._readable(str(settings['strategy'])):
        meta['strategy_id'] = str(settings['strategy'])
    if 'strategy_version' in settings and settings['strategy_version'] is not None:
        if not archive._readable(settings['strategy_version']):
            raise ValueError('回测版本无效')
        meta['strategy_version'] = settings['strategy_version']
    if 'initial_capital_cny' in settings and settings['initial_capital_cny'] is not None:
        initial = str(settings['initial_capital_cny'])
        cap = _fraction(initial)
        if cap <= 0:
            raise ValueError('初始本金无效')
        meta['initial_capital_cny'] = initial
    if 'replay' in settings:
        replay = settings['replay']
        if not isinstance(replay, dict) or replay.get('source') not in DEMO_SOURCES:
            raise ValueError('回测读取通道无效')
        meta['kind'], meta['source'] = DEMO_SOURCES[replay['source']]
        if replay.get('source') == 'wt_local':
            meta['adjustment'] = 'none'
        if 'start' in replay or 'end' in replay:
            for key in ('start', 'end'):
                if type(replay.get(key)) is not int:
                    raise ValueError('回测时间无效')
                archive._stamp(str(replay[key]), '%Y%m%d%H%M')
                meta[key] = replay[key]
            if meta['end'] <= meta['start']:
                raise ValueError('回测时间范围无效')
    return meta


def _etf_parameters(meta, settings):
    # 旧报告把本金放在顶层，费用以十进制字符串保存在结果参数中。
    recorded = meta.get('parameters', {})
    if not isinstance(recorded, dict):
        raise ValueError('八 ETF 结果参数无效')
    if (not isinstance(settings, dict) or settings.get('strategy', 'resonance_v1') != 'resonance_v1'
            or not isinstance(settings.get('parameters', {}), dict)):
        raise ValueError('八 ETF 设置身份无效')
    saved = settings.get('parameters', {})
    params = {}
    for name, result in (('capital', meta.get('initial_capital_cny')),
                         ('fee_reserve', recorded.get('fee_reserve_cny', recorded.get('fee_reserve'))),
                         ('budget_fraction', recorded.get('budget_fraction'))):
        value = saved.get(name, result)
        if value is None:
            continue
        number = _fraction(value)
        if result is not None and number != _fraction(result):
            raise ValueError('八 ETF 设置与结果不一致')
        params[name] = float(_money(number))
    return params


def _directories(parent):
    for path in parent.iterdir():
        if not path.name.startswith('.') and path.is_dir() and path.resolve() == path:
            yield path


def locations(root, check):
    """接受 outputs_bt 本身、一次运行目录，或按策略分组的多次运行根目录。"""
    root = root.resolve()

    def native_dirs(path):
        if (path/'.wtpy-running').exists():
            return
        output = path/'outputs_bt'
        if output.is_dir() and output.resolve() == output:
            yield from _directories(output)

    if not visible(root, root):
        return
    if RUN_NAME.fullmatch(root.name) and (root/'funds.csv').is_file():
        yield root
        return
    yield from native_dirs(root)
    for path in _directories(root):
        check()
        if path.name == 'outputs_bt' or not visible(root, path) or (path/archive.MARKER).exists() or (path/'completed-archive.json').exists():
            continue
        # 平铺的 UUID 子目录属于原有收据归档，缺收据时保留未发布语义。
        if root.name != 'outputs_bt' and re.fullmatch(r'[a-f0-9]{32}', path.name):
            continue
        if (path/'funds.csv').is_file():
            yield path
            continue
        yield from native_dirs(path)
        if RUN_NAME.fullmatch(path.name):
            for strategy in _directories(path):
                if (strategy/'funds.csv').is_file():
                    yield strategy
            continue
        if not (path/'outputs_bt').is_dir():
            for run in _directories(path):
                check()
                if not visible(root, run):
                    continue
                if RUN_NAME.fullmatch(run.name) and (run/'funds.csv').is_file():
                    yield run
                else:
                    yield from native_dirs(run)


def identity(root, directory):
    return sha256(directory.relative_to(root.resolve()).as_posix().encode()).hexdigest()[:32]


def read(root, directory, run_id, check, *, dataset=None, offset=0, limit=0, summaries=False):
    """扫描实际存在的表，校验列与内容，只保留请求页、资金日期和摘要。"""
    if directory.resolve() != directory or not directory.is_relative_to(root.resolve()):
        raise ValueError("回测目录已变化")
    evidence = {}
    sizes = dict.fromkeys(archive.DATASETS)
    funds, trades, selected = [], [], []
    engine = None

    def table(name, allowed):
        h = sha256()
        with _open_status_file(archive._local_file(directory, name)) as stream:
            archive._owns_file(stream)
            def lines():
                for line in stream:
                    check()
                    h.update(line)
                    yield line.decode('utf-8-sig')
            reader = csv.DictReader(lines(), skipinitialspace=True, strict=True)
            fields = tuple(reader.fieldnames or ())
            if fields not in allowed:
                raise ValueError(f'{name} 列名不符合 WT 原生格式')
            yield fields
            for row in reader:
                if None in row or None in row.values():
                    raise ValueError(f'{name} 列数有误')
                yield row
        evidence[name] = h.hexdigest()

    first_trade = last_trade = None
    records = table('funds.csv', [archive.FUNDS])
    next(records)
    for row in records:
        day = row['date']
        archive._stamp(day, '%Y%m%d')
        if funds and day <= funds[-1]['date']:
            raise ValueError('资金日期未递增')
        for key in archive.FUNDS[1:]:
            _fraction(row[key])
        funds.append(row)
    if not funds:
        raise ValueError('尚无已结算的资金记录')

    records = table('trades.csv', [archive.TRADES, HFT_TRADES])
    engine = 'HFT' if next(records) == HFT_TRADES else 'CTA'
    total = 0
    trade_days = {}
    replay = Replay(directory, evidence, not summaries and dataset is None and offset == 0, check)
    for i, row in enumerate(records):
        total += 1
        stamp = row['time']
        if engine == 'HFT':
            if len(stamp) != 17 or not stamp.isdigit():
                raise ValueError('HFT 成交时间无效')
            archive._stamp(stamp[:14], '%Y%m%d%H%M%S')
        else:
            archive._stamp(stamp, '%Y%m%d%H%M')
        first_trade = min(first_trade or stamp[:8], stamp[:8])
        last_trade = max(last_trade or stamp[:8], stamp[:8])
        side = archive.SIDES[(row['direct'],row['action'])]
        if not row['code'] or _fraction(row['price']) <= 0 or _fraction(row['qty']) <= 0 or _fraction(row['fee']) < 0:
            raise ValueError('原生成交无效')
        if not summaries and dataset is None and offset == 0:
            counts = trade_days.setdefault(stamp[:8], dict(buy=0, sell=0))
            counts[side.lower()] += 1
            replay.match(row['code'], stamp, side, i)
        if offset <= i < offset+limit and dataset is None:
            trades.append(dict(index=i, date=stamp[:8], time=stamp, symbol=row['code'], side=side,
                               direction=row['direct'], action=row['action'], price=row['price'], quantity=row['qty'],
                               fee_cny=row['fee'], tag=row.get('tag',row.get('usertag')), barno=row.get('barno')))

    # 在读取原件的同一轮累计，统计范围不受明细分页影响。
    outcomes = {side: dict(wins=0, losses=0, flat=0, gross=0) for side in ('ALL', 'LONG', 'SHORT')}
    for key in ('positions','signals','closes'):
        name, fields = archive.DATASETS[key]
        if not (directory/name).exists():
            continue
        if engine == 'HFT':
            fields = {'signals': HFT_SIGNALS, 'closes': HFT_CLOSES}.get(key, fields)
        records = table(name, [fields])
        next(records)
        sizes[key] = 0
        for i, row in enumerate(records):
            sizes[key] += 1
            if key == 'closes' and not summaries and dataset is None:
                if row['direct'] not in ('LONG', 'SHORT'):
                    raise ValueError('WT 平仓方向无效')
                profit = _fraction(row['profit'])
                for side in ('ALL', row['direct']):
                    outcomes[side]['wins' if profit > 0 else 'losses' if profit < 0 else 'flat'] += 1
                    outcomes[side]['gross'] += profit
            if dataset == key and offset <= i < offset+limit:
                selected.append(row)

    meta = {}
    settings = {}
    def supplementary(folder, name):
        with _open_status_file(archive._local_file(folder, name)) as stream:
            archive._owns_file(stream)
            raw = stream.read()
        evidence[name] = sha256(raw).hexdigest()
        return archive._json(raw)

    if RUN_NAME.fullmatch(directory.name):
        run = directory
        strategy_name = directory.parent.name
    else:
        strategy_name = directory.name
        run = directory.parent
        if run.name == 'outputs_bt':
            run = run.parent
    portfolio = None
    if strategy_name == JOINT_CTA_STRATEGY and run.is_relative_to(root.resolve()):
        portfolio = supplementary(run, PORTFOLIO_FILE)
        settings = portfolio['snapshot']
        meta = dict(strategy_id=settings['strategy'], strategy_version=settings['strategy_version'],
                    parameters=settings['parameters'], initial_capital_cny=str(settings['initial_capital']),
                    kind=DEMO_SOURCES['wt_local'][0], source='wt_local', adjustment='none')
    elif strategy_name in DEMO_ENGINES and run.is_relative_to(root.resolve()) and (run/'run-settings.json').is_file():
        settings = supplementary(run, 'run-settings.json')
        meta = _demo_metadata(settings, strategy_name, engine)
    elif strategy_name == 'resonance_v1' and run.is_relative_to(root.resolve()):
        if (run/'result.json').is_file():
            meta = supplementary(run, 'result.json')
            if not isinstance(meta, dict) or meta.get('strategy_id') != 'resonance-regime-v1':
                raise ValueError('八 ETF 结果身份无效')
            settings = supplementary(run, 'run-settings.json') if (run/'run-settings.json').is_file() else {}
            meta['parameters'] = _etf_parameters(meta, settings)
            if meta.get('source') in ('qmt_proxy', 'wt_local'):
                meta['kind'] = DEMO_SOURCES[meta['source']][0]
            if (run/'decisions.json').is_file():
                decisions = supplementary(run,'decisions.json')
                if not isinstance(decisions, list) or any(not isinstance(r,dict) for r in decisions):
                    raise ValueError('八 ETF 决策记录无效')
                sizes['decisions'] = len(decisions)
                if dataset == 'decisions':
                    selected = [dict(trading_date=r['trading_date'], minute=r['minute'], status=r['status'],
                                     reason=r['reason'], **(r['result'] or {})) for r in decisions[offset:offset+limit]]
    elif run.is_relative_to(root.resolve()) and (run/'run-settings.json').is_file():
        settings = supplementary(run, 'run-settings.json')
        meta = _demo_metadata(settings, strategy_name, engine)

    check()
    digest = sha256(json.dumps(evidence,sort_keys=True).encode()).hexdigest()
    initial = meta.get('initial_capital_cny')
    capital = _fraction(initial) if initial is not None else None
    if capital is not None and capital <= 0:
        raise ValueError('初始本金无效')
    navs = [(capital or 0)+_fraction(row['dynbalance']) for row in funds]
    strategy = dict(id=meta.get('strategy_id', strategy_name), version=meta.get('strategy_version','未记录'))
    start, end = meta.get('start', int(min(funds[0]['date'], first_trade or funds[0]['date'])+'0000')), meta.get('end', int(max(funds[-1]['date'], last_trade or funds[-1]['date'])+'2359'))
    label = ('八 ETF 共振' if strategy_name == 'resonance_v1' and meta else strategy_name) + ' · ' + engine
    config = dict(label=label, name=strategy_name, start=start, end=end, max_seconds=None, session_sha256=digest)
    item = dict(run_id=run_id, scope=archive.SCOPE, owner_id=None, request_id=None, receipt_sha256=digest,
                report_sha256=digest, record_count=len(funds), configuration=config, started_at_local=_started_at(run.name))
    if summaries:
        item['summary'] = dict(strategy=strategy, initial_capital_cny=initial,
                               net_pnl_cny=_money(_fraction(funds[-1]['dynbalance'])), fees_cny=_money(_fraction(funds[-1]['fee'])), trade_count=total,
                               performance=preview_navs(capital, navs) if capital is not None else None)
    detail = dict(schema='guanheng.wtpy-backtest-view.v2', native_engine=engine, display_name=label, strategy=strategy,
                  run_id=run_id, receipt_sha256=digest, initial_capital_cny=initial, source=meta.get('source','未记录'),
                  points=[[r['date'],_money(n)] for r,n in zip(funds,navs)], funds=funds,
                  trades=dict(total=total, offset=offset, items=trades), datasets=sizes,
                  configuration=dict(start=start,end=end,porter_sha256=meta.get('porter_sha256')),
                  provenance=dict(kind=meta.get('kind','unspecified'), adjustment=meta.get('adjustment','未记录'),
                      snapshot_sha256=meta.get('market_sha256'), parameters=meta.get('parameters',{}),
                      **_replay_inputs(settings, engine),
                      **{k:meta.get(k) for k in ('history_start','history_end','fees_sha256')}))
    if not summaries and dataset is None and offset == 0:
        if portfolio:
            detail['portfolio'] = portfolio
        detail['trade_days'] = trade_days
        if replay.series:
            detail['replay'] = replay.public()
    if sizes['closes'] is not None and not summaries and dataset is None:
        detail['outcomes'] = [dict(row, side=side, gross=_money(row['gross']))
                              for side, row in outcomes.items()]
    page = dict(run_id=run_id, receipt_sha256=digest, dataset=dataset, total=sizes.get(dataset), offset=offset, items=selected)
    return item, detail, page
