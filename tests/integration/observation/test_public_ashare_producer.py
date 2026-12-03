"""公开来源归档所有权、日期和字段缺口回归；全部使用隔离数据根。"""
from datetime import datetime,timedelta,timezone
from decimal import Decimal
from time import monotonic
from types import SimpleNamespace

import pytest
from guanheng_app.observation.ashare_public import Archive
from guanheng_app.observation.ashare_source import bse_numbers,validate_daily
from guanheng_app.observation.ashare_pool import current_pool
from guanheng_app.observation.breadth_models import admit_definition,definition
from guanheng_app.observation.contracts import ObservationError
from guanheng_app.observation.runtime import build_legacy_reader as build_reader
from guanheng_app.observation.source_fetch import CollectionBudget,SourceFailure
from guanheng_app.observation.storage import encode

DAY='2026-10-30'

def owner(tmp_path,now=None):
    reader=build_reader(tmp_path);reader.repository.initialize()
    fetch=SimpleNamespace(objects=reader.objects,records=[],budget=CollectionBudget(monotonic()+20))
    return Archive(reader,fetch,{'id':'public-test'},now=now),reader

def test_dated_archives_survive_ui_run_limit_and_other_policy(tmp_path):
    archive,reader=owner(tmp_path)
    archive.record('ashare_capture',DAY,'success',packet_sha256='1'*64)
    for _ in range(105):archive.record('ashare_capture','2026-11-01','failed')
    archive.record('ashare_capture',DAY,'failed')
    other=Archive(reader,archive.fetch,{'id':'public-test','new_policy':True})
    other.record('ashare_capture',DAY,'success',packet_sha256='2'*64)
    result=reader.repository.source_archives('ashare_capture','public-test',DAY,DAY,
        deadline=monotonic()+10,policy=archive.policy)
    assert len(result)==1 and result[0]['packet_sha256']=='1'*64

def test_retry_budget_reopens_next_natural_day_for_same_trading_day(tmp_path):
    now=datetime.now(timezone.utc)
    archive,reader=owner(tmp_path,now)
    archive.max_attempts=1;archive.attempt('ashare_capture',DAY)
    with pytest.raises(SourceFailure,match='ashare_capture_retries_exhausted'):
        archive.attempt('ashare_capture',DAY)
    tomorrow=Archive(reader,archive.fetch,archive.source,now=now+timedelta(days=1),max_attempts=1)
    tomorrow.attempt('ashare_capture',DAY)
    assert reader.repository.current() is None

def test_invalid_part_does_not_become_reusable_success(tmp_path):
    archive,reader=owner(tmp_path)
    def invalid():
        bse_numbers(dict(xxhbzl='人民币',hqcjsl=-1),{})
    with pytest.raises(SourceFailure):archive.part(DAY,'bse_close',invalid)
    assert not archive.receipts('ashare_part',DAY,status='success',part='bse_close')
    assert reader.repository.current() is None

@pytest.mark.parametrize('value',[True,-1,Decimal('1e999999'),Decimal('NaN'),Decimal('1.2')])
def test_invalid_share_quantities_rejected_before_archive(value):
    with pytest.raises(SourceFailure):bse_numbers(dict(xxhbzl='人民币',hqcjsl=value),{})

def test_order_increment_is_independent_of_market_volume_unit():
    quote=dict(xxhbzl='人民币',hqcjsl=100,hqzjcj=10,hqzrsp=9)
    assert bse_numbers(quote,dict(xxhbzl='00',xxsldw=100,xxfxsgb=1000,xxzgb=2000))==(100,1000,10,9)

def test_missing_float_retains_price_and_actual_volume():
    assert bse_numbers(dict(xxhbzl='人民币',hqcjsl=100,hqzjcj=10,hqzrsp=9),{})==(100,None,10,9)

@pytest.mark.parametrize('value',['NaN','1e999999','-1','1.5'])
def test_daily_invalid_volume_is_not_cached(value):
    fields=['date','code','close','preclose','volume','turn','tradestatus']
    with pytest.raises((ValueError,SourceFailure)):
        validate_daily(dict(fields=fields,rows=[[DAY,'sh.600001','10','9',value,'2','1']]),DAY,lambda:None)

