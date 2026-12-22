"""No native libraries or account connections. Use the same per-run output writer as runBT."""
import json
from types import SimpleNamespace
from uuid import uuid4

from guanheng_app.backtest_replay import progress
from guanheng_app.wtpy_native_results import read
from strategies.backtest_paths import ReplayTrace, backtest_run


def test_signal_lab_report_uses_recorded_strategy_version_and_source(tmp_path):
    output = tmp_path / 'etf_signal_lab' / '20261221-102300-abcdef012345'
    output.mkdir(parents=True)
    (output / 'funds.csv').write_text(
        'date,closeprofit,positionprofit,dynbalance,fee\n20261218,100,0,100,0\n',
        encoding='utf-8',
    )
    (output / 'trades.csv').write_text(
        'code,time,direct,action,price,qty,tag,fee,barno\n', encoding='utf-8',
    )
    _, legacy, _ = read(tmp_path, output, 'test', lambda: None)
    assert legacy['strategy']['version'] == legacy['source'] == '未记录'

    (output / 'run-settings.json').write_text(json.dumps({
        'strategy': 'etf_signal_lab',
        'strategy_version': 'v1',
        'parameters': {},
        'replay': {'source': 'wt_local', 'start': 202612170930, 'end': 202612181500},
    }), encoding='utf-8')

    item, detail, _ = read(tmp_path, output, 'test', lambda: None, summaries=True)
    assert item['summary']['strategy'] == detail['strategy'] == {'id': 'etf_signal_lab', 'version': 'v1'}
    assert detail['source'] == 'WT 本地 DSB'
    assert detail['provenance']['kind'] == 'local_archive'
    assert detail['funds'] == legacy['funds']
    assert detail['trades'] == legacy['trades']


def test_replay_ownership_and_cross_page_markers(tmp_path, monkeypatch):
    task = tmp_path/'.jobs'/uuid4().hex
    task.mkdir(parents=True)
    monkeypatch.setenv('GUANHENG_BACKTEST_ARCHIVE_ROOT', str(tmp_path))
    monkeypatch.setenv('GUANHENG_BACKTEST_JOB_RECEIPT', str(task/'archive.txt'))
    context = SimpleNamespace(stra_get_fund_data=lambda flag: -2.32)
    with backtest_run('demo') as output:
        trace = ReplayTrace(output, 'm5')
        trace.bar(context, 'SSE.ETF.510300', 202401020935, [1,2,1,2])
        status = dict(start='2024-01-02', end='2024-01-02')
        result = progress(tmp_path, task, status)
        assert result == dict(metric='net', percent=1, points=[['202401020935',-2.32]])
        snapshot = output/'replay-progress.json'
        snapshot.write_text(json.dumps(dict(job='other', **result)))
        assert progress(tmp_path, task, status) is None
        trace.bar(context, 'SSE.ETF.510300', 202401020940, [2,3,1,2])
        trace.finish()
        child = output/'demo'
        child.mkdir()
        (child/'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\n20240102,1,0,1,0\n')
        (child/'trades.csv').write_text('code,time,direct,action,price,qty,tag,fee,barno\n' +
            'SSE.ETF.510300,202401020931,LONG,OPEN,1,100,buy,0,1\n'*51 +
            'SSE.ETF.510300,202401020940,LONG,CLOSE,2,100,sell,0,2\n' +
            'SSE.ETF.510300,202401021315,LONG,OPEN,1,100,buy,0,3\n')
    entry, detail, _ = read(tmp_path, output, 'mock', lambda: None, limit=50)
    assert len(detail['trades']['items']) == 50
    assert detail['replay']['unmatched'] == 1
    assert detail['replay']['series']['SSE.ETF.510300']['markers'] == {
        '202401020935': {'buy':51, 'sell':0, 'first':0},
        '202401020940': {'buy':0, 'sell':1, 'first':51}}
    summary, _, _ = read(tmp_path, output, 'mock', lambda: None, summaries=True)
    assert entry['receipt_sha256'] == summary['receipt_sha256']
    (output/'replay-bars.json').unlink()
    after, legacy, _ = read(tmp_path, output, 'mock', lambda: None)
    assert after['receipt_sha256'] != entry['receipt_sha256'] and 'replay' not in legacy


def test_tick_replay_minute_and_daily_aggregation(tmp_path, monkeypatch):
    task = tmp_path/'.jobs'/uuid4().hex
    task.mkdir(parents=True)
    monkeypatch.setenv('GUANHENG_BACKTEST_ARCHIVE_ROOT', str(tmp_path))
    monkeypatch.setenv('GUANHENG_BACKTEST_JOB_RECEIPT', str(task/'archive.txt'))
    context = SimpleNamespace(stra_get_position_profit=lambda code: 1.25)
    with backtest_run('hft') as output:
        trace = ReplayTrace(output, 'tick')
        trace.MAX_ROWS = 2
        for time, price in [(93009375,3),(93030381,2),(93100000,4)]:
            trace.tick(context, 'CFFEX.IF.HOT', dict(action_date=20240102, action_time=time, price=price))
        assert trace.bars['CFFEX.IF.HOT'] == {'202401020930':[3,3,2,2], '202401020931':[4,4,4,4]}
        assert progress(tmp_path, task, dict(start='2024-01-02', end='2024-01-02'))['metric'] == 'floating'
        trace.tick(context, 'CFFEX.IF.HOT', dict(action_date=20240102, action_time=93200000, price=3))
        trace.finish()
        assert json.loads((output/'replay-bars.json').read_bytes()) == {
            'period':'d1', 'series':{'CFFEX.IF.HOT':[['20240102',3,4,2,3]]}}
        child = output/'hft'
        child.mkdir()
        (child/'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\n20240102,1,0,1,0\n')


