"""从独立任务已经落盘的日表重算轻量跨表指标。"""

from .. import ant_indices, ant_macro, bond_mtm, market_structure
from datetime import datetime, timezone
import math
import statistics

from ..calendars import comparison_calendars
from ..weekly import continue_weekly
from .ashare_daily import STOCK_TABLE
from .catalog import catalog_seed
from .common import merge_rows, read_rows, trade_days
from .public_markets import TENCENT_SYMBOLS
from .structure_and_supply import INDEX_TABLES
from ..task_runner import TaskResult, TaskSpec


def spread_rows(shenwan, yields, sse):
    """接合同日申万盈利收益率与国债收益率，两者均以百分点表示。"""
    rates = {str(row['date']): row['gov10y_pct'] for row in yields}
    index = {str(row['date']): row['close'] for row in sse}
    spread, pb = [], []
    for row in shenwan:
        day = str(row['date'])
        rate, pe, price = rates.get(day), row.get('pe'), row.get('reference')
        if price is None:
            continue
        if row.get('weighted_pb') is not None:
            pb.append(dict(date=day, reference=price, weighted_pb=row['weighted_pb'],
                           sse_reference=index.get(day)))
        if rate is not None and pe and pe > 0:
            earnings_yield = 100 / pe
            spread.append(dict(date=day, pe=pe, ey_pct=earnings_yield, gov10y_pct=rate,
                               spread=earnings_yield-rate, reference=price, sse_reference=index.get(day)))
    return spread, pb


def bond_ranks(spread, index):
    """计算前 756 个有效观察的历史分位，当前观察只用于比较。"""
    prices = {str(row['date']): row['close'] for row in index}
    output = []
    for pos, row in enumerate(spread[756:], start=756):
        day, value = str(row['date']), row['spread']
        if day not in prices:
            continue
        history = [prior['spread'] for prior in spread[pos-756:pos]]
        rank = sum(1 if prior < value else .5 if prior == value else 0 for prior in history) / 756
        output.append(dict(row, csi_all_reference=prices[day], bond_preference=100*(1-rank)))
    return output


def basis_rows(futures, spots, sse):
    """用同日现货点位比较合约收盘，缺现货当天不发布基差。"""
    spots = {str(row['date']): row['close'] for row in spots}
    sse = {str(row['date']): row['close'] for row in sse}
    previous, rows = None, []
    for row in futures:
        day, front = str(row['date']), row.get('front_close')
        spot, contract = spots.get(day), row.get('front_contract')
        if front is not None and spot and spot > 0:
            rows.append(dict(row, date=day, spot_close=spot, basis_points=front-spot,
                             basis_pct=100*(front/spot-1), sse_reference=sse.get(day),
                             roll_changed=int(contract != previous) if contract and previous else None))
        previous = contract
    return rows


