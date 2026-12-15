"""坏的历史运行和暂时不可写的交易日不能中断增量归属发布。"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def expected(folder, identity):
    folder.mkdir(exist_ok=True)
    (folder / 'expected.json').write_text(json.dumps(dict(identity_digest=identity, run_id=folder.name)))


@pytest.fixture
def exporter(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / 'strategies'))
    import online_runtime

    old, current = 'a' * 32, 'b' * 32
    identity = 'd' * 64
    root = tmp_path / 'runs'
    root.mkdir()
    expected(root / current, identity)
    db = tmp_path / 'commands.sqlite'
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript('CREATE TABLE broker_links(day,symbol,broker,command); CREATE TABLE command_runs(command,run);')
        for key, run, day in [(1, old, b'20261209'), (2, current, b'20261209'), (3, current, b'20261210')]:
            command = str(key).encode()
            conn.execute('INSERT INTO command_runs VALUES(?,?)', (command, run.encode()))
            conn.execute('INSERT INTO broker_links VALUES(?,?,?,?)', (day, b'510300.SH', command, command))
    status = online_runtime.Heartbeat.__new__(online_runtime.Heartbeat)
    status.launch = SimpleNamespace(root=root, identity_digest=identity)
    status.db, status.cursor, status.update = db, 0, Mock()
    return SimpleNamespace(old=root / old, current=root / current, status=status, module=online_runtime, identity=identity)


@pytest.mark.parametrize('bad', ['absent', 'missing', 'invalid', 'list', 'wrong_account', 'wrong_run'])
def test_broken_run_retried_without_blocking_other_runs_or_days(exporter, bad, monkeypatch):
    c = exporter
    if bad != 'absent':
        c.old.mkdir()
    if bad in ('invalid', 'list', 'wrong_account', 'wrong_run'):
        (c.old / 'expected.json').write_text({
            'invalid': '{', 'list': '[]', 'wrong_account': json.dumps(dict(run_id=c.old.name, identity_digest='e'*64)),
            'wrong_run': json.dumps(dict(run_id=c.current.name, identity_digest=c.identity)),
        }[bad])
    export = Mock(wraps=c.module.publish)
    monkeypatch.setattr(c.module, 'publish', export)
    c.status._publish()
    assert not (c.old / 'attribution').exists()
    for day, order in [('20261209', '2'), ('20261210', '3')]:
        data = json.loads((c.current / 'attribution' / (day + '.json')).read_bytes())
        assert data['run_id'] == c.current.name
        assert [row['broker_order_id'] for row in data['records']] == [order]
    export.reset_mock()
    expected(c.old, c.identity)
    c.status._publish()
    assert [call.args[-1] for call in export.call_args_list] == ['20261209']
    assert json.loads((c.old / 'attribution/20261209.json').read_bytes())['records'][0]['broker_order_id'] == '1'
    assert c.status.update.call_args.kwargs['attribution_sequence'] == 3
    export.reset_mock()
    c.status._publish()
    export.assert_not_called()


def test_transient_day_error_does_not_stop_next_day_or_skip_retry(exporter, monkeypatch):
    c = exporter
    expected(c.old, c.identity)
    publish = c.module.publish

    def unavailable(*args, **kwargs):
        if args[-1] == '20261209':
            raise sqlite3.OperationalError('busy')
        return publish(*args, **kwargs)

    monkeypatch.setattr(c.module, 'publish', unavailable)
    c.status._publish()
    assert (c.current / 'attribution/20261210.json').is_file()
    assert not (c.current / 'attribution/20261209.json').exists()
    monkeypatch.setattr(c.module, 'publish', publish)
    c.status._publish()
    assert (c.current / 'attribution/20261209.json').is_file()
    assert c.status.update.call_args.kwargs['attribution_sequence'] == 3


def test_new_link_on_pending_day_includes_new_run_and_retries_failed_run(exporter):
    c = exporter
    c.status._publish()
    assert c.status.update.call_args.kwargs == {'attribution_pending_days': 1}
    with closing(sqlite3.connect(c.status.db)) as conn, conn:
        conn.execute('INSERT INTO command_runs VALUES(?,?)', (b'new', c.current.name.encode()))
        conn.execute('INSERT INTO broker_links VALUES(?,?,?,?)', (b'20261209', b'510300.SH', b'4', b'new'))
    c.status._publish()
    data = json.loads((c.current / 'attribution/20261209.json').read_bytes())
    assert [row['broker_order_id'] for row in data['records']] == ['2', '4']
    assert not c.old.exists()
    expected(c.old, c.identity)
    c.status._publish()
    assert c.status.update.call_args.kwargs == {'attribution_pending_days': 0, 'attribution_sequence': 4}
    assert json.loads((c.old / 'attribution/20261209.json').read_bytes())['sequence'] == 1