def test_demo_entries_capture_native_callbacks(tmp_path):
    """Run both entry points with a mock engine and an isolated runtime manifest."""
    from hashlib import sha256
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys

    demos = Path(__file__).resolve().parents[3]/'strategies/wtpy_demos'
    (tmp_path/'numpy.py').touch()
    wtpy_pkg = tmp_path/'wtpy'
    wrapper_dir = wtpy_pkg/'wrapper'/('x64' if os.name == 'nt' else 'linux')
    (wrapper_dir/'executer').mkdir(parents=True)
    lib_fmt = (lambda n: f'{n}.dll') if os.name == 'nt' else (lambda n: f'lib{n}.so')
    manifest_files = {}
    for mod in ('WtBtPorter', 'WtDtHelper', 'WtDataStorage', 'WtMsgQue', 'WtPorter'):
        fname = lib_fmt(mod)
        (wrapper_dir/fname).write_bytes(fname.encode())
        manifest_files[fname] = sha256(fname.encode()).hexdigest()
    (wrapper_dir/'manifest.json').write_text(json.dumps(dict(files=manifest_files, schema=1, wtpy_abi_revision=12)))
    (wtpy_pkg/'__init__.py').write_text("""
from types import SimpleNamespace
from pathlib import Path
CtaContext = HftContext = object
class BaseCtaStrategy:
    def __init__(self, name): self.key = name
    def name(self): return self.key
BaseHftStrategy = BaseCtaStrategy
class EngineType:
    ET_CTA = 'cta'
    ET_HFT = 'hft'
class WtBtEngine:
    def __init__(self, engine, **kw):
        self.hft = engine == 'hft'
        self.output = Path(kw['outDir'])
    def init(self, *args): pass
    def set_cta_strategy(self, s, **kw): self.s = s
    set_hft_strategy = set_cta_strategy
    def release_backtest(self): pass
    def run_backtest(self):
        if self.hft:
            ctx = SimpleNamespace(stra_get_position_profit=lambda c: -1)
            self.s.on_tick(ctx, 'CFFEX.IF.HOT', dict(price=4, action_date=20240102, action_time=93700200))
            fields = 'fee,usertag'
        else:
            bars = SimpleNamespace(opens=[1], closes=[2], highs=[3], lows=[1], bartimes=[202401020935])
            ctx = SimpleNamespace(stra_get_fund_data=lambda f: 3, stra_get_bars=lambda *a,**kw: bars)
            self.s.on_calculate(ctx)
            fields = 'tag,fee,barno'
        native = self.output/self.s.name()
        native.mkdir()
        (native/'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\\n20240102,0,0,0,0\\n')
        (native/'trades.csv').write_text('code,time,direct,action,price,qty,'+fields+'\\n')
""")
    for engine, symbol, expected in [('cta', 'SSE.ETF.510300', ['202401020935',1,3,1,2]),
                                     ('hft', 'CFFEX.IF.HOT', ['202401020937',4,4,4,4])]:
        root = tmp_path/engine
        task = root/'.jobs'/uuid4().hex
        task.mkdir(parents=True)
        env = dict(os.environ, PYTHONPATH=str(tmp_path), GUANHENG_BACKTEST_ARCHIVE_ROOT=str(root),
                   GUANHENG_BACKTEST_JOB_RECEIPT=str(task/'archive.txt'))
        subprocess.run([sys.executable, '-B', '-S', str(demos/engine/'runBT.py')], env=env,
                       cwd=tmp_path, timeout=10, check=True)
        output = root/(task/'archive.txt').read_text()
        _, detail, _ = read(root, output, 'mock', lambda: None)
        assert detail['replay']['series'][symbol]['bars'] == [expected]
        sample = progress(root, task, dict(start='2024-01-02', end='2024-01-02'))
        assert sample['points'] == [[expected[0], 3 if engine == 'cta' else -1]]


def test_progress_requires_running_owner_and_equity_uses_declared_capital(tmp_path, monkeypatch):
    from guanheng_app.backtest_jobs import BacktestJobs
    from guanheng_app.settings import ConsoleSettings

    key = uuid4()
    task = tmp_path/'.jobs'/key.hex
    task.mkdir(parents=True)
    monkeypatch.setenv('GUANHENG_BACKTEST_ARCHIVE_ROOT', str(tmp_path))
    monkeypatch.setenv('GUANHENG_BACKTEST_JOB_RECEIPT', str(task/'archive.txt'))
    jobs = BacktestJobs(ConsoleSettings(backtest_archive_root=str(tmp_path)))
    state = dict(state='running', start='2024-01-02', end='2024-01-03')
    monkeypatch.setattr(jobs, '_status', lambda _: dict(state))
    with backtest_run('resonance_v1') as output:
        trace = ReplayTrace(output, 'd1', capital='123456.78')
        context = SimpleNamespace(stra_get_fund_data=lambda _: -4.5)
        trace.bar(context, 'SSE.ETF.510300', 20240102, [3,4,2,3])
        assert jobs.status(key, with_progress=True)['progress']['points'] == [['20240102',123452.28]]
        assert jobs.status(key, with_progress=True)['progress']['metric'] == 'equity'
        assert 'progress' not in jobs.status(key)
        state.update(state='completed')
        assert 'progress' not in jobs.status(key, with_progress=True)
        state.update(state='running')
        (output/'replay-progress.json').write_text('{')
        assert jobs.status(key, with_progress=True) == state
        trace.finish()
        child = output/'resonance_v1'
        child.mkdir()
        (child/'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\n20240102,1,0,1,0\n')