def test_unknown_security_categories_remain_candidates():
    basic=dict(fields=['code','type','ipoDate','outDate'],rows=[
        ['sh.600001','?','2020-01-01',''],['sz.000001','2','2020-01-01','']])
    pool=current_pool(basic,dict(fields=['code','date'],rows=[]),
        {'920001':dict(xxzqjb='?',fxssrq='20200101')},{},[],['2025-12-31'],{},DAY,check=lambda:None)
    assert pool['members']==['bj.920001','sh.600001']
    assert pool['known_market_count']==0 and pool['unresolved_identity_count']==2
    assert pool['excluded_members']=={'sz.000001':'source_nonstock'}

def test_listing_boundaries_remove_unverified_candidates():
    basic=dict(fields=['code','type','ipoDate','outDate'],rows=[
        ['sh.600001','?','2099-01-01',''],['sz.000001','?','2020-01-01','2026-10-29']])
    pool=current_pool(basic,dict(fields=['code','date'],rows=[]),
        {'920001':dict(xxzqjb='?',fxssrq='20990101')},{},[],['2025-12-31'],{},DAY,check=lambda:None)
    assert pool['members']==[] and pool['unverified_members']=={}
    assert pool['known_market_count']==pool['unresolved_identity_count']==0

def test_full_market_definition_explains_missing_primary_and_separate_bound():
    item=definition('turnover.gt5.ashare')
    assert item['primary_field']=='turnover_gt5_pct'
    assert '主值留空' in item['reading'] and '缺口说明' in item['lines'][0]['reading']
    assert '主图显示下界' not in encode(item).decode('utf-8')

def test_same_method_persisted_description_is_corrected_without_data_contract_change():
    import copy
    metric='turnover.gt5.ashare';prior=definition(metric)
    prior.update(reading='分类尚缺时主图显示下界',formula='旧说明',custom_lineage='keep')
    prior['lines'][0].update(reading=prior['reading'],formula=prior['formula'])
    original=copy.deepcopy(prior)
    admitted=admit_definition(metric,prior,[dict(date=DAY)],[dict(date=DAY)])
    assert '主值留空' in admitted['reading'] and '主值留空' in admitted['lines'][0]['reading']
    assert prior==original
    for key in ('id','definition_version','field_schema','primary_field','custom_lineage'):
        assert admitted[key]==prior[key]

def test_method_upgrade_requires_every_prior_date():
    metric='turnover.gt5.ashare';old=definition(metric);old['definition_version']=metric+'/1'
    prior=[dict(date='2026-10-29'),dict(date=DAY)]
    with pytest.raises(ObservationError,match='完整历史'):
        admit_definition(metric,old,prior,[dict(date=DAY)])
    assert admit_definition(metric,old,prior,prior)['definition_version']==metric+'/2'

@pytest.mark.parametrize('mode',['same','other','missing_cookie','default','repeat'])
def test_get_public_session_is_explicit_bounded_and_same_url_only(tmp_path,mode):
    import httpx,json
    from guanheng_app.observation.source_fetch import Fetcher
    url='https://example.invalid/mapping';seen=[]
    def handle(request):
        seen.append(request)
        if len(seen)>1 and mode!='repeat':return httpx.Response(200,stream=httpx.ByteStream(b'mapping'))
        headers={'Location':url if mode!='other' else 'https://other.invalid/mapping'}
        if mode!='missing_cookie':headers['Set-Cookie']='session=ephemeral-test; Path=/'
        return httpx.Response(302,headers=headers,stream=httpx.ByteStream(b'initialize'))
    client=httpx.Client(transport=httpx.MockTransport(handle));archive,_reader=owner(tmp_path)
    fetch=Fetcher(archive.fetch.objects,['example.invalid'],budget=archive.fetch.budget,client=client)
    try:
        if mode=='same':
            assert fetch.get(url,session_handoff=True)==b'mapping'
            assert seen[1].headers['cookie']=='session=ephemeral-test'
        else:
            with pytest.raises(SourceFailure,match='source_http_302'):
                fetch.get(url,session_handoff=mode!='default')
        assert len(seen)==(2 if mode in ('same','repeat') else 1)
        assert 'ephemeral-test' not in json.dumps(fetch.records)
    finally:fetch.close()
    assert client.is_closed

