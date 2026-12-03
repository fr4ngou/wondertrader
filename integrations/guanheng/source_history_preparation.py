"""显式源值按需补齐：原bound收据、原Importer和原Reader的有限编排。"""
from __future__ import annotations

import csv
from datetime import datetime,timedelta,timezone
import hashlib
import io
from itertools import chain
import os
from pathlib import Path
import re
import logging
import shutil
import threading
import time
from uuid import uuid4

from guanheng_qmt_shm_agent.protocol import canonical,decode
from guanheng_qmt_shm_agent.history_1m import validated_row
from guanheng_qmt_shm.private_files import create_private_directory,write_private_new
from ..guanheng_market_client import API_VERSION,MarketUnavailable,validate_request,validate_response
from .models import IntegrationUnavailable
from .qmt_minute_import import import_dataset,_Native
from .source_market import NativeSourceMarket,create_native_source_market
from .quote_collection_service import MinuteRecoveryTiming, _inspect, _read
from .source_history_transport import BoundHistorySource,SourcePending,require
from .source_history_reads import HistoryReadOperations, READ_TICKET_ENDED, retained_resume_state
from .source_history_selection import select_sources,SourceSelectionConflict
from .source_history_repository import PreparedHistoryRepository,PreparedHistoryReader,PreparedHistoryBudget,local_history_candidates,recovery_preferences
from . import source_history_followup as followup

SHANGHAI=timezone(timedelta(hours=8))
_LOG = logging.getLogger(__name__)


class SourcePreparationBudget(ValueError):
    """仅表示显式本地准备额度；原任务身份和已有值保持。"""


def budget(value):
    if not value:raise SourcePreparationBudget('explicit source preparation budget')


def stamp(value):
    return datetime.strptime(str(value),'%Y%m%d%H%M').replace(tzinfo=SHANGHAI)


def label(value):
    return int(value.strftime('%Y%m%d%H%M'))


def failure(code,reason):
    return dict(api_version=API_VERSION,status=dict(code=code,reason=reason),data={})


