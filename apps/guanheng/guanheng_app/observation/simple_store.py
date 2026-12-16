"""以单数据集 Parquet 和 SQLite 保存观察结果、目录与任务状态。"""

import base64
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import errno
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import sqlite3
from threading import Lock
from time import monotonic, sleep
from uuid import uuid4

from .calculations import closed_day_cutoff, derive, quantile
from .calendars import cn_open_days
from .contracts import ObservationError, SCHEMA_VERSION, USAGE
from .pcr_daily import definition_view


def utc_now():
    """返回带 UTC 时区的状态时间。"""
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def _dump(value):
    """保存可供前端直接读取的 JSON。"""
    return json.dumps(value, ensure_ascii=False, default=str, allow_nan=False)


def _dataset_name(identity):
    """数据集 ID 是单个文件名，禁止通过它离开数据目录。"""
    if not re.fullmatch(r'[a-zA-Z0-9_.-]+', identity):
        raise ValueError('数据集 ID 含无效字符')
    return identity + '.parquet'


def _replace(candidate, target):
    """Windows 共享读句柄短时占用时稍后重试原子替换。"""
    for attempt in range(4):
        try:
            os.replace(candidate, target)
            return
        except PermissionError as error:
            if attempt == 3 or getattr(error, 'winerror', None) not in (5, 32, 33):
                raise
            sleep(0.025 * 2 ** attempt)