def test_get_session_reuses_original_request_deadline(tmp_path,monkeypatch):
    import httpx
    from guanheng_app.observation.source_fetch import Fetcher
    clock=[monotonic()];url='https://example.invalid/mapping'
    monkeypatch.setattr('guanheng_app.observation.source_fetch.time.monotonic',lambda:clock[0])
    def handle(request):
        clock[0]+=.08
        return httpx.Response(302,headers={'Location':url,'Set-Cookie':'session=test'},stream=httpx.ByteStream(b'x'))
    archive,_reader=owner(tmp_path);client=httpx.Client(transport=httpx.MockTransport(handle))
    fetch=Fetcher(archive.fetch.objects,['example.invalid'],timeout=.12,budget=archive.fetch.budget,client=client)
    try:
        with pytest.raises(SourceFailure,match='source_request_timeout'):fetch.get(url,session_handoff=True)
        assert fetch.budget.requests==2
    finally:fetch.close()

def test_original_scheduler_loop_reaches_archive_and_closes(tmp_path,monkeypatch):
    import threading
    from guanheng_app.observation import scheduler
    archive,reader=owner(tmp_path)
    manifest=dict(schema_version='market-observation/1',published_at=datetime.now(timezone.utc).isoformat(),
        boards=[],preferences=dict(default_board='',default_datasets={}),datasets={},assets={})
    reader.repository.publish(manifest,None)
    calls=[]
    monkeypatch.setattr(scheduler,'tick',lambda *args,**kwargs:None)
    monkeypatch.setattr(scheduler,'capture_due',lambda *args,**kwargs:calls.append(reader.repository.scheduler_status()['phase']))
    class Stop(threading.Event):
        def wait(self,seconds):self.set();return True
    scheduler.run(reader,dict(sources=[dict(kind='ashare_public')],
        budget=dict(seconds=60),schedule=dict(timezone='Asia/Shanghai',times=['09:00'],poll_seconds=30)),Stop())
    assert calls==['archiving']
    status=reader.repository.scheduler_status()
    assert status['phase']=='stopped' and status['enabled'] is False


@pytest.mark.parametrize('kind',['provider_diagnostic','provider_without_diagnostic','ordinary_failure'])
def test_dated_capture_failure_keeps_adapter_diagnostic_and_completed_part(tmp_path,monkeypatch,kind):
    # 后续证券表回包失败时，已完成北交所部件保持可恢复；源诊断不能在归档层丢失。
    archive,reader=owner(tmp_path)
    diagnostic=dict(provider='baostock',stage='table_response',request_type='45',received_bytes=47520)
    error=(SourceFailure('source_request_timeout',diagnostic=diagnostic if kind=='provider_diagnostic' else None)
           if kind!='ordinary_failure' else RuntimeError('private endpoint and response must remain absent'))
    monkeypatch.setattr(archive,'bse_part',lambda day:dict(date=day))
    def failed_security(day):raise error
    monkeypatch.setattr(archive,'security_part',failed_security)
    with pytest.raises(type(error)) as raised:archive.get(DAY)
    assert raised.value is error
    receipt=archive.receipts('ashare_capture',DAY,status='failed')[0]
    assert receipt['error_code']==('ashare_public_capture_failed' if kind=='ordinary_failure' else 'source_request_timeout')
    if kind=='provider_diagnostic':assert receipt['diagnostic']==diagnostic
    else:assert 'diagnostic' not in receipt
    assert 'private endpoint' not in encode(receipt).decode('utf8')
    assert len(archive.receipts('ashare_part',DAY,status='success',part='bse_close'))==1
    assert reader.repository.current() is None


