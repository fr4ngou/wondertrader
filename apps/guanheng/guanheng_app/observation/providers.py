"""保留专用来源解析；原字节及总预算由统一Fetcher持有。"""
import csv,io,json,math,re
from datetime import date,datetime,timedelta
from .source_errors import SourceFailure

def number(value):
    if value in ('',None,'--','-','null'): return None
    result=float(str(value).replace(',',''))
    if not math.isfinite(result): raise SourceFailure('nonfinite_value')
    return result

def quantity(value):
    value=number(value)
    if value is None or value<0 or not value.is_integer(): raise SourceFailure('invalid_contract_quantity')
    return int(value)

def dates(start,end):
    current=date.fromisoformat(start); last=date.fromisoformat(end)
    while current<=last:
        yield current.isoformat(); current+=timedelta(days=1)


def cffex(fetch,config,start,end):
    output={k:[] for k in ['pcr_ho','pcr_io','pcr_mo',*[f'cffex_{p}' for p in ('if','ih','ic','im')]]}
    for day in dates(start,end):
        if date.fromisoformat(day).weekday()>4: continue
        compact=day.replace('-','')
        url=config['url'].format(month=compact[:6],day=compact[6:],date=compact)
        try: body=fetch.get(url,referer=config['referer'])
        except SourceFailure as exc:
            if exc.code=='source_http_404': continue
            raise
        table=list(csv.reader(io.StringIO(body.decode('gbk'))))
        if not table or table[0][:1]!=['合约代码'] or table[0][4]!='成交量' or table[0][6]!='持仓量':
            raise SourceFailure('cffex_schema_changed')
        contracts={p:[] for p in ('IF','IH','IC','IM')}
        options={p:{cp:dict(oi=0,volume=0) for cp in ('C','P')} for p in ('HO','IO','MO')}; counts={p:0 for p in options}; seen=set()
        for row in table[1:]:
            code=row[0].strip()
            f=re.fullmatch(r'(IF|IH|IC|IM)\d{4}',code)
            option=re.fullmatch(r'(HO|IO|MO)\d{4}-([CP])-\d+(?:\.\d+)?',code)
            if not f and not option: continue
            if code in seen: raise SourceFailure('cffex_duplicate_contract')
            seen.add(code)
            if f: contracts[f[1]].append(dict(contract=code,volume=quantity(row[4]),oi=quantity(row[6]),oi_change=number(row[7]),close=number(row[8]),settlement=number(row[9])))
            if option:
                group=options[option[1]][option[2]]; group['oi']+=quantity(row[6]); group['volume']+=quantity(row[4]); counts[option[1]]+=1
        for product,group in contracts.items():
            if not group: continue
            front=min(group,key=lambda r:r['contract'])
            output['cffex_'+product.lower()].append(dict(date=day,total_oi=sum(r['oi'] for r in group),total_volume=sum(r['volume'] for r in group),total_oi_change=sum(r['oi_change'] for r in group),front_contract=front['contract'],front_oi=front['oi'],front_volume=front['volume'],front_close=front['close'],front_settlement=front['settlement'],available_at=None))
        for product,group in options.items():
            if counts[product]:
                output['pcr_'+product.lower()].append(dict(date=day,call_oi=group['C']['oi'],put_oi=group['P']['oi'],call_volume=group['C']['volume'],put_volume=group['P']['volume'],available_at=None))
    return output

