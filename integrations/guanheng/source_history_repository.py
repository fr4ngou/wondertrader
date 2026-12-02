"""原准备窗口的只读路由；按证券分目录，价格与成功证明仍在原Importer根。"""
import hashlib
from itertools import chain
import os
import stat
from pathlib import Path
import re
import time

from guanheng_qmt_shm_agent.protocol import canonical, decode
from .market_generation import read_fixed
from .quote_collection_service import _inspect
from .source_history_transport import SourcePending, require
from ..guanheng_market_client import API_VERSION, validate_request


class PreparedHistoryBudget(ValueError):
    """原窗口注册扫描的显式字节预算耗尽，已有源请求和成功根保持。"""


class PreparedHistoryRepository:
    """写入沿原SourcePreparingMarket单owner；读方不取写锁、不提交来源请求。"""
    def __init__(self, root, identity, schema, maximum, *, partitioned=False):
        self.root = Path(root)  # 原持久准备workspace，包含原窗口收据和Importer根。
        self.identity = identity  # 原完整生产配置SHA，防止混用另一准备实例。
        self.schema = schema  # 原窗口收据版本，私有格式迁移使用全新配置根。
        self.maximum = maximum  # 同一owner的窗口数预算，源于显式运行配置。
        self.partitioned = partitioned  # 显式分证券布局；旧平目录保留原合同。

    def directory(self, query):
        selected = {key: query[key] for key in ('exchange', 'code', 'from', 'to')}
        key = hashlib.sha256(canonical(selected)).hexdigest()
        parent = self.root / (query['exchange'] + '.' + query['code']) if self.partitioned else self.root
        return key, parent / key

    def directories(self, query=None, *, on_unavailable=None):
        if not self.root.exists():
            return
        _inspect(self.root, True)
        if self.partitioned and query is not None:
            parent = self.root / (query['exchange'] + '.' + query['code'])
            if not parent.exists():
                return
            _inspect(parent, True)
            parents = (parent,)
        elif self.partitioned:
            parents = self._child_directories(self.root, r'(SSE|SZSE)\.[0-9]{6}', on_unavailable)
        else:
            parents = (self.root,)
        count = 0
        for parent in parents:
            for path in self._child_directories(parent, r'[0-9a-f]{64}', on_unavailable):
                count += 1
                require(count <= self.maximum)
                yield path

    def _child_directories(self, parent, pattern, on_unavailable):
        # scandir复用父目录枚举提供的文件属性，避免为每个窗口重复检查已核的同一祖先链。
        with os.scandir(parent) as entries:
            for entry in entries:
                if parent == self.root and entry.name in ('configuration.json', 'owner.lock'):
                    continue
                path = Path(entry.path)
                try:
                    info = entry.stat(follow_symlinks=False)
                    require(re.fullmatch(pattern, entry.name) is not None
                            and stat.S_ISDIR(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400)
                except (OSError, ValueError) as error:
                    if on_unavailable is None:
                        raise
                    on_unavailable(path, error)
                    continue
                yield path

    def count(self):
        return sum(1 for unused in self.directories())

    def find(self, query, preferred, *, deadline, byte_budget, clock=time.monotonic, covering_window=None,
             on_unavailable=None):
        """同次读取实际完整收据；只扫描本证券，不把窗口正文复制成第二份价格索引。"""
        initial_bytes = byte_budget[0]

        def read(path):
            try:
                return self._read_receipt(path, query, deadline, byte_budget, clock)
            except PreparedHistoryBudget as error:
                # 单条从来装不下的收据不能吃掉其余可读窗口的额度。
                if on_unavailable is None or (path / 'receipt.json').stat().st_size <= initial_bytes:
                    raise
                on_unavailable(path, error)
                return None
            except SourcePending:
                raise
            except (OSError, ValueError, KeyError, TypeError) as error:
                if on_unavailable is None:
                    raise
                on_unavailable(path, error)
                return None

        exact_key, exact_path = self.directory(query)
        exact = read(exact_path)
        if exact is not None and exact['published'] is not None and exact['published'].get('reconciled_day') is not None:
            # 同一完整日只有一个窗口身份。已发布整日时，往日回执不参与本次选择。
            return [(exact_key, exact)], {exact_key: exact} if exact_key == preferred else {}
        checked = {exact_path: exact}
        if covering_window is not None and self.partitioned and exact_path.parent.is_dir():
            covering = covering_window(query)
            if covering is not None:
                key, path = self.directory(covering)
                if path != exact_path:
                    state = read(path)
                    if state is not None and state['published'] and state['published'].get('reconciled_day') is not None:
                        return [(key, state)], {key: state} if key == preferred else {}
                    checked[path] = state
        candidates, states = [], {}
        other_paths = (path for path in self.directories(query, on_unavailable=on_unavailable)
                       if path not in checked)
        # 已核验的本次窗口先交付。旧回执消耗剩余额度时，已取得的分钟仍可读。
        for path in chain(checked, other_paths):
            try:
                state = checked[path] if path in checked else read(path)
            except (PreparedHistoryBudget, SourcePending) as error:
                if on_unavailable is None:
                    raise
                on_unavailable(path, error)
                break  # 保留已经核到的健康窗口。
            if state is None:
                continue
            selected = state['query']
            key = path.name
            if key == preferred:
                states[key] = state
            if (selected['exchange'] != query['exchange'] or selected['code'] != query['code']
                    or selected['to'] < query['from'] or selected['from'] > query['to']):
                continue
            if state['published'] is not None or state.get('local_partials'):
                candidates.append((key, state))
        return sorted(candidates, key=lambda pair: (pair[0] != preferred, pair[0])), states

    def read_window(self, window, *, deadline, byte_budget, clock=time.monotonic):
        """重读本轮写入者唯一可能推进的窗口，复用原收据校验和同一字节预算。"""
        unused, path = self.directory(window)
        return self._read_receipt(path, window, deadline, byte_budget, clock)

    def _read_receipt(self, path, query, deadline, byte_budget, clock):
        receipt = path / 'receipt.json'
        if not receipt.exists():
            return None
        if clock() >= deadline:
            raise SourcePending('source registry deadline')
        _inspect(receipt)
        if receipt.stat().st_size > byte_budget[0]:
            raise PreparedHistoryBudget('source registry bytes')
        raw = read_fixed(receipt, maximum=byte_budget[0])
        byte_budget[0] -= len(raw)
        state = decode(raw)
        require(state['schema'] == self.schema and state['configuration_sha256'] == self.identity)
        selected = state['query']
        require(set(selected) == {'exchange', 'code', 'from', 'to'})
        validate_request(dict(api_version=API_VERSION, action='history.source-query',
                              request=dict(selected, limit=query['limit'])))
        key, expected = self.directory(selected)
        require(path == expected and key == path.name)
        published = state['published']
        require(published is None or (type(published) is dict
            and type(published.get('root')) is str and type(published.get('import_receipt_sha256')) is str
            and type(published.get('count')) is int and published['count'] > 0))
        return state


def recovery_preferences(candidates):
    """完整日选择仅来自原成功发布证明；默认差异冲突规则继续由原选择器处理。"""
    preferences = []
    for unused, state in candidates:
        value = (state['published'] or {}).get('reconciled_day')
        if value is not None:
            require(type(value) is dict and set(value) == {'from', 'to', 'dataset_version'}
                    and value['from'] == state['query']['from'] and value['to'] == state['query']['to']
                    and type(value['dataset_version']) is str and value['dataset_version'])
            preferences.append(value)
    return preferences


def local_history_candidates(candidates):
    """把本地已验片段交给同一个窗口Reader，逐片保持原来源收据。"""
    return [(key, dict(state, published=archive)) for key, state in candidates
            for archive in state.get('local_partials', ())]


class PreparedHistoryReader:
    """生产者及公开读方复用同一原生窗口读取；同时只拥有一个窗口Reader。"""

    def __init__(self, base_configuration, preparation, *, clock=time.monotonic):
        self.base_configuration = base_configuration  # 原生产者固定base；只取其原生文件Reader身份。
        self.preparation = preparation  # 原显式窗口与缓存预算，读方不增设业务限制。
        self.clock = clock  # 调用方同一个绝对截止所用时钟。
        self.overlay = None  # 原NativeSourceMarket拥有文件Reader和缓存。
        self.overlay_key = None  # 已打开窗口及其原成功导入身份。
        self.overlay_files = None  # 读缓存对应的成功收据、分钟文件和元数据指纹。

    @staticmethod
    def archive_files(published, symbol):
        root = Path(published['root'])
        code, suffix = symbol.split('.')
        exchange = 'SSE' if suffix == 'SH' else 'SZSE'
        bar = root / 'his' / 'min1' / exchange / (code + '.dsb')
        return tuple((info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
                     for path in (root / 'qmt-import.json', bar, bar.with_suffix('.dsb.metadata.json'))
                     for info in (path.stat(),))

    def select(self, key, published, symbol):
        from .source_market import NativeSourceMarket
        identity = (key, published['root'], published['import_receipt_sha256'])
        security = ('SSE.' if symbol.endswith('.SH') else 'SZSE.') + symbol[:6]
        files = self.archive_files(published, symbol)
        if identity == self.overlay_key and files == self.overlay_files:
            return
        self.close()
        require(published['count'] <= self.preparation['overlay_cache_bars'])
        config = dict(mode='source-store', store_root=published['root'],
                      import_receipt_sha256=published['import_receipt_sha256'],
                      native_reader=self.base_configuration['native_reader'],
                      max_bars=self.preparation['max_rows'],
                      max_cache_bars=self.preparation['overlay_cache_bars'], preload_symbols=[security])
        self.overlay = NativeSourceMarket(config)
        self.overlay_key = identity
        self.overlay_files = files

    def query(self, request, deadline):
        if self.clock() >= deadline:
            raise SourcePending('source readback deadline')
        result = self.overlay.call(request)
        if self.clock() >= deadline:
            raise SourcePending('source readback returned after deadline')
        return result

    def batches(self, candidates, request, deadline):
        query = request['request']
        symbol = query['code'] + ('.SH' if query['exchange'] == 'SSE' else '.SZ')
        for unused, state in candidates:
            if state['published'] is None:
                continue
            self.select(state['window_id'], state['published'], symbol)
            result = self.query(request, deadline)
            require(result['status']['code'] == 'Ok')
            yield result['data']

    def close(self):
        if self.overlay is not None:
            self.overlay.close()
            self.overlay = None
            self.overlay_key = None
            self.overlay_files = None