class SourcePreparingMarket:
    """创建线程独占；旧根与至多一个窗口Reader各有显式缓存额度。"""

    def __init__(self,configuration,*,environ=None,clock=time.monotonic,wall_clock=time.time,transport_port=None):
        self.owner=threading.get_ident();self.base=self.overlay=self.lock=self.published_reader=None
        self.overlay_key=None;self.closed=False;self.clock=clock;self.wall_clock=wall_clock
        self._retained_resume_paths=None  # 启动时逐批扫描，原请求责任仍由窗口及slot持有。
        self._retained_scan_complete=False  # 已读完旧注册目录，后续只复查具体窗口。
        self._retained_revisit={}  # 原读取待接续窗口，按登记顺序推进。
        self.on_pending_day=None  # 维护创建线程用同一启动扫描恢复尚未派发的缺口。
        try:
            require(type(configuration)is dict and set(configuration)=={'mode','base','preparation'}and configuration['mode']=='source-preparing')
            self.base_configuration=configuration['base'];c=configuration['preparation']
            require(type(c)is dict and set(c)-{'follow_up','symbols','retained_reads','closed_day_recovery','partitioned_receipts'}=={'enabled','workspace','host','helper','source_profile',
                'timeout_seconds','max_windows','max_window_minutes','max_pages','max_rows','max_bytes','overlay_cache_bars','max_import_attempts'})
            require(c['enabled']is True)
            self.follow=followup.configuration(c['follow_up'])if 'follow_up'in c else None
            require(type(c.get('retained_reads',False))is bool)
            self.closed_day_recovery=c.get('closed_day_recovery',False)  # 显式完整闭合日恢复；原始Writer归档和旧默认冲突规则保持。
            require(type(self.closed_day_recovery)is bool and(not self.closed_day_recovery or c.get('retained_reads',False)))
            self.partitioned=c.get('partitioned_receipts',False)  # 新根按证券分目录；旧配置身份保持。
            require(type(self.partitioned)is bool and(not self.partitioned or self.closed_day_recovery))
            self.receipt_schema=('qmt.source-history-preparation-receipt.v5'if self.partitioned
                else'qmt.source-history-preparation-receipt.v4'if self.closed_day_recovery
                else'qmt.source-history-preparation-receipt.v3'if c.get('retained_reads',False)
                else'qmt.source-history-preparation-receipt.v2'if self.follow else'qmt.source-history-preparation-receipt.v1')
            for key,maximum in [('max_windows',1000000 if self.partitioned else 1024),('max_window_minutes',7200),('max_pages',128),
                    ('max_rows',100000),('max_bytes',67108864),('overlay_cache_bars',1000000)]:
                require(type(c[key])is int and 1<=c[key]<=maximum)
            require(type(c['timeout_seconds'])in(int,float)and .1<=c['timeout_seconds']<=30)
            # 正式配置省略symbols，查询按来源支持的市场进入补齐。
            # 旧配置的显式测试范围保留原语义，避免改写原收据身份。
            if 'symbols'in c:
                require(type(c['symbols'])is list and 1<=len(c['symbols'])<=128 and len(set(c['symbols']))==len(c['symbols'])
                    and all(type(s)is str and re.fullmatch(r'[0-9]{6}\.(SH|SZ)',s)for s in c['symbols']))
            require(type(c['helper'])is dict and set(c['helper'])=={'library','sha256'})
            self.c=decode(canonical(c));self.identity=hashlib.sha256(canonical(configuration)).hexdigest()
            self.root=Path(c['workspace']);require(self.root.is_absolute()and self.root.drive.upper()=='E:')
            _inspect(self.root.parent,True)
            if not self.root.exists():create_private_directory(self.root)
            _inspect(self.root,True)
            marker=self.root/'configuration.json'
            if marker.exists():require(_read(marker,c['max_bytes'])==canonical(configuration))
            else:write_private_new(marker,canonical(configuration))
            owner=self.root/'owner.lock'
            if not owner.exists():write_private_new(owner,b'0')
            _inspect(owner);self.lock=owner.open('r+b')
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(self.lock.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.repository=PreparedHistoryRepository(self.root,self.identity,self.receipt_schema,
                c['max_windows'],partitioned=self.partitioned)
            self.window_count=sum(1 for _ in self.repository.directories(on_unavailable=self._receipt_error))
            # 唯一写owner启动核实；新增窗口递增，避免逐次扫描全市场。
            self.source=BoundHistorySource(c['host'],environ=environ,clock=clock,transport_port=transport_port)
            self.reads=HistoryReadOperations(self.source,self.root,retained=c.get('retained_reads',False))
            helper=Path(c['helper']['library'])
            require(helper.is_absolute());_inspect(helper)
            require(helper.stat().st_nlink==1)
            # 制品和ABI在任何SDK副作用前核验，仍复用Importer唯一加载逻辑。
            dependency=_Native(helper,c['helper']['sha256']);dependency.close()
            self.base=create_native_source_market(configuration['base'])
            self.published_reader=PreparedHistoryReader(self.base_configuration,self.c,clock=self.clock)
            self._profile(None,'validation-only')
        except BaseException:
            self.close();raise

    def _check(self):
        require(threading.get_ident()==self.owner and not self.closed)

    def _members(self):
        return self.repository.count()

    @staticmethod
    def _retained_records(state):
        """仅枚举本窗口已经登记的原读取，包含before/after、HPR和全部后继capture。"""
        for phase in ('before','after'):
            if state[phase] is not None:
                for record in state[phase]['pages']:
                    require(record['request']['operation_id']=='market.history_1m')
                    yield record
        if state['prepare'] is not None:
            require(state['prepare']['request']['operation_id']=='market.history_prepare')
            yield state['prepare']
        tracking=state.get('follow_up')
        if tracking is not None:
            for capture in tracking['reads']:
                if capture['capture'] is not None:
                    for record in capture['capture']['pages']:
                        require(record['request']['operation_id']=='market.history_1m')
                        yield record

    @staticmethod
    def _receipt_error(path, error):
        _LOG.warning('minute receipt resume failed: window=%s error=%s errno=%s winerror=%s',
                     path.name, type(error).__name__, getattr(error, 'errno', None), getattr(error, 'winerror', None))

    def resume_read_responsibility(self,deadline,*,maximum_windows=64):
        """跨滚动日期续核原已派发读取；至多一个原ID，不产生新Source请求。"""
        self._check()
        require(type(maximum_windows)is int and 1<=maximum_windows<=64)
        if not self.c.get('retained_reads',False):
            return retained_resume_state('idle')
        if self._retained_resume_paths is None and not self._retained_scan_complete:
            self._retained_resume_paths = iter(self.repository.directories(on_unavailable=self._receipt_error))
        scan_deadline = min(deadline, self.clock() + 1)
        scanned = 0
        while scanned < maximum_windows and self.clock() < scan_deadline:
            if not self._retained_scan_complete:
                directory = next(self._retained_resume_paths, None)
                if directory is None:
                    self._retained_scan_complete = True
                    continue
            elif self._retained_revisit:
                directory = next(iter(self._retained_revisit))
                del self._retained_revisit[directory]
            else:
                return retained_resume_state('idle', scanned_windows=scanned)
            scanned += 1
            path = directory / 'receipt.json'
            if not path.exists():
                continue
            try:
                state = decode(_read(path, self.c['max_bytes']))
                query = state['query']
                require(state['schema'] == self.receipt_schema and state['configuration_sha256'] == self.identity
                        and self.repository.directory(query)[1] == directory)
                symbol = query['code'] + ('.SH' if query['exchange'] == 'SSE' else '.SZ')
                if state.get('maintenance_open') and getattr(self, 'on_pending_day', None) is not None:
                    self.on_pending_day(query['exchange'] + '.' + query['code'], stamp(query['from']).date().isoformat())
                for record in self._retained_records(state):
                    if record.get('consumed') is True or record.get('retained_slot') is None:
                        continue
                    arguments = record['request']['arguments']
                    require(arguments['symbol'] == symbol and str(query['from']) + '00' <= arguments['start_time']
                            <= arguments['end_time'] <= str(query['to']) + '00')
                    rid = record['request'].get('request_id')
                    try:
                        result = self.reads.resume_existing(record, lambda: self._save(directory, state), deadline)
                    except SourcePending:
                        self._retained_revisit[directory] = None
                        return retained_resume_state('pending', record['request'].get('request_id') or rid, scanned)
                    if result is not None:
                        self._retained_revisit[directory] = None
                        return dict(result, scanned_windows=scanned)
            except OSError as error:
                self._receipt_error(directory, error)
                self._retained_revisit[directory] = None
                return retained_resume_state('unavailable', scanned_windows=scanned)
            except (ValueError, KeyError, TypeError) as error:
                # 保留坏回执，续查下一窗口，防止一个档案拖住全部窗口。
                self._receipt_error(directory, error)
        return retained_resume_state('scanning', scanned_windows=scanned)

    def native_day_complete(self, query, grid):
        """重启后优先确认原生文件是否已经自然补齐，使用实际可读分钟。"""
        request = dict(api_version=API_VERSION, action='history.source-query', request=query)
        _, batches = self.base.source_batches(request)
        selected = select_sources(batches, query)
        return selected is not None and [row['minute'] for row in selected['bars']] == grid

    def track_maintenance_day(self, query, *, pending):
        """待处理状态沿原准备窗口持久化，首次发现时不生成来源请求。"""
        _, directory, state = self._state(query, maintenance_open=pending)
        if bool(state.get('maintenance_open')) != pending:
            state['maintenance_open'] = pending  # 该窗口仍待通过原生回读验收。
            self._save(directory, state)
        if not pending:
            self._remember_unfinished_reads(directory, state)

    def _remember_unfinished_reads(self, directory, state):
        # 本地补齐可能早于QMT送回原结果。归档成功各自保留原已派发读取的交接责任。
        if (self.c.get('retained_reads') and directory not in self._retained_revisit
                and any(record.get('retained_slot') is not None and record.get('consumed') is not True
                        for record in self._retained_records(state))):
            self._retained_revisit[directory] = None

    def _save(self,directory,state):
        raw = canonical(state)
        file_limit = min(self.c['max_bytes'], 16777216)  # 私有写入接口支持的最大单文件字节数。
        if len(raw) > file_limit:
            raise SourcePreparationBudget('window receipt exceeds byte budget')
        temporary=directory/('receipt-'+uuid4().hex+'.tmp')
        try:
            write_private_new(temporary, raw, maximum_bytes=file_limit)
            os.replace(temporary, directory/'receipt.json')
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                _LOG.warning('minute receipt scratch cleanup failed: window=%s', directory.name)

    def _state(self,query,*,maintenance_open=False):
        selected={key:query[key]for key in ('exchange','code','from','to')}
        key,directory=self.repository.directory(selected)
        if not directory.exists():
            budget(self.window_count<self.c['max_windows'])
            if self.partitioned and not directory.parent.exists():create_private_directory(directory.parent)
            create_private_directory(directory);self.window_count+=1
        _inspect(directory,True)
        if (directory/'receipt.json').exists():
            state=decode(_read(directory/'receipt.json',self.c['max_bytes']))
            require(state['schema']==self.receipt_schema and
                state['configuration_sha256']==self.identity and state['query']==selected)
        else:
            # 首收据提交前没有任何源调用。原子replace保留旧receipt；缺少最终
            # receipt且仅有首写临时文件，才有资格重建尚未派发的窗口。
            for path in directory.iterdir():
                require(re.fullmatch(r'receipt-[0-9a-f]{32}\.tmp',path.name)is not None);_inspect(path)
                path.unlink(missing_ok=True)
            state=dict(schema=self.receipt_schema,configuration_sha256=self.identity,
                query=selected,window_id=str(uuid4()),before=None,prepare=None,after=None,published=None,empty=False,imports=[])
            if self.follow:state['follow_up']=None
            if maintenance_open:
                state['maintenance_open'] = True
            self._save(directory,state)
        return key,directory,state

    def _profile(self,binding,version):
        profile=self.c['source_profile']
        fields={'dataset_version','source_license','input_kind','timezone','minute_boundary','adjustment','factor_version',
            'value_semantics','price_unit','volume_unit','amount_unit'}
        require(type(profile)is dict and set(profile)==fields)
        require(profile['value_semantics']=='source'and profile['adjustment']=='none'and profile['factor_version']==''
            and profile['timezone']=='Asia/Shanghai'and profile['minute_boundary']in('left','right','unknown')
            and profile['price_unit']in('CNY','unknown')and profile['volume_unit']in('share','lot','unknown')
            and profile['amount_unit']in('CNY','unknown')and profile['input_kind']in('synthetic','qmt_export'))
        require(all(type(profile[k])is str and 1<=len(profile[k])<=128 for k in('dataset_version','source_license')))
        source=dict(provider='Qmt',instance_id='validation',session_id='validation',generation=1)
        if binding is not None:
            source.update(instance_id=binding['host_instance_id'],
                # 原运输generation是nonce字符串；不伪造序号。完整B摘要区分每代，
                # generation=1表示这一份固定绑定捕获，原nonce完整留在采集收据。
                session_id='shm:'+hashlib.sha256(canonical(binding)).hexdigest(),generation=1)
        return dict(profile,**source,dataset_version=profile['dataset_version']+':'+version)

    def _reads(self,state,phase,directory,symbol,start,end,deadline,*,holder=None,expected_binding=None):
        with MinuteRecoveryTiming.detail('read_qmt_pages'):
            return self._read_pages(state, phase, directory, symbol, start, end, deadline,
                                    holder=holder, expected_binding=expected_binding)

    def _read_pages(self,state,phase,directory,symbol,start,end,deadline,*,holder=None,expected_binding=None):
        save=lambda:self._save(directory,state)
        holder=state if holder is None else holder
        verified = holder.get('verified', False)
        if holder[phase]is None:
            require(not verified)
            metadata=self.source.binding(deadline)
            if expected_binding is not None and metadata['binding'] != expected_binding:
                raise SourcePending('source changed before readback started')
            limits=metadata['profile']['operation_profiles']['market.history_1m']['limits']
            maximum=limits['max_rows'];calendar_days=limits['max_calendar_days']
            require(maximum>=2)
            pages=[];cursor=start
            while cursor<=end:
                budget(len(pages)<self.c['max_pages'])
                calendar_end=cursor.replace(hour=0,minute=0)+timedelta(days=calendar_days,minutes=-1)
                last=min(end,cursor+timedelta(minutes=maximum-2),calendar_end)
                arguments=dict(symbol=symbol,start_time=cursor.strftime('%Y%m%d%H%M00'),end_time=last.strftime('%Y%m%d%H%M00'),max_rows=maximum)
                pages.append(self.reads.plan('market.history_1m',arguments,metadata,deadline,directory))
                cursor=last+timedelta(minutes=1)
            holder[phase]=dict(binding=metadata['binding'],pages=pages);save()
        if expected_binding is not None and holder[phase]['binding']!=expected_binding:
            raise SourcePending('source changed before readback resumed')
        pages=holder[phase]['pages']
        require(type(pages)is list and 1<=len(pages)<=self.c['max_pages'])
        if self.follow:self._capacity(pages[0]['limits'],len(pages))
        rows=[];previous=None;cursor=start
        for record in pages:
            args=record['request']['arguments']
            require(record['request']['operation_id']=='market.history_1m'and record['binding']==holder[phase]['binding']
                and args['symbol']==symbol and args['start_time']==cursor.strftime('%Y%m%d%H%M00'))
            last=stamp(int(args['end_time'][:12]))
            limits=record['profile']['operation_profiles']['market.history_1m']['limits']
            require(args['end_time']==last.strftime('%Y%m%d%H%M00')and cursor<=last<=end
                and args['max_rows']==limits['max_rows']and(last.date()-cursor.date()).days<limits['max_calendar_days']
                and int((last-cursor).total_seconds()/60)+1<args['max_rows'])
            cursor=last+timedelta(minutes=1)
            result = self.reads.saved_reply(record) if verified else self.reads.observe(record,save,deadline)
            require(result is not None and result['ok'] is True)
            data=result['data'];args=record['request']['arguments']
            require(type(data)is dict and set(data)=={'schema_version','symbol','period','start_time','end_time','max_rows','rows','coverage','source_options'}
                and data['schema_version']=='qmt.history-1m.v1'and data['symbol']==symbol and data['period']=='1m'
                and data['start_time']==args['start_time']and data['end_time']==args['end_time']and data['max_rows']==args['max_rows']
                and data['coverage']=='unknown'and data['source_options']==dict(dividend_type='none',fill_data=False,subscribe=False))
            require(type(data['rows'])is list and len(data['rows'])<args['max_rows'])
            for row in data['rows']:
                require(type(row)is dict and set(row)=={'time','open','high','low','close','volume','amount'})
                checked=validated_row(tuple(row[k]for k in('time','open','high','low','close','volume','amount')),
                    stamp(int(args['start_time'][:12])).timestamp()*1000,stamp(int(args['end_time'][:12])).timestamp()*1000,previous)
                rows.append(checked);previous=checked[0];require(len(rows)<=self.c['max_rows'])
        require(cursor==end+timedelta(minutes=1))
        # 完整窗口读前后来源固定；新代不能把旧片重标为本次来源。
        if not verified:require(self.source.binding(deadline)['binding']==holder[phase]['binding'])
        return rows,holder[phase]['binding']

    def _capacity(self,limits,pages=None):
        # 保留客户端逐页消费，Host按原票据到期回收；持久窗口总数不等于同时驻留请求数。
        windows=1 if self.c.get('retained_reads',False)else self.c['max_windows']
        pages=self.c['max_pages']if pages is None else pages
        try:followup.capacity(self.follow,windows,pages,limits)
        except followup.FollowUpExhausted as error:raise SourcePreparationBudget(str(error))from None

    def _closed_grid(self,query):
        if not self.closed_day_recovery:return[]
        first,last=stamp(query['from']),stamp(query['to'])
        if first.date()!=last.date():return[]
        expected=self.base.expected_minutes(query['exchange']+'.'+query['code'],first.date().isoformat())
        return expected if expected and query['from']==expected[0]and query['to']==expected[-1]else[]

    def _complete_rows(self,state,rows):
        expected=self._closed_grid(state['query'])
        actual=[label(datetime.fromtimestamp(row[0]/1000,SHANGHAI))for row in rows]
        return bool(expected)and actual==expected

    def _source_window(self, query, start, end):
        first = max(start, end - timedelta(minutes=self.c['max_window_minutes'] - 1))
        return dict(query, **{'from': label(first)})

    def recover_source_day(self, query, grid):
        """维护线程直接接续日历选定的窗口，返回有整日发布证明的分钟数。"""
        self._check()
        require(self.closed_day_recovery and grid and query['from'] == grid[0]
                and query['to'] == grid[-1] and query['limit'] == len(grid))
        symbol = query['code'] + ('.SH' if query['exchange'] == 'SSE' else '.SZ')
        if 'symbols' in self.c and symbol not in self.c['symbols']:
            return 0
        deadline = self.clock() + self.c['timeout_seconds']
        window = self._source_window(query, stamp(query['from']), stamp(query['to']))
        state = self._window(window, deadline)
        published = state['published']
        if published is None or published.get('reconciled_day') is None:
            return 0
        return self._reuse_published_day(state, window, query, grid, deadline) or 0

    def _reuse_published_day(self, state, window, query, grid, deadline):
        _, directory = self.repository.directory(window)
        valid = self._published_day_valid(state, query, grid, deadline)
        if valid is None:
            return 0
        if not valid:
            if not self._repair_day(state, directory, query, grid, deadline):
                return None
        elif state.get('maintenance_open'):
            state['maintenance_open'] = False
            self._save(directory, state)
        self._remember_unfinished_reads(directory, state)
        return len(grid)

    def observe_published_day(self, query, grid, proof=None):
        """上次实际回读仍指向同样文件时保持证明；文件变化才重新读目标版本。"""
        symbol = query['code'] + ('.SH' if query['exchange'] == 'SSE' else '.SZ')
        if proof is not None:
            published, files = proof
            try:
                if self.published_reader.archive_files(published, symbol) == files:
                    return proof
            except FileNotFoundError:
                pass
        deadline = self.clock() + self.c['timeout_seconds']
        state = self.repository.read_window(query, deadline=deadline,
            byte_budget=[self.c['max_bytes']], clock=self.clock)
        published = state['published'] if state else None
        if published and published.get('reconciled_day'):
            valid = self._published_day_valid(state, query, grid, deadline)
            if valid is None:
                raise SourcePending('published minute reader temporarily unavailable')
            if valid:
                return published, self.published_reader.overlay_files
        return None

    def _published_day_valid(self, state, query, grid, deadline):
        symbol = query['code'] + ('.SH' if query['exchange'] == 'SSE' else '.SZ')
        try:
            self._select(state['window_id'], state['published'], symbol)
            return self._matches_published_grid(query, grid, deadline)
        except (FileNotFoundError, ValueError):
            return False

    def _matches_published_grid(self, query, grid, deadline):
        result = self._selected_query(dict(api_version=API_VERSION, action='history.source-query', request=query), deadline)
        if result['status']['code'] != 'Ok':
            return None
        return [row['minute'] for row in result['data']['bars']] == grid

    def _repair_day(self, state, directory, query, grid, deadline):
        # 已归档窗口的原输入独立保留，修复无需重新请求 QMT。
        previous = Path(state['published']['root']).parent
        require(previous.parent == directory and previous.name in state['imports'])
        frozen = previous / 'input'
        try:
            csv_bytes = _read(frozen / 'bars.csv', self.c['max_bytes'])
            manifest = _read(frozen / 'manifest.json', self.c['max_bytes'])
            expected = decode(manifest)['securities'][0]['chunks'][0]['sha256']
            require(hashlib.sha256(csv_bytes).hexdigest() == expected)
        except (FileNotFoundError, ValueError, KeyError, IndexError, TypeError):
            return False  # 冻结输入已确认失效，允许从现有真实来源取得原值。
        symbol = query['code'] + ('.SH' if query['exchange'] == 'SSE' else '.SZ')
        manifest_path, store = self._import_target(state, directory, csv_bytes, manifest, replace_attempt=previous)
        if self.clock() >= deadline:
            raise SourcePending('minute archive repair deadline')
        if not store.exists():
            import_dataset(manifest_path, store, self.c['helper']['library'], self.c['helper']['sha256'],
                max_bars=self.c['max_rows'], max_input_bytes=self.c['max_bytes'], max_total_bars=self.c['max_rows'])
        raw = _read(store / 'qmt-import.json', self.c['max_bytes'])
        published = dict(state['published'], root=str(store), import_receipt_sha256=hashlib.sha256(raw).hexdigest())
        self._verify_candidate(state, directory, published, symbol, query, grid, deadline)
        state['published'] = published
        if state.get('maintenance_open'):
            state['maintenance_open'] = False
        self._save(directory, state)
        return True

    def _verify_candidate(self, state, directory, published, symbol, query, grid, deadline):
        try:
            self._select(state['window_id'], published, symbol)
            match = self._matches_published_grid(query, grid, deadline)
        except (FileNotFoundError, ValueError):
            match = False
        if match is None:
            raise SourcePending('candidate minute reader temporarily unavailable')
        if not match:
            # 该根尚未发布。留下原输入和错误证据，下次重新创建当次输出。
            root = Path(published['root'])
            require(root == directory / state['imports'][-1] / 'store'
                    and (state.get('published') is None or root != Path(state['published']['root'])))
            _LOG.warning('discarding invalid unpublished minute archive: window=%s attempt=%s',
                         directory.name, root.parent.name)
            self.published_reader.close()
            if root.exists():
                _inspect(root, True)
                shutil.rmtree(root)
            raise SourcePending('invalid minute candidate will be rebuilt')

    def observe_local_partial_day(self, query, grid, cache_root, previous=None):
        """核对历史日部分归档的观察收据；previous 仅接收该窗口上次成功核对的结果。"""
        from .qmt_local_dat import CacheExportError, minute_dat_stamp
        self._check()
        if (not self.closed_day_recovery or not grid or query['from'] != grid[0]
                or query['to'] != grid[-1]):
            return None
        grid_sha = hashlib.sha256(canonical(list(grid))).hexdigest()
        symbol = query['code'] + ('.SH' if query['exchange'] == 'SSE' else '.SZ')
        try:
            current_stamp = minute_dat_stamp(cache_root, symbol)
        except (OSError, CacheExportError):
            current_stamp = None

        def matches(proof):
            return (current_stamp is not None and isinstance(proof, dict)
                    and proof.get('dat_stamp') == current_stamp and proof.get('grid_sha256') == grid_sha
                    and type(proof.get('count')) is int
                    and 0 < proof['count'] < len(grid))

        if matches(previous):
            return previous
        state = self.repository.read_window(query, deadline=self.clock() + self.c['timeout_seconds'],
            byte_budget=[self.c['max_bytes']], clock=self.clock)
        if not state or not state.get('local_partials'):
            return None
        proof = state.get('local_partial_observation')
        if not matches(proof):
            return None
        if state.get('maintenance_open'):
            self.track_maintenance_day(query, pending=False)
        return proof

    def recover_local_day(self, query, grid, cache_root):
        """归档本地实际分钟；返回本次本地有效条数，整日资格仍以完整窗口判定。"""
        from .qmt_local_dat import CacheExportError, read_stamped_minute_grid
        self._check()
        require(self.closed_day_recovery and grid and query['from'] == grid[0] and query['to'] == grid[-1])
        deadline = self.clock() + self.c['timeout_seconds']
        existing = self.repository.read_window(query, deadline=deadline,
            byte_budget=[self.c['max_bytes']], clock=self.clock)
        published = existing['published'] if existing is not None else None
        replace_attempt = None
        if published is not None and published.get('reconciled_day') is not None:
            count = self._reuse_published_day(existing, query, query, grid, deadline)
            if count is not None:
                return count
            replace_attempt = Path(published['root']).parent
        symbol = query['code'] + ('.SH' if query['exchange'] == 'SSE' else '.SZ')

        def check():
            if self.clock() >= deadline:
                raise SourcePending('local source deadline')

        with MinuteRecoveryTiming.detail('read_local_dat'):
            try:
                rows, digest, dat_stamp = read_stamped_minute_grid(cache_root, symbol, grid, check=check)
            except (OSError, CacheExportError):
                return 0
        if not rows:
            return 0
        if existing is None:
            _, directory, state = self._state(query)
        else:
            _, directory = self.repository.directory(query)
            state = existing
        local_partial = len(rows) < len(grid)
        if local_partial:
            archived = {minute for item in state.get('local_partials', ())
                        for minute in item['minutes']}
            additions = [row for row in rows
                         if label(datetime.fromtimestamp(row[0] / 1000, SHANGHAI)) not in archived]
            observation = dict(
                dat_stamp=dat_stamp,  # 本次读取的文件指纹；读取期间变化则留空，下一轮重新读取。
                count=len(rows),  # 本次DAT的有效条数，历次片段的并集另由local_partials记录。
                grid_sha256=hashlib.sha256(canonical(list(grid))).hexdigest())  # 本次使用的完整交易网格。
            if additions:
                self._publish(state, directory, symbol, additions, None, deadline, local_digest=digest,
                              local_partial=True, local_observation=observation)
            elif state.get('local_partial_observation') != observation:
                state['local_partial_observation'] = observation
                self._save(directory, state)
            return len(rows)
        self._publish(state, directory, symbol, rows, None, deadline, local_digest=digest,
                      replace_attempt=replace_attempt)
        self._remember_unfinished_reads(directory, state)
        return len(rows)

    def _publish(self,state,directory,symbol,rows,binding,deadline,*,local_digest=None,local_partial=False,
                 replace_attempt=None,local_observation=None):
        # 本地原件完整性由核过的整日标签证明，无须等自然日翻页。
        complete = self.closed_day_recovery and not local_partial and self._complete_rows(state, rows)
        if self.follow and self.closed_day_recovery and not local_partial and not complete and state['follow_up']is None:
            state['follow_up']=followup.initial(self.follow,self.source.uptime.seconds(),self.wall_clock())
            self._save(directory,state)
        if not rows:
            state['empty']=True;self._save(directory,state);raise SourcePending('source cache window is empty')
        stream=io.StringIO(newline='');writer=csv.writer(stream);writer.writerow(('timestamp','open','high','low','close','volume','amount'))
        for row in rows:writer.writerow((datetime.fromtimestamp(row[0]/1000,SHANGHAI).isoformat(),*(repr(float(v))for v in row[1:])))
        csv_bytes=stream.getvalue().encode('utf8');budget(len(csv_bytes)<=self.c['max_bytes'])
        profile=self._profile(binding,hashlib.sha256(canonical(binding)).hexdigest()[:16]+':'+state['window_id'])
        if local_digest is not None:
            from .qmt_dat_layout import DATASET_VERSION
            profile.update(instance_id='local-dat', session_id='local-dat:' + local_digest,
                           dataset_version=DATASET_VERSION + ':' + local_digest[:32], input_kind='qmt_export',
                           price_unit='unknown', volume_unit='unknown', amount_unit='unknown',
                           minute_boundary='unknown')  # 本地原值证据独立于在线RPC会话及其单位。
        manifest=canonical(dict(schema_version=2,profile=profile,securities=[dict(symbol=symbol,chunks=[dict(path='bars.csv',sha256=hashlib.sha256(csv_bytes).hexdigest())])]))
        with MinuteRecoveryTiming.detail('archive_import'):
            manifest_path,store=self._import_target(state,directory,csv_bytes,manifest,replace_attempt=replace_attempt)
            if self.clock()>=deadline:raise SourcePending('source deadline')
            if not store.exists():
                import_dataset(manifest_path,store,self.c['helper']['library'],self.c['helper']['sha256'],
                    max_bars=self.c['max_rows'],max_input_bytes=self.c['max_bytes'],max_total_bars=self.c['max_rows'])
            receipt=store/'qmt-import.json';raw=_read(receipt,self.c['max_bytes'])
            verified=decode(raw)
            require(verified['schema_version']==2 and verified['status']=='passed'and verified['profile']==profile
                and verified['manifest_sha256']==hashlib.sha256(manifest).hexdigest()
                and verified['helper_sha256']==self.c['helper']['sha256']and len(verified['securities'])==1
                and verified['securities'][0]['symbol']==symbol and verified['securities'][0]['count']==len(rows))
            if self.clock()>=deadline:raise SourcePending('native import returned after deadline')
            published=dict(root=str(store),import_receipt_sha256=hashlib.sha256(raw).hexdigest(),count=len(rows))
        if local_digest is not None:
            published['local_cache_slice_sha256'] = local_digest  # 文件头与本次原始DAT片段的摘要。
        if complete:
            published['reconciled_day']=dict(
                **{'from':state['query']['from'],'to':state['query']['to']},  # 原WT session完整右端范围。
                dataset_version=profile['dataset_version'])  # 固定完整来源版本；原采集和部分恢复根均保留。
        # 注册前原Reader再次验成功收据、同一metadata、DSB和实际行，不把Helper返回当发布。
        with MinuteRecoveryTiming.detail('archive_verify'):
            grid = [label(datetime.fromtimestamp(row[0] / 1000, SHANGHAI)) for row in rows]
            query = dict(state['query'], limit=len(grid))
            self._verify_candidate(state, directory, published, symbol, query, grid, deadline)
            if local_partial:
                published['minutes'] = grid  # 实际归档的标签，后续本地回读只写新的标签。
                state.setdefault('local_partials', []).append(published)
                if local_observation is not None:
                    state['local_partial_observation'] = local_observation
            else:
                state['published'] = published
                state['empty'] = False
                if complete:
                    state.pop('local_partials', None)
                    state.pop('local_partial_observation', None)
                    if state.get('maintenance_open'):
                        state['maintenance_open'] = False
            self._save(directory, state)

    def _import_target(self,state,directory,csv_bytes,manifest,*,replace_attempt=None):
        """本地失败根保留；仅重做原冻结输入的Importer，不重派任何来源命令。"""
        attempts=state['imports']
        require(type(attempts)is list and attempts==['import-%04d'%n for n in range(1,len(attempts)+1)])
        previous = state.get('published')
        previous_attempt = Path(previous['root']).parent if previous else None
        while True:
            if not attempts:
                attempts.append('import-0001');self._save(directory,state)
            attempt=directory/attempts[-1]
            if attempt == replace_attempt:
                attempts.append('import-%04d' % (len(attempts)+1))
                self._save(directory,state)
                continue
            if not attempt.exists():create_private_directory(attempt)
            _inspect(attempt,True)
            input_root=attempt/'input';store=attempt/'store'
            if not input_root.exists():create_private_directory(input_root)
            _inspect(input_root,True)
            csv_path=input_root/'bars.csv';manifest_path=input_root/'manifest.json'
            csv_exists,manifest_exists=csv_path.exists(),manifest_path.exists()
            csv_info=_inspect(csv_path)if csv_exists else None
            manifest_info=_inspect(manifest_path)if manifest_exists else None
            if store.exists():_inspect(store,True)
            incomplete=csv_exists!=manifest_exists or(store.exists()and not(store/'qmt-import.json').exists())
            if csv_exists and manifest_exists:
                # 创建并不等于完整写入；零长、半写和字节错配均保留在失败尝试。
                matches=csv_info.st_size==len(csv_bytes)and manifest_info.st_size==len(manifest)
                if matches:matches=_read(csv_path,self.c['max_bytes'])==csv_bytes and _read(manifest_path,self.c['max_bytes'])==manifest
                incomplete=incomplete or not matches
            if incomplete:
                if attempt != previous_attempt and not (store/'qmt-import.json').exists():
                    # 尾部未发布半成品由本窗口独占。复用此尝试编号，避免累计失败目录。
                    _LOG.warning('discarding unfinished minute import: window=%s attempt=%s', directory.name, attempt.name)
                    shutil.rmtree(attempt)
                    continue
                attempts.append('import-%04d'%(len(attempts)+1));self._save(directory,state);continue
            if not csv_exists:
                write_private_new(csv_path,csv_bytes);write_private_new(manifest_path,manifest)
            return manifest_path,store

    def _select(self,key,published,symbol):
        self.published_reader.select(key,published,symbol)

    def _selected_query(self,request,deadline):
        return self.published_reader.query(request,deadline)

    def _frozen_followup(self, state):
        tracking = state['follow_up']
        if not tracking or not tracking['reads']:
            return None
        capture = tracking['reads'][-1]
        complete = capture.get('complete', False) if self.closed_day_recovery else not capture['empty']
        return capture if capture['verified'] and complete else None

    def _window(self,query,deadline):
        """选择范围之外的源工作只在这个显式有限窗口推进，原HPR至多一次。"""
        symbol=query['code']+('.SH'if query['exchange']=='SSE'else'.SZ')
        start,end=stamp(query['from']),stamp(query['to'])
        capacity=int((end-start).total_seconds()/60)+1
        target=min(query['limit'],capacity)
        unused,directory,state=self._state(query)
        if state['published']is not None and(not self.closed_day_recovery or state['published'].get('reconciled_day')is not None):return state
        if self.follow and self._frozen_followup(state) is not None:
            self._continue_readback(state, directory, symbol, start, end, deadline)
            return state
        if state['empty']or state['published']is not None:
            if self.follow:
                if self.closed_day_recovery and self._prepare_after_reconnect(
                        state, directory, symbol, start, end, deadline):
                    return state
                self._continue_readback(state, directory, symbol, start, end, deadline)
            return state
        if self.follow and self.closed_day_recovery and state['before'] is not None:
            active = self.source.binding(deadline)['binding']
            previous = (state['after'] or state['before'])['binding']
            interrupted = state['after'] or state['before']
            ended = any(page.get('read_end') == READ_TICKET_ENDED for page in interrupted['pages'])
            if active != previous or ended:
                self._check_read_generation(previous, active)
                if state['follow_up'] is None:
                    state['follow_up'] = followup.initial(self.follow, self.source.uptime.seconds(), self.wall_clock())
                    self._save(directory, state)
                self._continue_readback(state, directory, symbol, start, end, deadline, active)
                return state
        before,binding=self._reads(state,'before',directory,symbol,start,end,deadline)
        # 整日恢复以session标签为准；同条数且尾标签相同仍可能用时段外标签替代缺失分钟。
        sufficient=self._complete_rows(state,before)if self._closed_grid(state['query'])else len(before)>=target
        if sufficient:rows=before
        else:
            if state['prepare']is None:
                metadata=self.source.binding(deadline)
                if self.follow:
                    self._capacity(metadata['limits'],len(state['before']['pages']))
                    state['follow_up']=followup.initial(self.follow,self.source.uptime.seconds(),self.wall_clock())
                state['prepare']=self.reads.plan('market.history_prepare',self.source.prepare_arguments(symbol,
                    start.strftime('%Y%m%d%H%M00'),end.strftime('%Y%m%d%H%M00'),metadata,deadline),metadata,deadline,directory)
                self._save(directory,state)
            rows,binding=self._read_after_prepare(state,directory,symbol,start,end,deadline)
        self._publish(state,directory,symbol,rows,binding,deadline)
        return state

    def _read_after_prepare(self, state, directory, symbol, start, end, deadline, *, binding=None):
        planned=state['prepare']['request']
        require(planned['operation_id']=='market.history_prepare'and planned['arguments']['symbol']==symbol
            and planned['arguments']['period']=='1m'and planned['arguments']['start_time']==start.strftime('%Y%m%d%H%M00')
            and planned['arguments']['end_time']==end.strftime('%Y%m%d%H%M00'))
        try:
            prepared=self.reads.observe(state['prepare'],lambda:self._save(directory,state),deadline)
        except SourcePending:
            # 原未知终态已完整交接时，后续缓存读取仍可独立推进。
            prepared=self.reads.saved_reply(state['prepare'])
            if prepared is None or prepared.get('error_code')!='preparation_unknown':
                raise
        require(prepared['ok']is True or prepared.get('error_code')=='preparation_unknown')
        return self._reads(state,'after',directory,symbol,start,end,deadline,expected_binding=binding)

    def _prepare_after_reconnect(self, state, directory, symbol, start, end, deadline):
        # 只有已验证的换代回查仍有缺口，且首次下载尚未生成身份时，才在当前代准入。
        tracking=state['follow_up']; reads=tracking['reads']
        if not self.c.get('retained_reads',False) or not reads or not reads[-1]['verified'] or reads[-1]['complete']:
            return False
        capture=reads[-1]['capture']
        original=state['before']['binding']
        binding=capture['binding']
        if binding==original or state['after'] is not None:
            return False
        prepare=state['prepare']
        replace=prepare is None or self.reads.can_replace_local_plan(prepare)
        if not replace and prepare['binding']!=binding:
            return False
        try:
            deadline = min(deadline, self.clock() + followup.remaining_seconds(tracking, self.source.uptime.seconds()))
        except followup.FollowUpExhausted:
            return False  # 交下游续查记录原停因；已派发的身份继续由原读取交接负责。
        metadata=self.source.binding(deadline)
        if metadata['binding']!=binding:
            return False
        self._check_read_generation(original,binding)
        if replace:
            self._capacity(metadata['limits'],len(capture['pages']))
            start_text=start.strftime('%Y%m%d%H%M00');end_text=end.strftime('%Y%m%d%H%M00')
            arguments=self.source.prepare_arguments(symbol,start_text,end_text,metadata,deadline)
            state['prepare']=self.reads.plan('market.history_prepare',arguments,metadata,deadline,directory)
            self._save(directory,state)
        rows,binding=self._read_after_prepare(state,directory,symbol,start,end,deadline,binding=binding)
        self._publish(state,directory,symbol,rows,binding,deadline)
        return True

    @staticmethod
    def _check_read_generation(previous, active):
        # 传输代仅影响读取谱系；认证路由、能力及其他绑定仍须一致。
        volatile = {'host_instance_id', 'transport_generation'}
        require({k: v for k, v in previous.items() if k not in volatile}
                == {k: v for k, v in active.items() if k not in volatile})

    def _continue_readback(self, state, directory, symbol, start, end, deadline, active=None):
        try:
            self._follow_up(state, directory, symbol, start, end, deadline, active)
        except (followup.FollowUpExhausted, SourcePreparationBudget) as error:
            reason = str(error)
            if state['follow_up']['stopped_reason'] != reason:
                state['follow_up']['stopped_reason'] = reason
                self._save(directory, state)
            raise SourcePreparationBudget(reason) from None

    def _follow_up(self,state,directory,symbol,start,end,deadline,active=None):
        """空/部分观测后只读；新capture先留额度，原HPR及原请求终态保持。"""
        tracking=state['follow_up'];require(tracking is not None)
        reads=tracking['reads']
        frozen = self._frozen_followup(state)
        if frozen is not None:
            # 完整页与绑定已落盘，导入走自己的截止，来源重新连接也不重读。
            rows, binding = self._reads(state, 'capture', directory, symbol, start, end, deadline, holder=frozen)
            self._publish(state, directory, symbol, rows, binding, deadline)
            return
        generation_changed = False
        if self.closed_day_recovery:
            previous_capture = reads[-1]['capture'] if reads else None
            previous = (previous_capture or state['after'] or state['before'])['binding']
            active = self.source.binding(deadline)['binding'] if active is None else active
            if previous != active:
                self._check_read_generation(previous, active)
                generation_changed = previous_capture is not None
        expired_capture = self.closed_day_recovery and reads and reads[-1]['capture'] is not None and any(
            page.get('read_end') == READ_TICKET_ENDED for page in reads[-1]['capture']['pages'])
        new_capture=not reads or generation_changed or expired_capture or reads[-1]['verified']
        if new_capture:
            followup.admit(tracking,self.follow,self.source.uptime.seconds())
            if reads and self.c.get('retained_reads', False):
                # 新一轮开始后，上轮已交接页只用于追溯。未确认页继续由原ID恢复。
                self.reads.compact_capture(reads[-1]['capture'])
            reads.append(dict(capture=None,verified=False,empty=False))
            self._save(directory,state)
        capture=reads[-1]
        remaining = followup.remaining_seconds(tracking, self.source.uptime.seconds())
        read_deadline = min(deadline, self.clock() + remaining)
        with self.source.rpc_budget(self.follow['rpc_timeout_seconds']):
            rows,binding=self._reads(state,'capture',directory,symbol,start,end,read_deadline,holder=capture,expected_binding=active)
        if self.clock()>=read_deadline:raise SourcePending('follow-up readback returned after deadline')
        capture.update(verified=True,empty=not bool(rows));self._save(directory,state)
        if self.closed_day_recovery:
            capture['complete']=self._complete_rows(state,rows);self._save(directory,state)
        self._publish(state,directory,symbol,rows,binding,deadline)

    def _registered_windows(self,request,preferred,deadline,budget):
        try:
            return self.repository.find(request['request'],preferred,deadline=deadline,
                byte_budget=budget,clock=self.clock)
        except PreparedHistoryBudget as error:
            raise SourcePreparationBudget(str(error))from error

    def _refresh_window(self, window, preferred, candidates, deadline, budget):
        try:
            state = self.repository.read_window(window, deadline=deadline, byte_budget=budget, clock=self.clock)
        except PreparedHistoryBudget as error:
            raise SourcePreparationBudget(str(error)) from error
        others = [(key, value) for key, value in candidates if key != preferred]
        if state is not None and (state['published'] is not None or state.get('local_partials')):
            others.insert(0, (preferred, state))
        return others, state

    def _select_registered(self, candidates, request, original, deadline):
        """仅原成功窗口收据作路由；无第二份价格索引，最多一个活动Reader。"""
        preferences=recovery_preferences(candidates)if self.closed_day_recovery else[]
        known=self.published_reader.batches(candidates,request,deadline)
        batches=chain(known,[original['data']]if original['status']['code']=='Ok'else[])
        local=self.published_reader.batches(local_history_candidates(candidates),request,deadline)
        return select_sources(batches,request['request'],preferred_ranges=preferences,fallback=local)

    def _observation(self,query,window,state,data,phase,reason,deadline):
        preparation='NotNeeded';rid=None;source_rows=0
        if state is not None:
            if state['published']is not None:source_rows=state['published']['count']
            record=state['prepare']
            if record is not None:
                rid=record['request']['request_id'];preparation='Pending'
                if record['result']is not None:
                    terminal=self.reads.saved_reply(record)
                    if terminal is not None:
                        preparation='CallReturned'if terminal['ok']else'Unknown'if terminal.get('error_code')=='preparation_unknown'else'Unavailable'
        if phase in('Pending','Unavailable','NotSupported','Budget'):preparation=phase if rid is None else preparation
        return dict(schema='qmt.source-selection-observation.v1',state=phase if phase in('Archive','Observed')else'Partial',
            source_window=None if window is None else{key:window[key]for key in('from','to')},
            source_rows=source_rows,requested_limit=query['limit'],selected_rows=len(data['bars']),
            preparation_state=preparation,preparation_request_id=rid,reason=reason)

    def call(self,request):
        self._check();request=validate_request(decode(canonical(request)))
        if request['action']=='capabilities':
            result=self.base.call(request)
            result['data']['history']['reason']='已显式启用来源最近N根与有限尾窗准备；原值覆盖保持未知'
            return validate_response(result,request)
        if request['action']!='history.source-query':return self.base.call(request)
        query=request['request'];symbol=query['code']+('.SH'if query['exchange']=='SSE'else'.SZ')
        if 'symbols'in self.c and symbol not in self.c['symbols']:return self.base.call(request)
        deadline=self.clock()+self.c['timeout_seconds'];budget=[self.c['max_bytes']]
        start,end=stamp(query['from']),stamp(query['to'])
        window=self._source_window(query,start,end)
        preferred=hashlib.sha256(canonical({key:window[key]for key in('exchange','code','from','to')})).hexdigest()
        original=data=None;phase='Archive';reason='原档案选择；覆盖未知';state=None
        try:
            # 原from/to/limit先选已有值，准备预算不改变档案查询的允许范围。
            original=self.base.call(request)
            if self.clock()>=deadline:raise SourcePending('archive readback returned after deadline')
            candidates,states=self._registered_windows(request,preferred,deadline,budget)
            state=states.get(preferred)
            if (self.follow and self.closed_day_recovery and state is not None
                    and(state['empty']or state['published']is not None and state['published'].get('reconciled_day')is None)):
                # 部分来源可能与原采集冲突；先推进原只读后继，再做最终选择，避免冲突锁死恢复。
                try:self._window(window,deadline)
                except SourcePending:pass
                candidates,state=self._refresh_window(window,preferred,candidates,deadline,budget)
            data=self._select_registered(candidates,request,original,deadline)
            ready=data is not None and len(data['bars'])>=min(query['limit'],int((end-start).total_seconds()/60)+1)and data['bars'][-1]['minute']==query['to']
            expected=self._closed_grid(window)
            if expected:ready=data is not None and[bar['minute']for bar in data['bars']]==expected
            if state is not None and state['published']is not None:
                phase='Observed'if state['published']['count']>=min(query['limit'],int((end-start).total_seconds()/60)+1)else'Partial'
                reason='有限尾窗已实际回读；返回最近可读原值，未授市场完整覆盖'
            elif ready and state is not None:
                phase='Pending';reason='已读足量档案；同尾窗原准备身份及未发布状态保持待核查'
            elif not ready:
                if end.date()>=datetime.now(SHANGHAI).date():
                    phase='NotSupported';reason='已读档案；原v6不读取或补齐当日及未来分钟'
                else:
                    phase='Pending';reason='已返回可读原值；有限尾窗准备仍待核查'
                    try:self._window(window,deadline)
                    except SourcePending:pass
                    except SourcePreparationBudget as error:
                        phase='Budget';reason='已返回可读原值；有限准备预算已停，尾部待补：'+str(error)
                    except (OSError,ValueError,KeyError,TypeError,MarketUnavailable,IntegrationUnavailable):phase='Unavailable'
                    if self.clock()>=deadline:raise SourcePending('source original deadline')
                    candidates,state=self._refresh_window(window,preferred,candidates,deadline,budget)
                    data=self._select_registered(candidates,request,original,deadline)
                    if state is not None and state['published']is not None:
                        phase='Observed'if state['published']['count']>=min(query['limit'],int((end-start).total_seconds()/60)+1)else'Partial'
                        reason='有限尾窗已实际回读；返回最近可读原值，未授市场完整覆盖'
            if data is None:
                return failure('NotSupported'if phase=='NotSupported'else'Unavailable'if phase=='Unavailable'else'Backpressure'if phase=='Budget'else'Pending',reason if phase=='Budget'else'来源当前无可读原值，准备及覆盖仍待核查')
            data['observation']=self._observation(query,window if phase!='Archive'else None,state,data,phase,reason,deadline)
            if self.clock()>=deadline:raise SourcePending('source selection deadline')
            if len(canonical(data))>self.c['max_bytes']:raise SourcePreparationBudget('source selection bytes')
            return validate_response(dict(api_version=API_VERSION,status=dict(code='Ok',reason=reason),data=data),request)
        except SourceSelectionConflict:return failure('Conflict','最终选择中的原来源分钟存在不同原值，保留各自证据')
        except SourcePreparationBudget:
            if self.clock()>=deadline:return failure('Pending','原准备截止已耗尽；请按原选择核查')
            if data is None and original is not None and original['status']['code']=='Ok':data=original['data']
            if data is None or not data['bars']:
                return failure('Backpressure','来源准备超过明确额度，原身份及产物保留')
            data=decode(canonical(data))
            reason='本次返回已核最近原值及分段来源；新根注册或准备超过明确预算，尾部待补'
            data['observation']=self._observation(query,window,state,data,'Budget',reason,deadline)
            if len(canonical(data))>self.c['max_bytes']:return failure('Backpressure','来源选择超过明确响应字节额度，原值与身份保留')
            return validate_response(dict(api_version=API_VERSION,status=dict(code='Ok',reason=reason),data=data),request)
        except SourcePending:return failure('Pending','正在核查原来源请求或缓存发布；请按原选择重读')
        except (OSError,ValueError,KeyError,TypeError):return failure('Unavailable','来源选择、身份或原生发布未完成')

    def close(self):
        require(threading.get_ident()==self.owner)
        if self.published_reader is not None:self.published_reader.close();self.published_reader=None
        if self.base is not None:self.base.close();self.base=None
        if self.lock is not None:self.lock.close();self.lock=None
        self.closed=True