def exchange_options(fetch,config,start,end):
    def statistics(official):
        values={}; partial=False
        for kind in ('oi','volume'):
            counts,quality=official_quantities(official,kind)
            values.update(counts)
            values['official_'+kind+'_quality']=quality
            if quality!='complete_reconciled':
                partial=True
        return dict(values,available_at=None,source_status='官方日末统计；部分口径待核' if partial else '官方日末统计')
    result={}
    for day in dates(start,end):
        if date.fromisoformat(day).weekday()>4: continue
        if config['kind']=='sse':
            raw=json.loads(fetch.get(config['url'],dict(isPagination='false',sqlId=config['sql_id'],tradeDate=day.replace('-','')),config['referer']))
            for row in raw.get('result',[]):
                code=str(row['SECURITY_CODE'])
                if code not in config['products']: continue
                observed=str(row['TRADE_DATE']).replace('-','')[:8]
                if observed!=day.replace('-',''): raise SourceFailure('options_date_mismatch')
                result.setdefault('pcr_'+code,[]).append(dict(date=day,**statistics(row)))
        else:
            raw=json.loads(fetch.get(config['url'],dict(SHOWTYPE='JSON',CATALOGID='ysprdzb',TABKEY='tab1',txtQueryDate=day),config['referer']))
            for tab in raw:
                conditions=tab.get('metadata',{}).get('conditions',[])
                if next((c.get('defaultValue') for c in conditions if c.get('name')=='txtQueryDate'),None)!=day:
                    raise SourceFailure('options_date_mismatch')
                for row in tab.get('data',[]):
                    code=str(row.get('bddm'))
                    if code not in config['products']: continue
                    official={key:row.get(field) for key,field in dict(LEAVES_CALL_QTY='wpcrchys',LEAVES_PUT_QTY='wpcrphys',
                        CALL_VOLUME='rccjl',PUT_VOLUME='rpcjl',LEAVES_QTY='wpchyzs',TOTAL_VOLUME='cjl').items()}
                    result.setdefault('pcr_'+code,[]).append(dict(date=day,**statistics(official)))
    return result

def sgx(fetch,config,start,end):
    raw=json.loads(fetch.get(config['url'],dict(days='1y',category='futures',params='base-date,total-volume,open-interest')))
    if str(raw.get('meta',{}).get('code'))!='200': raise SourceFailure('sgx_schema_changed')
    rows=[]
    for r in raw['data']:
        day=datetime.strptime(r['base-date'],'%Y%m%d').date().isoformat()
        if not start<=day<=end: continue
        values={k:number(r[v]) for k,v in dict(oi='open-interest',volume='total-volume').items()}
        row=dict(date=day,**values,basis_points=None,available_at=None)
        for key,value in values.items():
            if value is not None and (value<0 or not value.is_integer()):
                row[key]=None; row['source_'+key+'_raw']=value; row['source_'+key+'_status']='官方源非整手值，单位待核'
            elif value is not None: row[key]=int(value)
        rows.append(row)
    if not rows: raise SourceFailure('sgx_no_observations')
    return {'sgx_a50_daily':rows}


def irs(fetch,config,start,end):
    raw=json.loads(fetch.get(config['url'],config['params'])); day=raw['data']['showDateCN'][:10].replace('/','-')
    rows=[]; history={'date':day,'available_at':None}
    for r in raw['records']:
        tenor=r['tl']; normalized=tenor.lower(); years=number(tenor[:-1])/(12 if normalized.endswith('m') else 1)
        row=dict(date=day,tenor=tenor,tenor_years=years,bid=number(r['optimalBid']),mid=number(r['optimalAvg']),ask=number(r['optimalAsk']),available_at=None)
        rows.append(row); history['mid_'+normalized]=row['mid']
    if len(rows)!=9: raise SourceFailure('irs_tenors_changed')
    return {'swap.mid_history':[history],'liquidity_shibor3m_swap':sorted(rows,key=lambda r:r['tenor_years'])}


def _official_quantity(value):
    if isinstance(value, str):
        value = float(value.replace(',', ''))
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0 or int(value) != value:
        raise ValueError('invalid_quantity')
    return int(value)


OFFICIAL_QUANTITIES = {
    'oi': ('LEAVES_CALL_QTY', 'LEAVES_PUT_QTY', 'LEAVES_QTY'),
    'volume': ('CALL_VOLUME', 'PUT_VOLUME', 'TOTAL_VOLUME'),
}


def official_quantities(official, kind):
    """Normalize one official statistic independently; retain failure as quality."""
    call_field, put_field, total_field = OFFICIAL_QUANTITIES[kind]
    empty = {'call_'+kind: None, 'put_'+kind: None}
    try:
        call, put, total = (_official_quantity(official.get(field)) for field in (call_field, put_field, total_field))
    except (ValueError, TypeError, OverflowError):
        return empty, 'official_'+kind+'_invalid_quantity'
    if call+put != total:
        return empty, 'official_'+kind+'_total_mismatch'
    return {'call_'+kind: call, 'put_'+kind: put}, 'complete_reconciled'
