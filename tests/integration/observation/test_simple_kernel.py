"""覆盖新观察内核的存储、迁移、并发故障和 HTTP 行为。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
import json
import sqlite3
import subprocess
import sys
from threading import Barrier, Event

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from guanheng_app.observation import simple_http
from guanheng_app.observation.contracts import API_PREFIX, UI_PREFIX, ObservationError
from guanheng_app.observation.routes import make_router, observation_error
from guanheng_app.observation.runtime import build_prepared_reader
from guanheng_app.observation.simple_config import ObservationConfig, load_config
from guanheng_app.observation.simple_store import SimpleStore
from guanheng_app.observation.task_runner import TaskRunner, TaskSpec
from guanheng_app.reading import BoundedReader
from guanheng_app.app import create_app
from guanheng_app.settings import ConsoleSettings


def test_store_atomic_write_and_state(tmp_path, monkeypatch):
    """原子替换失败时保留旧内容、修订和摘要。"""
    store = SimpleStore(tmp_path)
    store.write_dataset('a', [{'date': date(2026, 1, 1), 'value': 1}, {'date': date(2026, 1, 2), 'extra': '后列'}])
    old_version = store.catalog_version()
    original = store.read_table('a')
    store.set_state('note', 'ready')
    store.record_run('test', 'ok', 'start', 'finish', 1.0, ['a'])
    assert store.get_state('note') == 'ready'
    assert store.task_runs()[0]['dataset_ids'] == ['a']
    assert original.column_names == ['date', 'value', 'extra']

    def fail_replace(*_):
        """模拟目标文件持续被占用。"""
        raise PermissionError('occupied')

    monkeypatch.setattr('guanheng_app.observation.simple_store.os.replace', fail_replace)
    with pytest.raises(PermissionError):
        store.write_dataset('a', [{'date': date(2026, 1, 3), 'value': 2}])
    assert store.read_table('a').equals(original, check_metadata=True)
    assert store.catalog_version() == old_version
    assert not list((tmp_path / 'datasets').glob('*.tmp'))
    with closing(sqlite3.connect(store.database)) as db:
        assert db.execute('PRAGMA journal_mode').fetchone() == ('wal',)
        assert {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {
            'datasets', 'task_runs', 'kv_state'}
        assert db.execute('SELECT latest_date, row_count FROM datasets').fetchone() == ('2026-01-02', 2)


def test_migration_and_routes(tmp_path):
    """从旧当前指针迁移两张原始表，并从两个公开前缀读取结果。"""
    old, new = tmp_path / 'old', tmp_path / 'new'
    values = pa.table({'date': ['2026-01-01', '2026-01-02'], 'value': [10.25, 12.75]})
    calendar = pa.table({'date': ['2026-01-01'], 'is_open': [1]})
    bodies = {}
    for name, table in [('aa', values), ('bb', calendar)]:
        identity = name * 32
        path = old / 'objects' / 'sha256' / name / identity
        path.parent.mkdir(parents=True)
        pq.write_table(table, path)
        bodies[identity] = path.read_bytes()
    definition = dict(id='sample', board='test', label='示例', frequency='daily', definition_version='sample/1',
        primary_field='value', lines=[{'key': 'value'}], field_schema={'value': {}},
        coverage={'start': '2026-01-01', 'end': '2026-01-02', 'observations': 2})
    manifest = dict(schema_version='market-observation/1', published_at='2026-01-02T16:00:00+00:00',
        boards=[{'id': 'test', 'label': '示例'}], preferences={'default_board': 'test'},
        datasets={'sample': dict(partition='aa' * 32, definition=definition)},
        source_tables={'source.cn_official_calendar': 'bb' * 32},
        references={'test': {'data': 'data:image/png;base64,AAAA'}})
    with closing(sqlite3.connect(old / 'catalog.sqlite3')) as db, db:
        db.executescript('CREATE TABLE snapshots(version TEXT PRIMARY KEY, manifest BLOB);'
                         'CREATE TABLE current(id INTEGER PRIMARY KEY, version TEXT);')
        db.execute('INSERT INTO snapshots VALUES(?, ?)', ('current-version', json.dumps(manifest).encode()))
        db.execute('INSERT INTO current VALUES(1, ?)', ('current-version',))
    original_db = (old / 'catalog.sqlite3').read_bytes()
    migration = subprocess.run(
        [sys.executable, '-B', '-m', 'guanheng_app.observation.worker', '--migrate-from', str(old), '--to', str(new)],
        check=True, capture_output=True, text=True, timeout=20)
    assert json.loads(migration.stdout)['status'] == 'migrated'
    store = SimpleStore(new)
    assert (old / 'catalog.sqlite3').read_bytes() == original_db
    assert (new / 'datasets' / 'sample.parquet').read_bytes() == bodies['aa' * 32]
    assert (new / 'datasets' / 'source.cn_official_calendar.parquet').read_bytes() == bodies['bb' * 32]
    assert not (new / 'objects').exists()
    assert json.loads((new / 'catalog_meta.json').read_text(encoding='utf-8'))['datasets']['sample'] == {
        'definition': definition}
    assert store.read_table('sample').equals(values)
    with TestClient(create_app(ConsoleSettings(observation_root=str(new)))) as client:
        assert client.get(UI_PREFIX + '/catalog').json()['snapshot_id'] == store.catalog_version()

    app = FastAPI()
    app.add_exception_handler(ObservationError, observation_error)
    app.include_router(make_router())
    app.state.observation_owner = build_prepared_reader(new)
    app.state.reader = BoundedReader()
    app.state.reader.start()
    try:
        with TestClient(app, base_url='http://localhost', client=('127.0.0.1', 12345)) as client:
            for prefix in (UI_PREFIX, API_PREFIX):
                catalog = client.get(prefix + '/catalog').json()
                version = catalog['snapshot_id']
                assert version == store.catalog_version()
                assert catalog['boards'] == manifest['boards']
                query = dict(metric_id='sample', snapshot_id=version, limit=1)
                page = client.get(prefix + '/series', params=query).json()
                assert page['rows'] == [{'date': '2026-01-01', 'value': 10.25}]
                following = client.get(prefix + '/series', params=dict(query, cursor=page['next_cursor'])).json()
                assert following['rows'] == [{'date': '2026-01-02', 'value': 12.75}]
                assert client.get(prefix + '/series', params=dict(query, cursor=page['next_cursor'], fields='value')).status_code == 422
                assert client.get(prefix + '/series', params=dict(query, snapshot_id='stale')).status_code == 409
                export = client.get(prefix + '/exports', params=dict(query, format='csv'))
                assert export.headers['x-observation-snapshot'] == version
                assert export.content.decode('utf-8-sig').splitlines() == ['date,value', '2026-01-01,10.25', '2026-01-02,12.75']
                assert client.get(prefix + '/history/sample').json()['points'][-1]['value'] == 12.75
                assert client.get(prefix + '/definitions/sample').json()['definition'] == definition
                assert client.get(prefix + '/quality/sample').json()['frequency'] == 'daily'
                assert client.get(prefix + '/reference/sample').json()['image'] == manifest['references']['test']['data']
                assert client.get(prefix + '/updates').json()['data_repair_available'] is False
                response = client.post(prefix + '/data-repair', headers={'origin': 'http://localhost', 'sec-fetch-site': 'same-origin'})
                assert response.status_code == 503
            spec = TaskSpec('sample', '示例', ('sample',), 60, 5, lambda: {'sample': values})
            runner = TaskRunner(store, ObservationConfig(new), [spec])
            app.state.observation_owner.task_runner = runner
            try:
                response = client.post(UI_PREFIX + '/data-repair', headers={'origin': 'http://localhost', 'sec-fetch-site': 'same-origin'})
                assert response.status_code == 202
                assert response.json()['items'][0]['source_id'] == 'sample'
            finally:
                runner.close()
            updates = client.get(UI_PREFIX + '/updates').json()
            assert updates['data_repair']['state'] == 'complete'
            assert updates['runs'][0]['task_status'] == 'ok'
            assert updates['runs'][0]['execution_mode'] == 'scheduled'
            assert updates['runs'][0]['completed_at'] == updates['runs'][0]['finished_at']
    finally:
        assert app.state.reader.close(5)


def test_dataset_update_isolated_from_other_queries(tmp_path, monkeypatch):
    """在 B 的真实读请求中发布 A，再验证 B 的分页只受 B 自己的版本约束。"""
    store = SimpleStore(tmp_path)
    published = '2026-01-01T00:00:00+00:00'
    definition = dict(board='test', label='示例', frequency='daily', definition_version='1',
        primary_field='value', lines=[{'key': 'value'}], field_schema={'value': {}},
        coverage={'start': '2026-01-01', 'end': '2026-01-02', 'observations': 2})
    store.write_catalog_meta(dict(published_at=published, boards=[{'id': 'test'}], preferences={},
        datasets={key: {'definition': dict(definition, id=key)} for key in ('a', 'b')}))
    app = create_app(ConsoleSettings(observation_root=str(tmp_path)))
    rows = [{'date': '2026-01-01', 'value': 1}, {'date': '2026-01-02', 'value': 2}]
    with TestClient(app) as client:
        path = UI_PREFIX
        empty = client.get(path + '/catalog').json()
        assert empty['published_at'] == published
        store.write_dataset('a', rows)
        store.write_dataset('b', rows)
        catalog = client.get(path + '/catalog').json()
        snapshot = catalog['snapshot_id']
        versions = {item['id']: item['dataset_version'] for item in catalog['datasets']}
        reader_store = app.state.observation_owner.store
        read_table = reader_store.read_table

        def publish_a_during_read(dataset_id, *, updated_at=None):
            """模拟全局复核前另一个任务已经提交。"""
            table = read_table(dataset_id, updated_at=updated_at)
            store.write_dataset('a', rows[1:])
            return table

        query = dict(metric_id='b', snapshot_id=snapshot, limit=1)
        with monkeypatch.context() as scoped:
            scoped.setattr(reader_store, 'read_table', publish_a_during_read)
            first = client.get(path + '/series', params=query)
        assert first.status_code == 200
        assert snapshot == empty['snapshot_id'] == store.catalog_version()
        assert first.json()['dataset_version'] == versions['b']
        next_page = dict(query, cursor=first.json()['next_cursor'])
        following = client.get(path + '/series', params=next_page)
        assert following.status_code == 200
        assert following.json()['rows'] == [rows[1]]
        for endpoint in ('definitions/b', 'history/b', 'exports'):
            params = query if endpoint == 'exports' else {'snapshot_id': snapshot}
            assert client.get(path + '/' + endpoint, params=params).status_code == 200
        refreshed = client.get(path + '/catalog').json()
        current_versions = {item['id']: item['dataset_version'] for item in refreshed['datasets']}
        assert current_versions['a'] != versions['a']
        assert refreshed['published_at'] == max(current_versions.values())

        store.write_dataset('b', rows[1:])
        for params in (dict(query, dataset_version=versions['b']), next_page):
            stale = client.get(path + '/series', params=params)
            assert stale.status_code == 409
            assert stale.json()['code'] == 'version_mismatch'
        assert client.get(path + '/series', params=query).status_code == 200


def test_refresh_owner_serializes_same_root(tmp_path):
    """同根刷新互斥，读侧和其他配置根仍可继续。"""
    store = SimpleStore(tmp_path)
    store.write_dataset('a', [{'date': '2026-12-01'}])
    contender = SimpleStore(tmp_path)
    separate = SimpleStore(tmp_path / 'other')
    with store.refresh_owner(), separate.refresh_owner():
        assert contender.read_table('a').num_rows == 1
        with pytest.raises(ObservationError) as error:
            with contender.refresh_owner():
                pytest.fail('重复刷新取得了同一数据根')
        assert error.value.code == 'observation_refresh_active'
    with contender.refresh_owner():
        assert contender.read_table('a').num_rows == 1


def test_task_runner_service_stop_cancels_waiting_tasks(tmp_path):
    """服务停派后，等待中的来源不会开始抓取或写盘。"""
    store = SimpleStore(tmp_path)
    release = Event()
    started = Event()

    def first():
        """模拟已经占用唯一线程的采集。"""
        started.set()
        assert release.wait(10)
        return {'a': [{'date': '2026-12-01', 'value': 1}]}

    runner = TaskRunner(store, ObservationConfig(tmp_path, max_workers=1), [
        TaskSpec('first', '运行中', ('a',), 60, 15, first),
        TaskSpec('second', '排队中', ('b',), 60, 15, lambda: {'b': [{'date': '2026-12-01', 'value': 2}]}),
    ])
    with ThreadPoolExecutor() as executor:
        runner.trigger_repair()
        receipt = runner.active['second'][1]
        stop_started = Event()
        receipt.add_done_callback(lambda _: stop_started.set())
        closing_runner = executor.submit(runner.close, cancel_pending=True)
        try:
            assert started.wait(5)
            assert stop_started.wait(5)
            assert receipt.cancelled()
        finally:
            release.set()
            closing_runner.result(timeout=5)
    assert [run['task_id'] for run in store.task_runs()] == ['first']
    assert not (tmp_path / 'datasets' / 'b.parquet').exists()


def test_task_runner_concurrent_and_isolates_errors(tmp_path):
    """三任务必须同时抵达屏障；两个失败场景保留既有数据。"""
    path = tmp_path / 'observation.json'
    path.write_text(json.dumps({'data_root': 'results', 'max_workers': 3,
        'tasks': {'slow': {'timeout_sec': 0.5}, 'unused': {'enabled': False}}}), encoding='utf-8')
    config = load_config(path)
    assert config.data_root == tmp_path / 'results'
    store = SimpleStore(config.data_root)
    old = [{'date': '2026-01-01', 'value': 3}]
    store.write_dataset('b', old)
    store.write_dataset('c', old)
    barrier = Barrier(3, timeout=12)
    release = Event()
    slow_finished = Event()

    def good():
        """等待其他线程启动，再返回成功行。"""
        barrier.wait()
        return {'a': [{'date': '2026-01-02', 'value': 7}]}

    def fail():
        """模拟源解析失败。"""
        barrier.wait()
        raise RuntimeError('source parser')

    def slow():
        """等待已超时回执出现后才返回，检查迟到数据被丢弃。"""
        barrier.wait()
        release.wait()
        slow_finished.set()
        return {'c': [{'date': '2026-01-02', 'value': 99}]}

    tasks = [TaskSpec('good', '正常', ('a',), 60, 20, good),
             TaskSpec('fail', '解析异常', ('b',), 60, 20, fail),
             TaskSpec('slow', '采集超时', ('c',), 60, 5, slow),
             TaskSpec('unused', '停用', ('d',), 60, 5, pytest.fail)]
    runner = TaskRunner(store, config, tasks)
    try:
        with ThreadPoolExecutor(max_workers=1) as caller:
            batch = caller.submit(runner.run_all)
            try:
                receipts = batch.result(timeout=20)
                assert not slow_finished.is_set()
                assert {r['task_id']: r['status'] for r in receipts} == {'good': 'ok', 'fail': 'error', 'slow': 'timeout'}
                assert store.read_table('a').to_pylist()[0]['value'] == 7
                assert store.read_table('b').to_pylist() == old
            finally:
                release.set()
        assert {r['task_id']: r['status'] for r in runner.list_status()} == {'good': 'ok', 'fail': 'error', 'slow': 'timeout'}
    finally:
        release.set()
        runner.close()
    assert store.read_table('c').to_pylist() == old
    assert len(runner.list_status()) == 3


def test_http_client_retries_timeout(monkeypatch):
    """让 transport 报出读取超时，再经服务端错误恢复。"""
    calls, delays = [], []
    monkeypatch.setattr(simple_http, 'sleep', delays.append)

    def handle(request):
        """核对连接与读取使用同一配置，并模拟不同阶段的响应。"""
        calls.append(request)
        assert request.extensions['timeout']['connect'] == 0.25
        assert request.extensions['timeout']['read'] == 0.25
        assert request.headers['user-agent'] == 'observer-test'
        assert request.headers['x-source'] == 'example'
        if request.url.path == '/timeout' or len(calls) == 1:
            raise httpx.ReadTimeout('slow source', request=request)
        if len(calls) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={'value': 42})

    with simple_http.SimpleHttpClient(0.25, headers={'x-source': 'example'}, user_agent='observer-test',
                                      transport=httpx.MockTransport(handle)) as client:
        assert client.get_json('https://example.test/data') == {'value': 42}
        assert client.get_text('https://example.test/data') == '{"value":42}'
        assert client.get_bytes('https://example.test/data') == b'{"value":42}'
        with pytest.raises(httpx.ReadTimeout):
            client.get_bytes('https://example.test/timeout')
    assert delays == [0.25, 0.5, 0.25, 0.5]
    assert len(calls) == 8


def test_migration_prefers_datasets_extracts_refs_and_reads_heartbeat(tmp_path):
    """迁移重名时数据集优先于来源表、参考图拆到文件、且更新界面读取守护心跳与主指标末期。"""
    from guanheng_app.observation.simple_store import SimpleObservationReader, migrate_legacy_root, utc_now

    old, new = tmp_path / 'old', tmp_path / 'new'
    dataset_tbl = pa.table({'date': ['2026-12-02', '2026-12-03'], 'equal_pb': [3.71, 3.73]})
    stale_src_tbl = pa.table({'date': ['2026-10-29'], 'equal_pb': [3.79]})
    for tag, tbl in [('aa', dataset_tbl), ('bb', stale_src_tbl)]:
        oid = tag * 32
        p = old / 'objects' / 'sha256' / tag / oid
        p.parent.mkdir(parents=True)
        pq.write_table(tbl, p)
    ref_oid = 'cc' * 32
    ref_path = old / 'objects' / 'sha256' / 'cc' / ref_oid
    ref_path.parent.mkdir(parents=True)
    ref_bytes = b'\x89PNG\r\n\x1a\nFAKEPNG'
    ref_path.write_bytes(ref_bytes)

    definition = dict(
        id='pb_shsz_daily', board='pb', label='沪深等权PB', frequency='daily', definition_version='pb/1',
        primary_field='equal_pb', lines=[{'key': 'equal_pb'}], field_schema={'equal_pb': {}},
        coverage={'start': '2026-12-02', 'end': '2026-12-02', 'observations': 1},
        primary_coverage={'start': '2026-12-02', 'end': '2026-11-27', 'observations': 1},
    )
    manifest = dict(
        schema_version='market-observation/1', published_at='2026-12-03T16:00:00+00:00',
        boards=[{'id': 'pb', 'label': '等权 PB'}], preferences={'default_board': 'pb'},
        datasets={'pb_shsz_daily': dict(partition='aa' * 32, definition=definition)},
        source_tables={'pb_shsz_daily': 'bb' * 32},
        references={'pb': {'object_sha256': ref_oid, 'media_type': 'image/png'}},
        comparison={'profiles': {'pb': {'reference': 'pb'}}},
    )
    with closing(sqlite3.connect(old / 'catalog.sqlite3')) as db, db:
        db.executescript('CREATE TABLE snapshots(version TEXT PRIMARY KEY, manifest BLOB);'
                         'CREATE TABLE current(id INTEGER PRIMARY KEY, version TEXT);')
        db.execute('INSERT INTO snapshots VALUES(?, ?)', ('v1', json.dumps(manifest).encode()))
        db.execute('INSERT INTO current VALUES(1, ?)', ('v1',))

    migrate_legacy_root(old, new)
    meta = json.loads((new / 'catalog_meta.json').read_text(encoding='utf-8'))
    assert meta['references']['pb'] == 'references/pb.png'
    assert (new / 'references' / 'pb.png').read_bytes() == ref_bytes

    reader_store = SimpleStore(new, read_only=True)
    reader = SimpleObservationReader(reader_store)
    assert reader_store.read_table('pb_shsz_daily').num_rows == 2
    assert reader.reference('pb_shsz_daily')['image'].startswith('data:image/png;base64,')

    series = reader.series(reader._calculation_query(definition, __import__(
        'guanheng_app.observation.contracts', fromlist=['SeriesQuery']).SeriesQuery(metric_id='pb_shsz_daily')))
    assert series['definition']['primary_coverage'] == {'start': '2026-12-02', 'end': '2026-12-03', 'observations': 2}

    writer = SimpleStore(new)
    writer.set_state('daemon_heartbeat', {'state': 'running', 'pid': 123, 'updated_at': utc_now()})
    upd = reader.updates()
    assert upd['scheduler']['enabled'] is True
    assert upd['scheduler']['state'] == 'running'
    writer.set_state('daemon_heartbeat', {'state': 'stopped', 'pid': 123, 'updated_at': utc_now()})
    assert reader.updates()['scheduler']['state'] == 'stopped'