def derived_spec(store, config):
    """跨表计算只读本地来源，逐个视图保存可以计算的日期。"""
    basis = dict(if_='sh000300', ih='sh000016', ic='sh000905', im='sh000852')
    market_views = ('crossmarket.hk_a', 'system_c.research', 'system_c.weekly.oversold',
                    'system_c.weekly.pressure', 'csi300_daily.reference')
    outputs = ('spread_sw', 'pb_sw_daily', 'bond.erp_rank756', bond_mtm.METRIC, market_structure.STAR, *market_views,
               *('basis_' + name.rstrip('_') for name in basis))

    def run():
        """读取当前已发布 Parquet，缺依赖的视图继续保留历史。"""
        tables = {'market.' + symbol: read_rows(store, 'market.' + symbol) for symbol in TENCENT_SYMBOLS}
        tables.update({key: read_rows(store, key) for key in (
            'source.gov10y', 'source.csi_all', 'source.shenwan', ant_indices.TABLE, ant_macro.TABLE)})
        tables = ant_macro.overlay_tables(ant_indices.overlay_tables(tables))
        sse = tables['market.sh000001']
        yields = tables['source.gov10y']
        spread, pb = spread_rows(tables['source.shenwan'], yields, sse)
        current = {'spread_sw': spread, 'pb_sw_daily': pb,
                   'bond.erp_rank756': bond_ranks(merge_rows(read_rows(store, 'spread_sw'), spread),
                                                 tables['source.csi_all']),
                   'csi300_daily.reference': tables['market.sh000300']}
        for name, symbol in basis.items():
            product = name.rstrip('_')
            current['basis_' + product] = basis_rows(read_rows(store, 'cffex_' + product),
                                                     tables['market.' + symbol], sse)
        errors = []
        try:
            market_tables = {key: values for key, values in tables.items() if values}
            existing = {key: read_rows(store, key) for key in market_views}
            seed = catalog_seed()['datasets']
            definitions = {key: seed[key]['definition'] for key in market_views}
            market_models(market_tables, existing, definitions, {'base_date': '2020-07-27'}, datetime.now(timezone.utc).date().isoformat())
            current.update((key, rows) for key, rows in existing.items() if rows)
        except Exception as error:
            errors.append(f'中港跨市场观察 {error}')
        try:
            tables = {key: read_rows(store, key) for key in (bond_mtm.TABLE, 'source.csi_all', 'market.sh000001')}
            existing = {bond_mtm.METRIC: read_rows(store, bond_mtm.METRIC),
                        'holdings_fund': read_rows(store, 'holdings_fund')}
            bond_mtm.extend(tables, existing, check=lambda: None)
            current[bond_mtm.METRIC] = existing[bond_mtm.METRIC]
        except Exception as error:
            errors.append(f'债券重估 {error}')
        try:
            price = {str(row['date']): row['close'] for row in read_rows(store, INDEX_TABLES['000688'])}
            benchmark = {str(row['date']): row['close'] for row in read_rows(store, INDEX_TABLES['000300'])}
            stocks = {str(row['date']): row for row in read_rows(store, STOCK_TABLE)}
            if price and benchmark and stocks:
                days = trade_days(store, min(price), max(price))
                rows = market_structure.calculate(market_structure.STAR, days,
                    [price.get(day) for day in days], [benchmark.get(day) for day in days], stocks=stocks)
                current[market_structure.STAR] = [row for row in rows if row['score'] is not None]
        except Exception as error:
            errors.append(f'科创50市场结构 {error}')
        result = {key: merge_rows(read_rows(store, key), rows) for key, rows in current.items() if rows}
        gaps = [key for key in outputs if key not in result]
        if gaps:
            errors.append(f'缺上游观察 {", ".join(gaps)}')
        return TaskResult(result, '；'.join(errors) if errors else None)

    return TaskSpec('derived_views', '本地跨表观察', outputs, 300, 60, run)


def ema(values, period):
    result=[]; state=None
    for value in values:
        if value is not None: state=value if state is None else state+2/(period+1)*(value-state)
        result.append(state if value is not None else None)
    return result


def comparison_model(tables, datasets, definitions, config):
    """Rebuild only the two-market comparison from its independent calendars."""
    markets={k[7:]:{r['date']:r for r in v} for k,v in tables.items() if k.startswith('market.')}
    if not {'sh000001','hkHSCEI'} <= set(markets): return
    base=config['base_date']; own_activity={}
    calendars, calendar_metadata = comparison_calendars(tables, markets, config)
    for symbol,table in markets.items():
        prior=[]; activity={}; previous_unit=None
        for day,row in sorted(table.items()):
            if day not in calendars['hk' if symbol.startswith('hk') else 'cn']: continue
            # 显式unknown只影响量指标，价格与原量继续可读。保留既有未带
            # 单位字段的归档口径；已声明单位变更时重新积累同单位预热窗口。
            unit=row.get('provider_volume_unit')
            if unit=='unknown':
                activity[day]=None;prior=[];previous_unit=unit;continue
            if unit!=previous_unit:prior=[]
            previous_unit=unit
            volume=row.get('provider_volume')
            if volume is None:
                activity[day]=None;prior=[];continue
            activity[day]=volume/statistics.mean(prior[-20:]) if len(prior)>=20 and statistics.mean(prior[-20:])>0 else None
            prior.append(volume)
        own_activity[symbol]=activity
    common=sorted(set(markets['sh000001']) & set(markets['hkHSCEI']) & calendars['cn'] & calendars['hk'])
    old={r['date']:r for r in datasets['crossmarket.hk_a']}; result=[]
    for day in common:
        if day<base or day in config.get('closed_dates',{}).get('hk',[]): continue
        row=dict(old.get(day,dict(date=day,available_at=None)))
        for symbol,prefix in [('sh000001','a'),('hkHSCEI','hscei'),('hkHSI','hsi'),('hkHSTECH','hstech')]:
            value=markets.get(symbol,{}).get(day); first=markets.get(symbol,{}).get(base)
            # 同日价格、原量和量窗口属于本日事实；固定基价只决定重定基列。
            # 独立赋值会清除旧快照中已失去本轮资格的量活跃度。
            if value:
                row.update({prefix+'_close':value['close'],prefix+'_provider_volume':value.get('provider_volume'),prefix+'_activity':own_activity[symbol].get(day)})
                if first:row[prefix+'_rebased']=100*value['close']/first['close']
        result.append(row)
    datasets['crossmarket.hk_a']=result
    definition=definitions['crossmarket.hk_a']; definition['definition_version']='crossmarket-official-own-trading-days/4'
    definition['market_calendars']=calendar_metadata
    definition['comparison_modes']=['fixed_base','window_return','raw_panels']
    for line in definition['lines']:
        if line['key'].endswith('_activity'): line['formula']='当日同源量字段 / 各市场自身此前20个同单位实际交易日均量；显式unknown单位时为空'