class SimpleStore:
    """文件保存数据，SQLite 保存最近状态和单调目录修订号。"""

    def __init__(self, root, *, read_only=False):
        """刷新器初始化数据库，Web 只打开已发布的结果。"""
        self.root = Path(root)
        self.directory = self.root / 'datasets'
        self.database = self.root / 'state.sqlite3'
        self.metadata = self.root / 'catalog_meta.json'
        self._read_only = read_only
        self._writer = Lock()
        self._meta_lock = Lock()
        self._meta_cache = None
        if read_only:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript("""
                CREATE TABLE IF NOT EXISTS datasets(
                    dataset_id TEXT PRIMARY KEY, latest_date TEXT, row_count INTEGER,
                    updated_at TEXT, columns_json TEXT);
                CREATE TABLE IF NOT EXISTS task_runs(
                    task_id TEXT PRIMARY KEY, status TEXT, started_at TEXT, finished_at TEXT,
                    duration_sec REAL, dataset_ids_json TEXT, error_summary TEXT);
                CREATE TABLE IF NOT EXISTS kv_state(
                    key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
            """)

    @contextmanager
    def refresh_owner(self):
        """同一数据根只允许一个进程刷新，各来源在该进程内仍并行。"""
        with (self.root / '.refresh.lock').open('a+b') as stream:
            try:
                if os.name == 'nt':
                    import msvcrt

                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                raise ObservationError('observation_refresh_active', '该观察目录已有刷新进程', 409) from error
            yield

    @contextmanager
    def _connect(self):
        """每次调用独占连接，退出时提交或回滚并关闭。"""
        database = self.database
        if self._read_only:
            if not database.is_file():
                raise ObservationError('catalog_unavailable', '观察目录尚未初始化，请先迁移或登记数据', 503)
            database = database.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(database, uri=self._read_only)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    @contextmanager
    def _write_transaction(self):
        """一个刷新宿主在进程内排队写入，SQLite 事务覆盖文件切换与提交。"""
        with self._writer, self._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            yield db

    def _state(self, db, key):
        """读取事务可见的状态项，缺失时返回空值。"""
        row = db.execute('SELECT value, updated_at FROM kv_state WHERE key=?', (key,)).fetchone()
        return (json.loads(row['value']), row['updated_at']) if row else (None, None)

    def _save_state(self, db, key, value, updated_at):
        """在调用方事务中覆盖一项小状态。"""
        db.execute('INSERT OR REPLACE INTO kv_state VALUES(?,?,?)', (key, _dump(value), updated_at))

    def get_state(self, key):
        """读取命名小状态。"""
        with self._connect() as db:
            return self._state(db, key)[0]

    def set_state(self, key, value):
        """写入命名小状态，供任务或调度状态使用。"""
        with self._write_transaction() as db:
            self._save_state(db, key, value, utc_now())

    def catalog_version(self):
        """返回当前目录的递增修订标识。"""
        return str(self.get_state('catalog_revision') or 0)

    def catalog_state(self):
        """取同一修订下的目录元数据和数据集状态。"""
        with self._connect() as db:
            db.execute('BEGIN')
            revision, updated = self._state(db, 'catalog_revision')
            states = {row['dataset_id']: dict(row) for row in db.execute('SELECT * FROM datasets')}
            metadata = self.read_catalog_meta()
            if metadata and metadata.get('revision', 0) > (revision or 0):
                raise ObservationError('version_mismatch', '目录正在更新，请重新读取', 409)
            return str(revision or 0), updated, metadata, states

    def read_catalog_meta(self):
        """读取页面登记资料，文件未变化时复用内存缓存。"""
        try:
            stat = self.metadata.stat()
        except FileNotFoundError:
            with self._meta_lock:
                self._meta_cache = None
            return None
        stamp = (stat.st_mtime_ns, stat.st_size)
        with self._meta_lock:
            if self._meta_cache is not None and self._meta_cache[0] == stamp:
                return self._meta_cache[1]
        try:
            data = json.loads(self.metadata.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        with self._meta_lock:
            self._meta_cache = (stamp, data)
        return data

    def write_catalog_meta(self, metadata, *, initialize=False):
        """独立原子更新目录，保留正在读取的旧文件。"""
        candidate = self.metadata.with_name(f'.{uuid4().hex}.tmp')
        try:
            with self._write_transaction() as db:
                revision, _ = self._state(db, 'catalog_revision')
                current = self.read_catalog_meta()
                file_revision = current.get('revision', 0) if current is not None else 0
                if initialize and current is not None:
                    # 文件替换后若进程先退出，将已发布的修订补登到 SQLite。
                    if file_revision > (revision or 0):
                        self._save_state(db, 'catalog_revision', file_revision, current.get('published_at') or utc_now())
                    return
                revision = max(revision or 0, file_revision) + 1
                candidate.write_text(_dump(dict(metadata, revision=revision)), encoding='utf-8')
                _replace(candidate, self.metadata)
                self._save_state(db, 'catalog_revision', revision, metadata.get('published_at') or utc_now())
        finally:
            candidate.unlink(missing_ok=True)

    def read_table(self, dataset_id, *, updated_at=None, columns=None):
        """读取完整 Parquet，固定版本查询可发现读取期间的替换。"""
        import pyarrow.parquet as pq

        with (self.directory / _dataset_name(dataset_id)).open('rb') as stream:
            table = pq.read_table(stream, columns=columns)
        written = (table.schema.metadata or {}).get(b'observation_updated_at')
        if updated_at and written is not None and written.decode() != updated_at:
            raise ObservationError('version_mismatch', '数据已更新，请重新读取目录', 409)
        return table

    def write_dataset(self, dataset_id, rows):
        """原子替换单个完整数据集。"""
        self.write_datasets({dataset_id: rows})

    def write_datasets(self, datasets):
        """先编码本任务的全部文件，再逐个发布，编码失败保留现有结果。"""
        import pyarrow as pa
        import pyarrow.parquet as pq

        candidates = {}
        try:
            for identity, rows in datasets.items():
                target = self.directory / _dataset_name(identity)
                candidate = target.with_name(f'.{uuid4().hex}.tmp')
                now = utc_now()
                if isinstance(rows, pa.Table):
                    table = rows
                else:
                    rows = list(rows)
                    fields = dict.fromkeys(key for row in rows for key in row)
                    table = pa.Table.from_pylist([{key: row.get(key) for key in fields} for row in rows])
                candidates[target] = (identity, candidate, now, table)
                pq.write_table(table.replace_schema_metadata({
                    **(table.schema.metadata or {}), b'observation_updated_at': now.encode()
                }), candidate)
            for target, (identity, candidate, now, table) in candidates.items():
                self._publish(identity, candidate, target, table, now)
        finally:
            for _, candidate, _, _ in candidates.values():
                candidate.unlink(missing_ok=True)

    def _publish(self, dataset_id, candidate, target, table, now):
        """以 SQLite 写事务排序本表的文件替换与状态更新。"""
        dates = table['date'].to_pylist() if 'date' in table.column_names else []
        latest = max((str(day) for day in dates if day is not None), default=None)
        with self._write_transaction() as db:
            db.execute('INSERT OR REPLACE INTO datasets VALUES(?,?,?,?,?)',
                       (dataset_id, latest, table.num_rows, now, _dump(table.column_names)))
            _replace(candidate, target)

    def record_run(self, task_id, status, started_at, finished_at, duration_sec, dataset_ids, error_summary=None):
        """保存单个任务的最近回执，失败任务不触碰数据集。"""
        with self._write_transaction() as db:
            db.execute('INSERT OR REPLACE INTO task_runs VALUES(?,?,?,?,?,?,?)',
                       (task_id, status, started_at, finished_at, duration_sec, _dump(dataset_ids), error_summary))

    def task_runs(self):
        """最新完成的任务排在前面。"""
        with self._connect() as db:
            return [dict(row, dataset_ids=json.loads(row['dataset_ids_json']))
                    for row in db.execute('SELECT * FROM task_runs ORDER BY finished_at DESC, task_id')]


def migrate_legacy_root(old_root, new_root):
    """只读当前旧目录并原样复制 Parquet，目标目录供新内核使用。"""
    import pyarrow.parquet as pq

    old_root, new_root = Path(old_root).resolve(), Path(new_root).resolve()
    if new_root == old_root or old_root in new_root.parents:
        raise ValueError('迁移目标须位于旧数据目录之外')
    uri = (old_root / 'catalog.sqlite3').as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        row = db.execute('SELECT s.manifest FROM current c JOIN snapshots s ON c.version=s.version WHERE c.id=1').fetchone()
    if row is None:
        raise ObservationError('not_initialized', '旧目录没有可迁移的当前发布', 503)
    manifest = json.loads(row[0])
    object_families = list((old_root / 'objects').glob('*'))

    def object_path(identity):
        """按旧目录的两级分片布局定位原件。"""
        if not identity.isalnum():
            raise ValueError('旧目录对象名无效')
        for family in object_families:
            path = family / identity[:2] / identity
            if path.is_file():
                return path
        raise FileNotFoundError(identity)

    store = SimpleStore(new_root)
    if store.metadata.exists():
        raise FileExistsError(store.metadata)
    datasets = manifest['datasets']
    partitions = dict(manifest.get('source_tables', {}))
    partitions.update({key: item['partition'] for key, item in datasets.items()})
    for identity, object_name in partitions.items():
        source = object_path(object_name)
        target = store.directory / _dataset_name(identity)
        candidate = target.with_name(f'.{uuid4().hex}.tmp')
        try:
            shutil.copyfile(source, candidate)
            store._publish(identity, candidate, target, pq.read_table(candidate), utc_now())
        finally:
            candidate.unlink(missing_ok=True)
    references = {}
    ref_dir = new_root / 'references'
    for key, item in manifest.get('references', {}).items():
        value = item.get('data')
        if not value:
            object_name = next((val for name, val in item.items() if name.startswith('object_')), None)
            if object_name:
                ref_dir.mkdir(parents=True, exist_ok=True)
                ext = mimetypes.guess_extension(item.get('media_type', '')) or '.bin'
                filename = re.sub(r'[^a-zA-Z0-9_.-]+', '_', key) + ext
                shutil.copyfile(object_path(object_name), ref_dir / filename)
                value = f'references/{filename}'
        if value:
            references[key] = value
    store.write_catalog_meta(dict(schema_version=manifest.get('schema_version', SCHEMA_VERSION),
        published_at=manifest['published_at'], boards=manifest['boards'], preferences=manifest['preferences'],
        datasets={key: dict(definition=item['definition']) for key, item in datasets.items()},
        source_tables=list(manifest.get('source_tables', {})), references=references,
        profiles=manifest.get('comparison', {}).get('profiles', {})))
    return store


class SimpleObservationReader:
    """以当前修订提供目录、时序和可选补齐入口。"""

    def __init__(self, store, task_runner=None):
        """持有存储和应用显式挂载的任务调度器。"""
        self.store = store
        self.task_runner = task_runner

    def _view(self, expected=None):
        """读取目录并检查客户端指定的修订。"""
        version, updated, metadata, states = self.store.catalog_state()
        if metadata is None:
            raise ObservationError('catalog_unavailable', '观察目录尚未初始化，请先迁移或登记数据', 503)
        if expected is not None and expected != version:
            raise ObservationError('version_mismatch', '目录已更新，请重新读取目录', 409)
        return version, updated, metadata, states

    def catalog(self, version=None):
        """提供前端看板、偏好和可用数据集摘要。"""
        from .contracts import ObservationField

        current, updated, meta, states = self._view(version)
        published_at = max((state['updated_at'] for state in states.values()),
                           default=meta.get('published_at') or updated or utc_now())
        datasets = []
        for identity, item in meta['datasets'].items():
            definition = self._definition(item, states.get(identity))
            fields = ('id', 'board', 'label', 'frequency', 'coverage', 'definition_version')
            summary = {key: definition[key] for key in fields}
            summary.update(dataset_version=states.get(identity, {}).get('updated_at', '0'),
                           source=definition.get('source', ''), quality=definition.get('quality', {}))
            if definition.get('default_preset') == 'all':
                summary['default_preset'] = 'all'
            datasets.append(summary)
        return dict(schema_version=meta.get('schema_version', SCHEMA_VERSION), snapshot_id=current,
                    published_at=published_at, boards=meta['boards'], preferences=meta['preferences'],
                    datasets=datasets, recent_events=self.recent_events(
                        meta, states, as_of=datetime.fromisoformat(published_at) if version is not None else None),
                    contract_schemas=dict(field=ObservationField.model_json_schema()),
                    usage=USAGE, execution_enabled=False)

    @lru_cache(maxsize=256)
    def _first_date(self, identity, updated_at):
        """首次展现已发布但缺少起点的旧目录时，从对应版本的日期列取真实起点。"""
        import pyarrow.compute as pc

        value = pc.min(self.store.read_table(identity, updated_at=updated_at, columns=['date'])['date']).as_py()
        return str(value) if value is not None else None

    def _definition(self, item, state):
        """复用展示口径，并按已发布数据更新覆盖末期与主指标末期。"""
        from copy import deepcopy

        definition = definition_view(deepcopy(item['definition']))
        coverage = definition.setdefault('coverage', {'start': None, 'end': None, 'observations': 0})
        if state and state['latest_date']:
            if not coverage.get('start'):
                coverage['start'] = self._first_date(definition['id'], state['updated_at'])
            coverage.update(end=state['latest_date'], observations=state['row_count'])
            if isinstance(definition.get('primary_coverage'), dict):
                definition['primary_coverage'].update(end=state['latest_date'], observations=state['row_count'])
        return definition

    def definition(self, metric, version=None):
        """取得指标定义和本次读取对应的数据版本。"""
        current, _, meta, states = self._view(version)
        item = meta['datasets'].get(metric)
        if item is None:
            raise ObservationError('unknown_metric', '观察口径未登记', 404)
        state = states.get(metric)
        dataset_version = state['updated_at'] if state else '0'
        return current, self._definition(item, state), dict(dataset_id=metric, dataset_version=dataset_version)

    def derived(self, item, definition, query, deadline=None):
        """使用完整历史计算衍生值和通道，分页不改变计算样本。"""
        def check():
            """通过读请求截止时间结束长计算。"""
            if deadline is not None and monotonic() >= deadline:
                raise ObservationError('observation_timeout', '观察计算超时，请重新读取', 503)

        if item['dataset_version'] == '0':
            return []
        table = self.store.read_table(item['dataset_id'], updated_at=item['dataset_version'])
        rows = table.to_pylist()
        for row in rows:
            if isinstance(row.get('date'), date):
                row['date'] = row['date'].isoformat()
        return derive(rows, definition, self._calculation_query(definition, query), check=check)

    @staticmethod
    def _calculation_query(definition, query):
        """补齐旧看板支持的默认计算参数。"""
        defaults = dict(window=20, k=2, method='sma', pcr_type='oi')
        defaults.update(definition.get('calculation_defaults', {}))
        return query.model_copy(update={key: value for key, value in defaults.items() if getattr(query, key) is None})

    def _selection(self, query, deadline):
        """统一导出和分页的字段、口径与日期筛选。"""
        if query.as_of:
            raise ObservationError('historical_availability_unverified', '历史当时可得时点尚未认证', 422)
        version, definition, item = self.definition(query.metric_id, query.snapshot_id)
        query = self._calculation_query(definition, query)
        if query.dataset_version and query.dataset_version != item['dataset_version']:
            raise ObservationError('version_mismatch', '数据版本与目录不匹配', 409)
        fields = query.fields.split(',') if query.fields else None
        permitted = set(definition['field_schema']) | {'date', 'available_at'}
        if fields and (len(set(fields)) != len(fields) or set(fields) - permitted):
            raise ObservationError('invalid_fields', '字段未登记或重复', 422)
        if definition['board'] == 'pcr':
            for line in definition['lines']:
                if line['key'] in ('call_count', 'put_count'):
                    side = '认购' if line['key'] == 'call_count' else '认沽'
                    line['name'] = '盘后' + side + '持仓' if query.pcr_type == 'oi' else '当日' + side + '累计成交'
        if definition.get('parameters'):
            definition['calculation'] = dict(window=query.window, k=query.k, method=query.method,
                pcr_type=query.pcr_type, include_current=True, population_ddof=0,
                warmup='使用完整已归档历史预热后选择日期；显式空值重置状态')
            center = f'{query.window}个有效观察算术均值' if query.method == 'sma' else f'EMA{query.window}'
            sigma = 'EMA二阶矩标准差' if query.method == 'ema_moments' else '同窗口总体标准差'
            for line in definition['lines']:
                key = line['key'].removeprefix('reference_')
                if key in ('upper', 'middle', 'lower'):
                    suffix = f" {'+' if key == 'upper' else '−'} {query.k} × {sigma}" if key != 'middle' else ''
                    line['formula'] = ('日终PCR；' if definition['board'] == 'pcr' else '') + center + suffix
        rows = self.derived(item, definition, query, deadline)
        if isinstance(definition.get('primary_coverage'), dict) and definition.get('primary_field'):
            primary_field = definition['primary_field']
            valid = [row['date'] for row in rows if row.get(primary_field) is not None]
            if valid:
                definition['primary_coverage'] = dict(start=valid[0], end=valid[-1], observations=len(valid))
        if definition.get('quantile_policy'):
            field = definition['quantile_policy']['field']
            sample = [row.get(field) for row in rows if not query.end or row['date'] <= str(query.end)]
            definition['reference_levels'] = [dict(level, value=quantile(sample, level['probability']))
                                              for level in definition.get('reference_levels', [])]
            definition['quantile_sample'] = dict(count=sum(value is not None for value in sample),
                cutoff=str(query.end) if query.end else definition['coverage']['end'])
        rows = [row for row in rows if (not query.start or row['date'] >= str(query.start))
                and (not query.end or row['date'] <= str(query.end))]
        if definition.get('axis_type') == 'tenor' and rows:
            latest = max(row['date'] for row in rows)
            rows = [row for row in rows if row['date'] == latest]
        if fields:
            rows = [{key: row[key] for key in ('date', *fields) if key in row} for row in rows]
        return version, definition, item['dataset_version'], rows

    def series(self, query, deadline=None):
        """以 JSON 加 base64 游标分页，游标与当前查询及数据修订绑定。"""
        version, definition, dataset_version, rows = self._selection(query, deadline)
        identity = query.model_dump(mode='json', exclude={'cursor', 'limit', 'snapshot_id', 'dataset_version'})
        offset = 0
        if query.cursor:
            try:
                (cursor_version, cursor_identity), offset = json.loads(
                    base64.b64decode(query.cursor, altchars=b'-_', validate=True))
                if not isinstance(cursor_version, str) or cursor_identity != identity or type(offset) is not int or offset < 0:
                    raise ValueError('游标与查询不一致')
            except (ValueError, TypeError) as error:
                raise ObservationError('invalid_cursor', '游标与查询或固定版本不匹配', 422) from error
            if cursor_version != dataset_version:
                raise ObservationError('version_mismatch', '数据已更新，请从第一页重新读取', 409)
            if offset > len(rows):
                raise ObservationError('invalid_cursor', '游标位置超出数据范围', 422)
        end = offset + query.limit
        cursor = base64.urlsafe_b64encode(_dump([[dataset_version, identity], end]).encode()).decode() if end < len(rows) else None
        coverage = definition['coverage']
        return dict(metric_id=query.metric_id, snapshot_id=version, dataset_version=dataset_version,
                    definition=definition, rows=rows[offset:end], next_cursor=cursor, total=len(rows),
                    coverage=dict(loaded_start=coverage['start'], loaded_end=coverage['end'],
                                  requested_start=str(query.start) if query.start else None,
                                  requested_end=str(query.end) if query.end else None, actual_dates=len(rows),
                                  missing_dates=definition.get('history_audit', {}).get('missing_dates', [])), usage=USAGE)

    def all_rows(self, query, deadline=None):
        """一次计算后迭代完整筛选结果，避免逐页重算历史。"""
        _, _, _, rows = self._selection(query, deadline)
        yield from rows

    def recent_events(self, metadata, states=None, *, as_of=None):
        """按实际发布的开闭市记录或内置日历选择最近五个已收盘交易日。"""
        try:
            calendar = self.store.read_table('source.cn_official_calendar').to_pylist()
        except FileNotFoundError:
            calendar = []
        cutoff = closed_day_cutoff(as_of or datetime.now(timezone.utc))
        first = (date.fromisoformat(cutoff) - timedelta(days=28)).isoformat()
        days = set(cn_open_days(calendar, first, cutoff)[-5:])
        complete = bool(calendar) and max(str(row['date']) for row in calendar) >= cutoff and len(days) == 5
        result = {}
        for identity, item in metadata['datasets'].items():
            definition = item['definition']
            config = definition.get('event_markers')
            if not isinstance(config, dict):
                continue
            labels = {event['code']: event['label'] for event in config['values']}
            status = result.setdefault(definition['board'], dict(state='complete', events=[]))
            known = set()
            if days and (states is None or identity in states):
                try:
                    updated = states[identity]['updated_at'] if states is not None else None
                    event_rows = self.store.read_table(identity, updated_at=updated).to_pylist()
                except (OSError, ValueError, ObservationError):
                    event_rows = []
                for row in event_rows:
                    day, code = str(row['date']), row.get(config['field'])
                    if day in days and code is not None:
                        known.add(day)
                        if code in labels:
                            status['events'].append(dict(date=day, label=labels[code]))
            if not complete or known != days:
                status['state'] = 'incomplete'
        for status in result.values():
            status['events'].sort(key=lambda event: (event['date'], event['label']), reverse=True)
        return result

    def reference(self, metric, version=None):
        """读取页面对照参考，支持数据 URL 和根目录内的相对文件。"""
        current, definition, _ = self.definition(metric, version)
        _, _, meta, _ = self._view(current)
        board = definition['board']
        profile = meta.get('profiles', {}).get(board, {})
        image = meta.get('references', {}).get(profile.get('reference', board))
        if image and not image.startswith('data:'):
            root = self.store.root.resolve()
            relative = Path(image)
            path = (root / relative).resolve()
            if relative.is_absolute() or root not in path.parents:
                raise ObservationError('invalid_reference', '观察参考路径无效', 503)
            media = mimetypes.guess_type(path)[0] or 'application/octet-stream'
            image = f'data:{media};base64,' + base64.b64encode(path.read_bytes()).decode()
        return dict(snapshot_id=current, review=definition.get('reference_review'), image=image, profile=profile, usage=USAGE)

    def updates(self):
        """为前端提供每项任务最近状态、跨进程守护心跳与补齐进度。"""
        runner = self.task_runner
        available = bool(runner and runner.available)
        in_proc = available and runner.daemon_running.is_set()
        heartbeat = self.store.get_state('daemon_heartbeat')
        last_hb = heartbeat.get('updated_at') if isinstance(heartbeat, dict) else None
        hb_state = heartbeat.get('state') if isinstance(heartbeat, dict) else None
        fresh = False
        if hb_state == 'running' and last_hb:
            try:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(last_hb)).total_seconds()
                fresh = age <= 180
            except ValueError:
                fresh = False
        scheduled = in_proc or fresh
        if scheduled:
            scheduler = dict(enabled=True, state='running', last_heartbeat=last_hb or utc_now())
        elif hb_state == 'stopped':
            scheduler = dict(enabled=False, state='stopped', last_heartbeat=last_hb)
        elif last_hb:
            scheduler = dict(enabled=False, state='not_running_or_stale', last_heartbeat=last_hb)
        else:
            scheduler = dict(enabled=False, state='disabled', last_heartbeat=None)
        runs = []
        for run in self.store.task_runs():
            status = {'ok': 'success', 'error': 'failed', 'timeout': 'failed'}.get(run['status'], run['status'])
            source = dict(source_id=run['task_id'], status=status, error_code=run['error_summary'])
            runs.append(dict(run, task_status=run['status'], status=status, completed_at=run['finished_at'],
                             execution_mode='scheduled', sources=[source], error_code=run['error_summary']))
        return dict(runs=runs, scheduler=scheduler,
                    schedule=None, data_repair=runner.repair_status() if runner else None, data_repair_available=available,
                    process=dict(state='independent', label='由独立观察服务更新', reason='按任务记录最近一次执行'))

    def trigger_repair(self):
        """异步受理已挂载任务；缺少调度器时说明当前不可用。"""
        if not self.task_runner or not self.task_runner.available:
            raise ObservationError('data_repair_unavailable', '观察补齐任务尚未配置', 503)
        return self.task_runner.trigger_repair()