def test_current_pool_and_archive_skip_f10_reports_and_bse_mapping(tmp_path,monkeypatch):
    from guanheng_app.observation import ashare_public

    basic=dict(fields=['code','type','ipoDate','outDate'],rows=[
        ['sh.600001','1','2020-01-01',''],
        ['sh.689009','1','2020-10-29',''],
        ['sz.000001','1','2020-01-01','']])
    daily=dict(fields=['code','date'],rows=[['sh.600001',DAY],['sh.689009',DAY],['sz.000001',DAY]])
    bse_static={'920001':dict(xxzqjb='T',fxssrq='20211115',xxtpbz='F',xxzrzt='N')}
    bse_quotes={'920001':dict(xxhbzl='人民币',hqcjsl=100,hqzjcj=10,hqzrsp=9,hqjsrq=DAY.replace('-',''),hqgxsj='150000')}
    pool=current_pool(basic,daily,bse_static,bse_quotes,[],[],{},DAY,check=lambda:None)
    assert pool['members']==['bj.920001','sh.600001','sh.689009','sz.000001']
    assert pool['known_market_count']==4 and pool['unresolved_identity_count']==0
    assert pool['excluded_members']=={}

    archive,_reader=owner(tmp_path)
    archive.published_inputs=False
    archive.fetch.timeout=20
    def unexpected_http(*_args,**_kwargs):
        raise AssertionError('security_part/create should not fetch F10 reports or BSE mapping')
    archive.fetch.get=unexpected_http

    def build_table(kind):
        if kind=='stock_basic':
            return basic['fields'],basic['rows']
        return (['date','code','close','preclose','volume','turn','tradestatus'],
                [[DAY,'sh.600001','10','9','1000','1.5','1'],
                 [DAY,'sh.689009','40','39','1000','1.5','1'],
                 [DAY,'sz.000001','12','11','1000','1.5','1']])

    class FakeClient:
        def __init__(self,*_args,**_kwargs):pass
        def __enter__(self):return self
        def __exit__(self,*_args):return False
        def table(self,kind,*_args,**_kwargs):
            fields,rows=build_table(kind)
            sha=archive.fetch.objects.put(encode(dict(fields=fields,rows=rows)))
            archive.fetch.records.append(dict(kind=kind,sha256=sha,source_host='baostock',
                retrieved_at='2026-10-30T08:00:00+00:00',media_type='application/json'))
            return fields,rows

    monkeypatch.setattr(ashare_public,'BaostockClient',FakeClient)
    bse_quote_sha=archive.fetch.objects.put(encode([dict(number=0,size=20,totalElements=1,totalPages=1,
        firstPage=True,lastPage=True,numberOfElements=1,content=[{'hqzqdm':'920001',**bse_quotes['920001']}])]))
    bse_static_sha=archive.fetch.objects.put(encode([dict(number=0,size=20,totalElements=1,totalPages=1,
        firstPage=True,lastPage=True,numberOfElements=1,content=[{'xxzqdm':'920001','xxjsrq':DAY.replace('-',''),
            'xxhbzl':'00',**bse_static['920001']}])]))
    monkeypatch.setattr(archive,'bse_part',lambda day:dict(date=day,
        bse_quotes=[dict(path='q0.json',sha256=bse_quote_sha,received_at='2026-10-30T08:00:00+00:00')],
        bse_static=[dict(path='s0.json',sha256=bse_static_sha,received_at='2026-10-30T08:00:00+00:00')]))
    monkeypatch.setattr(archive,'normalizer',lambda _c,_m,_s,_e:{})

    manifest,rows=archive.create(DAY)
    assert rows=={}
    assert manifest['date']==DAY
    saved_universe=decode_obj(archive.fetch.objects.get(manifest['universe']['sha256']))
    assert saved_universe['members']==['bj.920001','sh.600001','sh.689009','sz.000001']
    assert saved_universe['source_identity_sha256'] is None


def decode_obj(raw):
    import json
    return json.loads(raw.decode('utf-8'))
