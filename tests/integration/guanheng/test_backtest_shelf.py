"""Result management uses local fixtures only, including across a Server restart."""
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from guanheng_app.job_publication import OWNER, atomic, completed
from guanheng_app.settings import ConsoleSettings
from guanheng_app.wt_run_control import router
from guanheng_app.wtpy_native_results import identity, locations, read


URL = '/v1/ui/backtest-shelf'
ORIGIN = {'origin': 'http://localhost'}


def client(root):
    app = FastAPI()
    app.include_router(router(ConsoleSettings(backtest_archive_root=str(root)), None))
    return TestClient(app, base_url='http://localhost', client=('127.0.0.1', 50123))


@pytest.fixture
def report(tmp_path):
    key = uuid4().hex
    job = tmp_path/'.jobs'/key
    job.mkdir(parents=True)
    output = tmp_path/'hft_if'/('20260102-111200-100000-'+key[:12])
    output.mkdir(parents=True)
    relative = output.relative_to(tmp_path).as_posix()
    atomic(output/OWNER, dict(key=key, relative=relative))
    atomic(job/'request.json', dict(strategy='hft_if'))
    atomic(job/'output.json', dict(relative=relative))
    atomic(job/'engine_exit.json', dict(launched=True, tree_exited=True, exit_code=0))
    (output/'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\n20190108,100,0,100,0\n')
    (output/'trades.csv').write_text('code,time,direct,action,price,qty,fee,usertag\n')
    atomic(job/'finished.json', completed(tmp_path, job, output))
    run = identity(tmp_path, output)
    item, *_ = read(tmp_path, output, run, lambda: None, summaries=True)
    return output, key, dict(action='archive', run_id=run, receipt_sha256=item['receipt_sha256'], revision=key)


def test_cleanup_restore_survives_restart_and_conflicting_tab(tmp_path, report):
    output, key, move = report
    url = URL+'/'+key
    job = '/v1/ui/backtest-jobs/'+key
    with client(tmp_path) as browser:
        assert browser.get(URL).json()['items'][0]['run_id'] == move['run_id']
        assert browser.post(url, json=move).status_code == 403
        assert browser.post(url, headers=ORIGIN, json=dict(move, path='foo')).status_code == 422
        assert browser.post(url, headers=ORIGIN, json=move).status_code == 200
        assert browser.post(url, headers=ORIGIN, json=move).status_code == 409
        assert not output.exists()
        assert list(locations(tmp_path, lambda: None)) == []
    with client(tmp_path) as browser:
        status = browser.get(job).json()
        assert status['archived'] and status['state'] == 'completed' and 'run_id' not in status
        archived, = browser.get(URL).json()['items']
        restore = dict(move, action='restore', revision=archived['revision'])
        output.mkdir()
        assert browser.post(url, headers=ORIGIN, json=restore).status_code == 409
        assert not list(output.iterdir())
        output.rmdir()
        assert browser.post(url, headers=ORIGIN, json=restore).status_code == 200
        assert browser.get(job).json()['run_id'] == move['run_id']
        assert list(locations(tmp_path, lambda: None)) == [output]
        assert browser.post(url, headers=ORIGIN, json=move).status_code == 409


@pytest.mark.parametrize('issue', ['digest', 'unknown_owner', 'running', 'exit', 'unfinished', 'link', 'foreign'])
def test_rejects_ambiguous_or_changed_backtest(tmp_path, report, issue, monkeypatch):
    output, key, move = report
    directory = tmp_path/'.jobs'/key
    if issue == 'digest':
        move['receipt_sha256'] = '0'*64
    elif issue == 'unknown_owner':
        (output/OWNER).unlink()
    elif issue == 'running':
        (output/'.wtpy-running').touch()
    elif issue == 'exit':
        (directory/'engine_exit.json').unlink()
    elif issue == 'unfinished':
        # Exercise the shelf before the recovery thread republishes the valid exit receipt.
        monkeypatch.setattr('guanheng_app.backtest_jobs.BacktestJobs.keys', lambda self: ())
        (directory/'finished.json').unlink()
    elif issue == 'link':
        other = tmp_path/'other'
        other.mkdir()
        try:
            (directory/'shelved').symlink_to(other, target_is_directory=True)
        except OSError:
            pytest.skip('Host does not support creating symbolic links')
    elif issue == 'foreign':
        key = uuid4().hex
    with client(tmp_path) as browser:
        assert browser.post(URL+'/'+key, headers=ORIGIN, json=move).status_code == 409
        assert (output/'funds.csv').exists()


def test_drain_blocks_archive_and_same_size_edit_blocks_restore(tmp_path, report):
    import os

    output, key, move = report
    url = URL+'/'+key
    with client(tmp_path) as browser:
        control = tmp_path/'.control'
        control.mkdir()
        atomic(control/'drain.json', dict(active_drain_id=uuid4().hex))
        assert browser.post(url, headers=ORIGIN, json=move).status_code == 409
        assert output.is_dir()
        atomic(control/'drain.json', dict(active_drain_id=None))
        assert browser.post(url, headers=ORIGIN, json=move).status_code == 200
        archived, = browser.get(URL).json()['items']
        stored = tmp_path/'.jobs'/key/'shelved'/output.relative_to(tmp_path)
        funds = stored/'funds.csv'
        status = funds.stat()
        funds.write_bytes(funds.read_bytes().replace(b'100', b'900'))
        os.utime(funds, ns=(status.st_atime_ns, status.st_mtime_ns))
        restore = dict(move, action='restore', revision=archived['revision'])
        assert browser.post(url, headers=ORIGIN, json=restore).status_code == 409
        assert funds.exists() and not output.exists()


def test_recovered_backtest_can_be_archived(tmp_path, report):
    output, key, move = report
    receipt = tmp_path/'.jobs'/key/'finished.json'
    receipt.unlink()
    with client(tmp_path) as browser:
        assert browser.get('/v1/ui/backtest-jobs/'+key).json()['state'] == 'completed'
        assert receipt.is_file()
        assert browser.post(URL+'/'+key, headers=ORIGIN, json=move).status_code == 200
        assert not output.exists()
