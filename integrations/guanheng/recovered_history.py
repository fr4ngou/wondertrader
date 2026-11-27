"""采集owner已发布的分钟恢复只读接线；查询不持有生产锁、不访问来源Host。"""
from itertools import chain
from contextlib import contextmanager
from pathlib import Path
import hashlib
import threading
import time

from guanheng_qmt_shm_agent.protocol import canonical, decode
from ..guanheng_market_client import API_VERSION, validate_request, validate_response
from .market_generation import read_fixed
from .source_history_repository import PreparedHistoryBudget, PreparedHistoryRepository, PreparedHistoryReader, recovery_preferences
from .source_history_selection import select_sources, SourceSelectionConflict
from .source_history_transport import SourcePending, require


class RecoveredSourceMarket:
    """创建线程拥有原Reader；只读同一个生产配置及其原子发布收据。"""

    def __init__(self, configuration, *, max_response_bytes=8388608, clock=time.monotonic):
        self.owner = threading.get_ident()  # 原服务线程拥有全部原生对象和关闭。
        self.base = self.reader = self.delegate = None  # 分钟base、窗口Reader及可选原动态读方均由本线程拥有。
        self.closed = False  # 成功关闭后禁止继续读取。
        self.clock = clock  # 同次读取共用一个绝对截止。
        self.maximum = max_response_bytes  # 原公开服务响应字节上限。
        try:
            require(type(configuration) is dict and {'mode', 'base', 'producer'} <= set(configuration)
                    <= {'mode', 'base', 'producer', 'delegate'}
                    and configuration['mode'] == 'source-recovered')
            descriptor = configuration['producer']
            require(type(descriptor) is dict and set(descriptor) == {'path', 'sha256'}
                    and Path(descriptor['path']).is_absolute())
            producer = decode(read_fixed(descriptor['path'], maximum=16777216, identity=descriptor['sha256']))
            require(type(producer) is dict and set(producer) == {'mode', 'base', 'preparation'}
                    and producer['mode'] == 'source-preparing' and producer['base']['mode'] == 'source-collected'
                    and configuration['base']['mode'] == 'source-collected')
            # 日线消费可保留自己的原目录/文件Reader；分钟数据集和标准Reader须与同一生产者完全一致。
            for key in ('collection', 'minute_native'):
                require(producer['base'][key] == configuration['base'][key])
            c = producer['preparation']
            require(c['enabled'] is True and c['retained_reads'] is True
                    and c['closed_day_recovery'] is True and c['partitioned_receipts'] is True)
            require(type(c['timeout_seconds']) in (int, float) and .1 <= c['timeout_seconds'] <= 30
                    and type(c['max_bytes']) is int and 1 <= c['max_bytes'] <= 67108864
                    and type(c['max_windows']) is int and 1 <= c['max_windows'] <= 1000000)
            root = Path(c['workspace'])
            require(root.is_absolute() and root.drive.upper() == 'E:')
            self.producer = producer  # 仅固定配置及凭据环境变量名称；此读方不加载来源密钥。
            self.identity = hashlib.sha256(canonical(producer)).hexdigest()  # 原准备owner收据身份。
            self.repository = PreparedHistoryRepository(root, self.identity,
                'qmt.source-history-preparation-receipt.v5', c['max_windows'], partitioned=True)
            self.reader = PreparedHistoryReader(producer['base'], c, clock=clock)
            from .source_market import create_native_source_market
            self.base = create_native_source_market(configuration['base'], max_response_bytes=max_response_bytes)
            if 'delegate' in configuration:
                # 当前日线/资料动态入口完整保留；分钟接入不改Snapshot基准或每日任务配置身份。
                require(type(configuration['delegate']) is dict
                        and configuration['delegate'].get('mode') == 'source-market-current')
                self.delegate = create_native_source_market(configuration['delegate'], max_response_bytes=max_response_bytes)
        except BaseException:
            self.close()
            raise

    def _covering_window(self, query):
        """沿同一交易时段定位末日整日窗口，仅在其能完整回答查询时使用。"""
        security = query['exchange'] + '.' + query['code']
        try:
            sections = self.base.minute_session_sections(security)
        except (OSError, ValueError, TypeError, KeyError):
            return None  # 固定时段提示暂不可用时保留原查找。
        if not sections:
            return None
        day, tail = divmod(query['to'], 10000)
        first_hour, first_minute = divmod(sections[0][0] + 1, 60)
        last_hour, last_minute = divmod(sections[-1][1], 60)
        first = day * 10000 + first_hour * 100 + first_minute
        last = day * 10000 + last_hour * 100 + last_minute
        if not first <= query['to'] <= last:
            return None
        if query['from'] < first:
            tail_hour, tail_minute = divmod(tail, 100)
            cutoff = tail_hour * 60 + tail_minute
            count = sum(max(0, min(cutoff, end) - start) for start, end in sections)
            if count < query['limit']:
                return None  # 请求的更早部分仍可能提供所需数据。
        return dict(query, **{'from': first, 'to': last})

    def call(self, request):
        require(threading.get_ident() == self.owner and not self.closed)
        request = validate_request(decode(canonical(request)))
        if request['action'] != 'history.source-query':
            return (self.delegate if self.delegate is not None else self.base).call(request)
        c = self.producer['preparation']
        deadline = self.clock() + c['timeout_seconds']
        def failure(code, reason):
            return dict(api_version=API_VERSION, status=dict(code=code, reason=reason), data={})
        try:
            original, native_batches = self.base.source_batches(request)
            if self.clock() >= deadline:
                raise SourcePending('native base returned after deadline')
            if self.repository.root.exists():
                marker = read_fixed(self.repository.root / 'configuration.json', maximum=c['max_bytes'])
                require(marker == canonical(self.producer))
            query = request['request']
            try:
                candidates, unused = self.repository.find(query, None, deadline=deadline,
                    byte_budget=[c['max_bytes']], clock=self.clock, covering_window=self._covering_window)
            except PreparedHistoryBudget:
                # 尚未验证恢复窗口时，已读原生归档仍可供查询，覆盖完整性由调用方核对。
                data = select_sources(native_batches, query)
                if data is None:
                    original = failure('Unavailable', '分钟恢复收据读取额度已用完，原生归档无可选分钟')
                else:
                    data['observation'] = dict(schema='qmt.source-selection-observation.v1', state='Partial',
                        source_window=None, source_rows=0, requested_limit=query['limit'],
                        selected_rows=len(data['bars']), preparation_state='Budget', preparation_request_id=None,
                        reason='分钟恢复收据读取额度已用完，返回已核验的原生归档分钟')
            else:
                prepared = self.reader.batches(candidates, request, deadline)
                data = select_sources(chain(prepared, native_batches), query,
                    preferred_ranges=recovery_preferences(candidates))
            if self.clock() >= deadline:
                raise SourcePending('native selection returned after deadline')
            if data is None:
                return original
            require(len(canonical(data)) <= self.maximum)
            return validate_response(dict(api_version=API_VERSION, status=dict(code='Ok', reason=''), data=data), request)
        except SourceSelectionConflict:
            return failure('Conflict', '已发布来源分钟存在不同原值，保留原件待核查')
        except SourcePending:
            return failure('Pending', '原生分钟读取尚待完成，请按原查询重读')
        except (OSError, ValueError, KeyError, TypeError):
            return failure('Unavailable', '分钟恢复收据、固定身份或原生读取未通过')

    @contextmanager
    def read_scope(self):
        """HTTP整批沿原动态读方的同一Snapshot域；分钟连接不拆开原批量版本边界。"""
        require(threading.get_ident() == self.owner and not self.closed)
        if self.delegate is not None:
            with self.delegate.read_scope():
                yield
        else:
            yield

    def close(self):
        require(threading.get_ident() == self.owner)
        if self.delegate is not None:
            self.delegate.close()
            self.delegate = None
        if self.reader is not None:
            self.reader.close()
            self.reader = None
        if self.base is not None:
            self.base.close()
            self.base = None
        self.closed = True