def market_models(tables, datasets, definitions, config,as_of):
    """计算中港同步交易日及 System C 日频和周频视图。"""
    markets = {key[7:]: {row['date']: row for row in rows} for key, rows in tables.items() if key.startswith('market.')}
    comparison_model(tables,datasets,definitions,config)
    if {'sh000001','hkHSCEI'}<=set(markets):
        base=config['base_date']
        # Keep the existing System C input calendar independent from the comparison change.
        system_dates=sorted(set(markets.get('sh000001',{})) & set(markets.get('hkHSTECH',{})) & set(markets.get('hkHSI',{})))
        system_dates=[d for d in system_dates if d>=base and d not in config.get('closed_dates',{}).get('hk',[])]
        if system_dates:
            a=[markets['sh000001'][d]['close'] for d in system_dates]; h=[markets['hkHSTECH'][d]['close'] for d in system_dates]
            v=[None if markets['hkHSTECH'][d].get('provider_volume_unit')=='unknown' else markets['hkHSTECH'][d].get('provider_volume') for d in system_dates]
            ra=[None]+[math.log(a[i]/a[i-1]) for i in range(1,len(a))]; rh=[None]+[math.log(h[i]/h[i-1]) for i in range(1,len(h))]
            ve=ema(v,20); pressure=[]; repair=[]
            for i in range(len(a)):
                if i<21: pressure.append(None); repair.append(None); continue
                sh=statistics.pstdev(rh[i-20:i]); sd=statistics.pstdev([rh[j]-ra[j] for j in range(i-20,i)])
                h5=math.log(h[i]/h[i-5]); a5=math.log(a[i]/a[i-5]); q=v[i]/ve[i-1] if v[i] is not None and ve[i-1] is not None and ve[i-1]>0 else None
                pressure.append(max(0,-h5/(sh*math.sqrt(5)))*q if sh>1e-10 and q is not None else None)
                repair.append(max(0,(h5-a5)/(sd*math.sqrt(5)))*q*int(a[i]<statistics.mean(a[i-20:i])) if sd>1e-10 and q is not None else None)
            old={r['date']:r for r in datasets['system_c.research']}; smoothed=ema(pressure,5); repaired=ema(repair,5)
            broad={r['date']:r.get('a_all_volume_field') for r in old.values()}
            broad.update({r['date']:r['bargainamount'] for r in tables.get('source.shenwan', [])
                          if r.get('bargainamount') is not None})
            activities=[]
            for i,day in enumerate(system_dates):
                previous=[broad.get(d) for d in system_dates[max(0,i-20):i]]
                activities.append(broad[day]/statistics.mean(previous) if broad.get(day) is not None and len(previous)==20 and all(x is not None for x in previous) and statistics.mean(previous)>0 else None)
            dual=ema([p*math.sqrt(activities[i]) if p is not None and activities[i] is not None else None for i,p in enumerate(pressure)],5)
            # Recompute this candidate from its admitted inputs, including revisions.
            # The repository retains the preceding immutable snapshot unchanged.
            for i,day in enumerate(system_dates):
                old[day]=dict(old.get(day,{}),date=day,pressure=smoothed[i],repair=repaired[i],dual_activity_pressure=dual[i],reference=a[i],hstech_close=h[i],hstech_volume=v[i],a_provider_volume=markets['sh000001'][day].get('provider_volume'),a_all_volume_field=broad.get(day),a_all_activity=activities[i],available_at=None)
            datasets['system_c.research']=sorted(old.values(),key=lambda r:r['date'])
            definitions['system_c.research']['definition_version']='system-c-revision-consistent/3'
        continue_weekly(markets,datasets,definitions,ema,as_of)
