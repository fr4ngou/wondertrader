"""Integration tests for Go (wtgo) strategy integration into Guanheng."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import socket
import sys
from threading import Event
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
for rel in ('apps/guanheng', 'strategies'):
    target = str(REPO_ROOT / rel)
    if target not in sys.path:
        sys.path.insert(0, target)

from guanheng_app import wtpy_native_results
from guanheng_app.backtest_jobs import BacktestJobs, BacktestRequest
from guanheng_app.settings import ConsoleSettings
from strategies.host.manifest import (
    StrategyManifest,
    discover_strategies,
    instantiate_user_strategy,
    resolve_saved_group,
)
from strategies.host.wtgo_ipc import (
    GoMemberAllocationStub,
    GoOnlineIPCServer,
    GoRemoteTraderChannel,
    MAX_LINE_BYTES,
    build_wtgo_bt_config,
)
from strategies.host.wtgo_runtime import (
    EXPECTED_ABI_REVISION,
    porter_library_name,
    resolve_wt_runtime_dir,
    resolve_wtgo_binary,
    verify_wtgo_binary,
)


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    lines = [','.join(headers)] + [','.join(r) for r in rows]
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def test_go_manifests_discovered_and_validated() -> None:
    discovered = discover_strategies(REPO_ROOT / 'strategies')
    assert 'go_macd_etf' in discovered
    assert 'go_dual_thrust_demo' in discovered

    macd_bt = StrategyManifest(discovered['go_macd_etf'], 'go_macd_etf', 'backtest')
    assert macd_bt.runtime == 'wtgo'
    assert macd_bt.entrypoint == 'macdcross'
    assert macd_bt.uses_host_module is True
    assert macd_bt.describe()['runtime'] == 'wtgo'
    assert macd_bt.market_data['mode'] == 'wt_local'

    dt_bt = StrategyManifest(discovered['go_dual_thrust_demo'], 'go_dual_thrust_demo', 'backtest')
    assert dt_bt.runtime == 'wtgo'
    assert dt_bt.entrypoint == 'dualthrust'
    assert dt_bt.market_data['mode'] == 'sample_csv'

    with pytest.raises(ValueError, match='wtgo'):
        instantiate_user_strategy(macd_bt, macd_bt.resolve_settings())

    # Invalid parameter constraint (slow <= fast) must still be enforced.
    with pytest.raises(ValueError, match='慢线'):
        macd_bt.resolve_settings({'fast': 12, 'slow': 10})

    # Python manifest describe() should not emit extra 'runtime' key for compatibility.
    py_dt = StrategyManifest(discovered['dual_thrust_etf'], 'dual_thrust_etf', 'backtest')
    assert py_dt.runtime == 'python'
    assert 'runtime' not in py_dt.describe()


def test_group_resolution_allows_pure_go_and_rejects_mixed_runtime(tmp_path: Path) -> None:
    strategy_root = REPO_ROOT / 'strategies'
    state_root = tmp_path / 'state'
    ctrl_dir = state_root / '.web-control'
    ctrl_dir.mkdir(parents=True)
    uid = 'a' * 32

    pure_go_groups = {
        'go-group': {
            'uid': uid,
            'strategy_id': 'go_macd_etf',
            'strategy_version': '1.0.0',
            'revision': 'r1',
            'definition': {
                'name': 'Go 双策略组',
                'instruments': ['SSE.ETF.510300'],
                'parameters': {'period': 'm5', 'initial_cash': 100000},
                'members': [
                    {
                        'name': 'go_dt_child',
                        'strategy': 'go_dual_thrust_demo',
                        'instruments': ['SSE.ETF.510300'],
                        'parameters': {'period': 'm5', 'initial_cash': 50000},
                    }
                ],
            },
        },
        'mixed-group': {
            'uid': 'b' * 32,
            'strategy_id': 'go_macd_etf',
            'strategy_version': '1.0.0',
            'revision': 'r1',
            'definition': {
                'name': '混编组',
                'instruments': ['SSE.ETF.510300'],
                'parameters': {'period': 'm5'},
                'members': [
                    {
                        'name': 'py_child',
                        'strategy': 'dual_thrust_etf',
                        'instruments': ['SSE.ETF.510300'],
                        'parameters': {'period': 'm5'},
                    }
                ],
            },
        },
    }
    (ctrl_dir / 'groups.json').write_text(json.dumps(pure_go_groups), encoding='utf-8')

    manifest, spec, resolved = resolve_saved_group(state_root, strategy_root, 'go-group')
    assert manifest.runtime == 'wtgo'
    assert len(spec.members) == 2
    assert len(resolved['members']) == 1

    with pytest.raises(ValueError, match='混编'):
        resolve_saved_group(state_root, strategy_root, 'mixed-group')


def test_wtpy_native_results_reads_generic_v2_go_strategy(tmp_path: Path) -> None:
    archive_root = tmp_path / 'archive'
    run_dir = archive_root / 'go_macd_etf' / '20261225-120000-123456-abcdef012345'
    run_dir.mkdir(parents=True)

    _write_csv(
        run_dir / 'funds.csv',
        ['date', 'closeprofit', 'positionprofit', 'dynbalance', 'fee'],
        [
            ['20240102', '0', '100', '95', '5'],
            ['20240103', '200', '0', '190', '10'],
        ],
    )
    _write_csv(
        run_dir / 'trades.csv',
        ['code', 'time', 'direct', 'action', 'price', 'qty', 'tag', 'fee', 'barno'],
        [
            ['SSE.ETF.510300', '202401020935', 'LONG', 'OPEN', '3.500', '100', 'macd', '5', '1'],
            ['SSE.ETF.510300', '202401030935', 'LONG', 'CLOSE', '3.700', '100', 'macd', '5', '2'],
        ],
    )
    (run_dir / 'closes.csv').write_text(
        'code,direct,opentime,openprice,closetime,closeprice,qty,profit,maxprofit,maxloss,totalprofit,entertag,exittag,openbarno,closebarno\n',
        encoding='utf-8',
    )
    (run_dir / 'positions.csv').write_text('date,code,volume,closeprofit,dynprofit\n', encoding='utf-8')
    (run_dir / 'signals.csv').write_text('code,target,sigprice,gentime,usertag\n', encoding='utf-8')
    (run_dir / 'run-settings.json').write_text(
        json.dumps(
            {
                'strategy': 'go_macd_etf',
                'engine': 'CTA',
                'strategy_version': '1.0.0',
                'initial_capital_cny': '100000',
                'instruments': ['SSE.ETF.510300'],
                'benchmarks': ['SSE.ETF.510300'],
                'parameters': {'period': 'm5', 'fast': 12, 'slow': 26, 'signal': 9},
                'slippage': {'value': 1, 'unit': 'ticks'},
                'replay': {'source': 'wt_local', 'start': 202401020930, 'end': 202401031500},
            },
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )

    run_id = wtpy_native_results.identity(archive_root, run_dir)
    _item, detail, _selected = wtpy_native_results.read(archive_root, run_dir, run_id, lambda: None, limit=50)
    assert detail['schema'] == 'guanheng.wtpy-backtest-view.v2'
    assert detail['native_engine'] == 'CTA'
    assert detail['strategy'] == {'id': 'go_macd_etf', 'version': '1.0.0'}
    assert detail['initial_capital_cny'] == '100000'
    assert detail['source'] == 'WT 本地 DSB'
    assert detail['trades']['total'] == 2
    assert detail['provenance']['kind'] == 'local_archive'
    assert detail['provenance']['adjustment'] == 'none'
    assert detail['provenance']['parameters']['fast'] == 12
    assert detail['provenance']['instruments'] == ['SSE.ETF.510300']


def test_wtpy_native_results_preserves_demo_and_resonance_branches(tmp_path: Path) -> None:
    archive_root = tmp_path / 'archive'

    # 1. Existing DEMO_ENGINES (dual_thrust_etf) still parses cleanly.
    demo_dir = archive_root / 'dual_thrust_etf' / '20261225-120100-000001-abcdef012345'
    demo_dir.mkdir(parents=True)
    _write_csv(demo_dir / 'funds.csv', ['date', 'closeprofit', 'positionprofit', 'dynbalance', 'fee'], [['20190102', '0', '0', '0', '0']])
    _write_csv(demo_dir / 'trades.csv', ['code', 'time', 'direct', 'action', 'price', 'qty', 'tag', 'fee', 'barno'], [])
    (demo_dir / 'run-settings.json').write_text(
        json.dumps({'strategy': 'dual_thrust_etf', 'parameters': {'period': 'm5'}, 'replay': {'source': 'sample_csv'}}),
        encoding='utf-8',
    )
    _item, detail, _ = wtpy_native_results.read(archive_root, demo_dir, wtpy_native_results.identity(archive_root, demo_dir), lambda: None)
    assert detail['source'] == 'WT 示例 CSV'
    assert detail['provenance']['parameters'] == {'period': 'm5'}

    # 2. Existing resonance_v1 with BOTH result.json and run-settings.json still hits resonance branch.
    res_dir = archive_root / 'resonance_v1' / '20261225-120200-000001-abcdef012345'
    res_dir.mkdir(parents=True)
    _write_csv(res_dir / 'funds.csv', ['date', 'closeprofit', 'positionprofit', 'dynbalance', 'fee'], [['20240102', '0', '0', '0', '0']])
    _write_csv(res_dir / 'trades.csv', ['code', 'time', 'direct', 'action', 'price', 'qty', 'tag', 'fee', 'barno'], [])
    (res_dir / 'result.json').write_text(
        json.dumps({'strategy_id': 'resonance-regime-v1', 'initial_capital_cny': '50000', 'parameters': {}, 'source': 'wt_local'}),
        encoding='utf-8',
    )
    (res_dir / 'run-settings.json').write_text(json.dumps({'strategy': 'resonance_v1', 'parameters': {}}), encoding='utf-8')
    _item, detail, _ = wtpy_native_results.read(archive_root, res_dir, wtpy_native_results.identity(archive_root, res_dir), lambda: None)
    assert detail['strategy']['id'] == 'resonance-regime-v1'
    assert '八 ETF 共振' in detail['display_name']


def test_backtest_jobs_wtgo_availability_and_joint_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive_root = tmp_path / 'archive'
    archive_root.mkdir()
    md_file = tmp_path / 'md.json'
    md_file.write_text('{}', encoding='utf-8')
    fake_bin = tmp_path / 'wtgo'
    fake_rt = tmp_path / 'wt-runtime'
    fake_rt.mkdir()
    (fake_rt / 'manifest.json').write_text(json.dumps({'wtpy_abi_revision': 12}), encoding='utf-8')
    (fake_rt / porter_library_name('backtest')).write_bytes(b'')
    monkeypatch.setenv('GUANHENG_WT_RUNTIME_DIR', str(fake_rt))

    settings = ConsoleSettings(
        strategy_root=str(REPO_ROOT / 'strategies'),
        backtest_archive_root=str(archive_root),
        backtest_python=sys.executable,
        market_data_config=str(md_file),
    )
    jobs = BacktestJobs(settings)

    # Missing wtgo binary reports unavailable clearly.
    monkeypatch.setenv('GUANHENG_WTGO_BIN', str(fake_bin))
    reason = jobs.availability('go_dual_thrust_demo')
    assert reason is not None and 'wtgo' in reason

    # Present executable clears availability check.
    fake_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    fake_bin.chmod(0o755)
    assert resolve_wtgo_binary(REPO_ROOT) == fake_bin.resolve()
    assert jobs.availability('go_dual_thrust_demo') is None

    # Joint group backtest for wtgo is explicitly rejected with 422.
    jobs.groups = SimpleNamespace(
        rows=lambda: {
            'go-group': {
                'strategy_id': 'go_macd_etf',
                'revision': 'r1',
                'definition': {'members': []},
            }
        }
    )
    req = BacktestRequest(
        group_id='go-group',
        group_revision='r1',
        start='2024-01-02',
        end='2024-01-03',
        initial_capital=100000,
    )
    with pytest.raises(Exception) as exc_info:
        jobs._prepare_group(req)
    assert getattr(exc_info.value, 'status_code', None) == 422


def test_wtpy_native_results_reads_legacy_non_demo_without_engine(tmp_path: Path) -> None:
    archive_root = tmp_path / 'archive'
    run_dir = archive_root / 'legacy_custom_py' / '20261225-120300-000001-abcdef012345'
    run_dir.mkdir(parents=True)

    _write_csv(
        run_dir / 'funds.csv',
        ['date', 'closeprofit', 'positionprofit', 'dynbalance', 'fee'],
        [['20240102', '0', '50', '45', '5']],
    )
    _write_csv(
        run_dir / 'trades.csv',
        ['code', 'time', 'direct', 'action', 'price', 'qty', 'tag', 'fee', 'barno'],
        [['SSE.ETF.510300', '202401020935', 'LONG', 'OPEN', '3.500', '100', 'tag1', '5', '1']],
    )
    (run_dir / 'run-settings.json').write_text(
        json.dumps(
            {
                'strategy': 'legacy_custom_py',
                'initial_capital_cny': '100000',
                'parameters': {'period': 'm5', 'window': 20},
                'replay': {'source': 'wt_local', 'start': 202401020930, 'end': 202401021500},
            },
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )

    run_id = wtpy_native_results.identity(archive_root, run_dir)
    _item, detail, _selected = wtpy_native_results.read(archive_root, run_dir, run_id, lambda: None, limit=50)
    assert detail['native_engine'] == 'CTA'
    assert detail['strategy'] == {'id': 'legacy_custom_py', 'version': '未记录'}
    assert detail['provenance']['parameters'] == {'period': 'm5', 'window': 20}


def test_backtest_jobs_prepare_group_rejects_wtgo_when_binary_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_root = tmp_path / 'archive'
    archive_root.mkdir()
    md_file = tmp_path / 'md.json'
    md_file.write_text('{}', encoding='utf-8')
    missing_bin = tmp_path / 'missing-wtgo'
    monkeypatch.setenv('GUANHENG_WTGO_BIN', str(missing_bin))

    settings = ConsoleSettings(
        strategy_root=str(REPO_ROOT / 'strategies'),
        backtest_archive_root=str(archive_root),
        backtest_python=sys.executable,
        market_data_config=str(md_file),
    )
    jobs = BacktestJobs(settings)
    jobs.groups = SimpleNamespace(
        rows=lambda: {
            'go-group': {
                'strategy_id': 'go_macd_etf',
                'revision': 'r1',
                'definition': {'members': []},
            }
        }
    )
    req = BacktestRequest(
        group_id='go-group',
        group_revision='r1',
        start='2024-01-02',
        end='2024-01-03',
        initial_capital=100000,
    )
    with pytest.raises(Exception) as exc_info:
        jobs._prepare_group(req)
    exc = exc_info.value
    assert getattr(exc, 'status_code', None) == 422
    detail = getattr(exc, 'detail', None)
    assert isinstance(detail, dict) and detail.get('code') == 'wtgo_joint_unsupported'


def test_backtest_jobs_wtgo_sample_csv_availability_without_wtpy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import guanheng_app.backtest_jobs as bj_mod

    archive_root = tmp_path / 'archive'
    archive_root.mkdir()
    fake_bin = tmp_path / 'wtgo'
    fake_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    fake_bin.chmod(0o755)
    fake_rt = tmp_path / 'wt-runtime'
    fake_rt.mkdir()
    (fake_rt / 'manifest.json').write_text(json.dumps({'wtpy_abi_revision': 12}), encoding='utf-8')
    (fake_rt / porter_library_name('backtest')).write_bytes(b'')

    monkeypatch.setenv('GUANHENG_WTGO_BIN', str(fake_bin))
    monkeypatch.setenv('GUANHENG_WT_RUNTIME_DIR', str(fake_rt))
    monkeypatch.setattr(
        bj_mod,
        'find_spec',
        lambda name, _orig=bj_mod.find_spec: None if name == 'wtpy' else _orig(name),
    )

    settings = ConsoleSettings(
        strategy_root=str(REPO_ROOT / 'strategies'),
        backtest_archive_root=str(archive_root),
        backtest_python='',
    )
    jobs = BacktestJobs(settings)
    assert jobs.availability('go_dual_thrust_demo') is None
    py_reason = jobs.availability('dual_thrust_etf')
    assert py_reason is not None and 'wtpy' in py_reason


def test_build_wtgo_bt_config_normalizes_paths(tmp_path: Path) -> None:
    base_dir = tmp_path / 'strategy'
    base_dir.mkdir()
    raw = {
        'env': {'mocker': 'cta'},
        'cta': {'should_be_removed': True},
        'replayer': {
            'basefiles': {'commodity': '../common/comms.json'},
            'fees': '../common/fees.json',
            'mode': 'csv',
            'path': '../storage',
            'tick': False,
        },
    }
    out = build_wtgo_bt_config(raw, base_dir, engine_kind='cta', stime=201901020930, etime=201901081500)
    assert 'cta' not in out
    assert out['env']['mocker'] == 'cta'
    assert out['replayer']['path'].endswith(('/', '\\'))
    assert Path(out['replayer']['basefiles']['commodity']).is_absolute()
    assert out['replayer']['stime'] == 201901020930
    assert out['replayer']['etime'] == 201901081500


def test_go_online_ipc_server_roundtrip() -> None:
    events: list[tuple[str, str]] = []
    reported: list[dict] = []
    before_states: list[int] = []
    trader_states: list[int] = []
    remote_tc = GoRemoteTraderChannel()

    class FakeCoord:
        def member_total_shares(self, member_id: str) -> int:
            return 200 if member_id == 'm1' else 0

        def report_turn(self, **kwargs) -> None:
            reported.append(kwargs)

        def report_skipped(self, *args) -> None:
            reported.append({'skipped': args})

    def on_evt(e: str, d: str) -> None:
        events.append((e, d))
        if e == 'trader_state':
            remote_tc.update_state(int(d))
        elif e == 'trader_drained':
            remote_tc.mark_drained(d == 'true')

    srv = GoOnlineIPCServer(
        on_event=on_evt,
        allow_write=lambda: False,
        coordinators={'m1': FakeCoord()},
        on_before_run=lambda st: before_states.append(st),
        on_trader_state=lambda st: trader_states.append(st),
    )
    stub = GoMemberAllocationStub()
    srv.register_member_stub('m1', stub, expected_code='SSE.ETF.510300')
    host, port = srv.addr.split(':')
    try:
        # Unauthenticated bad token returns unauthorized and closes socket immediately.
        with socket.create_connection((host, int(port)), timeout=2.0) as bad_sock:
            bad_rf = bad_sock.makefile('rb')
            bad_sock.sendall((json.dumps({'token': 'bad', 'op': 'allow_write'}) + '\n').encode('utf-8'))
            bad_resp = json.loads(bad_rf.readline().decode('utf-8'))
            assert bad_resp['ok'] is False
            assert bad_resp['error'] == 'unauthorized'
            assert bad_rf.readline() == b''

        with socket.create_connection((host, int(port)), timeout=2.0) as sock:
            rfile = sock.makefile('rb')

            def rpc(payload: dict) -> dict:
                sock.sendall((json.dumps(payload) + '\n').encode('utf-8'))
                return json.loads(rfile.readline().decode('utf-8'))

            assert rpc({'token': srv.token, 'op': 'before_run', 'trader_state': 20261225}) == {'ok': True}
            assert before_states == [20261225]
            assert rpc({'token': srv.token, 'op': 'event', 'event': 'trader_state', 'detail': '20261225'}) == {'ok': True}
            assert remote_tc.state() == 20261225
            assert rpc({'token': srv.token, 'op': 'event', 'event': 'trader_drained', 'detail': 'true'}) == {'ok': True}
            assert remote_tc.drain(timeout=0.5) is True
            assert rpc({'token': srv.token, 'op': 'allow_write', 'trader_state': 20261226}) == {'ok': True, 'allow': False}
            assert trader_states == [20261226]
            assert rpc({'token': srv.token, 'op': 'event', 'event': 'init_ready', 'detail': ''}) == {'ok': True}
            assert rpc({'token': srv.token, 'op': 'alloc_ready', 'member_id': 'm1'}) == {'ok': True}
            assert stub.main_bars_ready is True
            stub.main_bars_ready = False
            assert rpc({'token': srv.token, 'op': 'alloc_position', 'member_id': 'm1', 'code': 'SSE.ETF.510300-'}) == {
                'ok': True,
                'shares': 200.0,
            }
            mismatch_resp = rpc({'token': srv.token, 'op': 'alloc_position', 'member_id': 'm1', 'code': 'SSE.ETF.510050'})
            assert mismatch_resp['ok'] is False
            assert 'mismatch' in mismatch_resp['error']
            assert rpc({
                'token': srv.token,
                'op': 'alloc_report_turn',
                'member_id': 'm1',
                'trading_day': 20261225,
                'wt_time': 935,
                'bar_label': 202612250935,
                'price': 3.5,
                'target_shares': 300,
                'main_bars_ready': True,
            }) == {'ok': True}
            assert stub.main_bars_ready is True
            assert ('init_ready', '') in events
            assert reported[0]['target_shares'] == 300
    finally:
        srv.close()


def test_group_public_and_runtime_labels() -> None:
    from guanheng_app.strategy_groups import Groups

    dummy_groups = Groups.__new__(Groups)
    dummy_groups.base = SimpleNamespace(strategy_root=REPO_ROOT / 'strategies')
    dummy_groups.slots = lambda: ['g-go', 'g-py', 'g-bad']
    dummy_groups.rows = lambda: {
        'g-go': {
            'strategy_id': 'go_macd_etf',
            'revision': 'r1',
            'definition': {'name': 'Go组', 'strategy': 'go_macd_etf', 'members': []},
        },
        'g-py': {
            'strategy_id': 'dual_thrust_etf',
            'revision': 'r1',
            'definition': {'name': 'Py组', 'strategy': 'dual_thrust_etf', 'members': []},
        },
        'g-bad': {
            'strategy_id': 'missing_strategy_xyz',
            'revision': 'r1',
            'definition': {'name': '损坏组', 'strategy': 'missing_strategy_xyz', 'members': []},
        },
    }
    pub = dummy_groups.public()
    assert pub['groups']['g-go']['runtime'] == 'wtgo'
    assert pub['groups']['g-py']['runtime'] == 'wtpy'
    assert pub['groups']['g-bad']['runtime'] == 'unknown'


def test_go_online_ipc_hardening() -> None:
    evaluated_count = 0

    class FakeCoord:
        def member_total_shares(self, member_id: str) -> int:
            return 100

        def report_turn(self, **kwargs) -> None:
            pass

        def report_skipped(self, *args) -> None:
            pass

    def on_eval() -> None:
        nonlocal evaluated_count
        evaluated_count += 1

    before_calls = 0

    def on_before(st: int) -> None:
        nonlocal before_calls
        before_calls += 1

    srv = GoOnlineIPCServer(
        on_event=lambda e, d: None,
        allow_write=lambda: True,
        coordinators={'m1': FakeCoord()},
        on_before_run=on_before,
        on_evaluated=on_eval,
    )
    stub = GoMemberAllocationStub()
    srv.register_member_stub('m1', stub, expected_code='SSE.ETF.510300')
    host, port = srv.addr.split(':')
    try:
        # 1. Single active connection, duplicate before_run rejected, on_evaluated fired.
        with socket.create_connection((host, int(port)), timeout=2.0) as sock1:
            rfile1 = sock1.makefile('rb')

            def rpc1(payload: dict) -> dict:
                sock1.sendall((json.dumps(payload) + '\n').encode('utf-8'))
                return json.loads(rfile1.readline().decode('utf-8'))

            assert rpc1({'token': srv.token, 'op': 'before_run', 'trader_state': 1}) == {'ok': True}
            dup = rpc1({'token': srv.token, 'op': 'before_run', 'trader_state': 1})
            assert dup['ok'] is False and 'already' in dup['error']
            assert before_calls == 1

            # Second concurrent connection must be rejected immediately.
            with socket.create_connection((host, int(port)), timeout=2.0) as sock2:
                rfile2 = sock2.makefile('rb')
                rejected_line = rfile2.readline().decode('utf-8')
                rejected = json.loads(rejected_line)
                assert rejected['ok'] is False
                assert 'bound' in rejected['error']

            assert rpc1({
                'token': srv.token,
                'op': 'alloc_report_turn',
                'member_id': 'm1',
                'trading_day': 20261225,
                'wt_time': 935,
                'bar_label': 202612250935,
                'price': 3.5,
                'target_shares': 100,
            }) == {'ok': True}
            assert evaluated_count == 1

            # Oversized line (> MAX_LINE_BYTES) returns error and closes connection cleanly.
            oversized = b'{"x":"' + (b'a' * (MAX_LINE_BYTES + 128)) + b'"}\n'
            sock1.sendall(oversized)
            err_line = rfile1.readline().decode('utf-8')
            err_resp = json.loads(err_line)
            assert err_resp['ok'] is False
            assert 'max line size' in err_resp['error']
            assert srv.last_error == 'ipc request exceeds max line size'
            # Subsequent read must observe EOF (socket closed).
            assert rfile1.readline() == b''

        # After authenticated client disconnects, a new connection with the same token is rejected.
        with socket.create_connection((host, int(port)), timeout=2.0) as sock_takeover:
            rf_takeover = sock_takeover.makefile('rb')
            rejected2 = json.loads(rf_takeover.readline().decode('utf-8'))
            assert rejected2['ok'] is False
            assert 'bound' in rejected2['error']
    finally:
        srv.close()

    # 2. close() drops an active idle socket immediately on a fresh server.
    srv2 = GoOnlineIPCServer(on_event=lambda e, d: None, allow_write=lambda: True)
    host2, port2 = srv2.addr.split(':')
    try:
        with socket.create_connection((host2, int(port2)), timeout=2.0) as sock3:
            sock3.settimeout(1.5)
            rfile3 = sock3.makefile('rb')
            sock3.sendall((json.dumps({'token': srv2.token, 'op': 'allow_write'}) + '\n').encode('utf-8'))
            assert json.loads(rfile3.readline().decode('utf-8'))['ok'] is True
            assert srv2.has_active_client() is True
            srv2.close()
            assert rfile3.readline() == b''
            assert srv2.has_active_client() is False
    finally:
        srv2.close()


def test_verify_wtgo_binary_and_resolve_runtime_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    fake_bin = bin_dir / 'wtgo'
    content = b'#!/bin/sh\nexit 0\n'
    fake_bin.write_bytes(content)
    fake_bin.chmod(0o755)
    actual_sha = hashlib.sha256(content).hexdigest()

    # Missing manifest with require_manifest=True fails.
    with pytest.raises(FileNotFoundError):
        verify_wtgo_binary(fake_bin, require_manifest=True)
    assert verify_wtgo_binary(fake_bin, require_manifest=False) == {}

    manifest_path = bin_dir / 'manifest.json'
    valid = {
        'schema': 1,
        'wtpy_abi_revision': EXPECTED_ABI_REVISION,
        'sha256': actual_sha,
        'strategies': [{'name': 'macdcross'}, 'dualthrust'],
    }
    manifest_path.write_text(json.dumps(valid), encoding='utf-8')
    assert verify_wtgo_binary(fake_bin, required_entrypoints=['macdcross', 'dualthrust']) == valid

    # Missing entrypoint rejected.
    with pytest.raises(ValueError, match='unknown_ep'):
        verify_wtgo_binary(fake_bin, required_entrypoints=['unknown_ep'])

    # Tampered sha256 rejected.
    manifest_path.write_text(json.dumps({**valid, 'sha256': '0' * 64}), encoding='utf-8')
    with pytest.raises(ValueError, match='sha256'):
        verify_wtgo_binary(fake_bin)

    # ABI mismatch rejected.
    manifest_path.write_text(json.dumps({**valid, 'wtpy_abi_revision': 11}), encoding='utf-8')
    with pytest.raises(ValueError, match='ABI'):
        verify_wtgo_binary(fake_bin)

    # resolve_wt_runtime_dir: fallback when candidate lacks requested Porter lib & prefer_deployment=True.
    rt_env = tmp_path / 'rt-env'
    rt_env.mkdir()
    (rt_env / 'manifest.json').write_text(json.dumps({'wtpy_abi_revision': 12}), encoding='utf-8')
    (rt_env / porter_library_name('online')).write_bytes(b'online')

    rt_dep = tmp_path / 'rt-dep'
    rt_dep.mkdir()
    (rt_dep / 'manifest.json').write_text(json.dumps({'wtpy_abi_revision': 12}), encoding='utf-8')
    (rt_dep / porter_library_name('online')).write_bytes(b'online')
    parser_lib = rt_dep / 'libParserQmtProxy.so'
    parser_lib.write_bytes(b'parser')

    rt_bt = tmp_path / 'rt-bt'
    rt_bt.mkdir()
    (rt_bt / 'manifest.json').write_text(json.dumps({'wtpy_abi_revision': 12}), encoding='utf-8')
    (rt_bt / porter_library_name('backtest')).write_bytes(b'bt')

    monkeypatch.setenv('GUANHENG_WT_RUNTIME_DIR', str(rt_env))
    dep_path = tmp_path / 'online.local.json'
    dep_cfg = {'parser_library': str(parser_lib)}

    assert resolve_wt_runtime_dir(
        tmp_path, deployment_path=dep_path, deployment_cfg=dep_cfg, kind='online', prefer_deployment=True
    ) == rt_dep.resolve()
    assert resolve_wt_runtime_dir(
        tmp_path, deployment_path=dep_path, deployment_cfg=dep_cfg, kind='online', prefer_deployment=False
    ) == rt_env.resolve()
    assert resolve_wt_runtime_dir(
        tmp_path, kind='backtest', extra_candidates=[rt_bt]
    ) == rt_bt.resolve()


def test_wtpy_native_results_non_demo_instance_name_and_null_version(tmp_path: Path) -> None:
    archive_root = tmp_path / 'archive'
    run_dir = archive_root / 'go_macd_instance_1' / '20261225-120400-000001-abcdef012345'
    run_dir.mkdir(parents=True)
    _write_csv(
        run_dir / 'funds.csv',
        ['date', 'closeprofit', 'positionprofit', 'dynbalance', 'fee'],
        [['20240102', '0', '10', '9', '1']],
    )
    _write_csv(
        run_dir / 'trades.csv',
        ['code', 'time', 'direct', 'action', 'price', 'qty', 'tag', 'fee', 'barno'],
        [['SSE.ETF.510300', '202401020935', 'LONG', 'OPEN', '3.500', '100', 't', '1', '1']],
    )
    (run_dir / 'run-settings.json').write_text(
        json.dumps(
            {
                'strategy': 'go_macd_etf',
                'instance_name': 'go_macd_instance_1',
                'engine': 'CTA',
                'strategy_version': None,
                'initial_capital_cny': '100000',
                'parameters': {'period': 'm5'},
            },
            ensure_ascii=False,
        ),
        encoding='utf-8',
    )
    run_id = wtpy_native_results.identity(archive_root, run_dir)
    _item, detail, _ = wtpy_native_results.read(archive_root, run_dir, run_id, lambda: None)
    assert detail['strategy'] == {'id': 'go_macd_etf', 'version': '未记录'}


def test_backtest_jobs_prepare_group_rejects_wtgo_without_market_config(tmp_path: Path) -> None:
    archive_root = tmp_path / 'archive'
    archive_root.mkdir()
    settings = ConsoleSettings(
        strategy_root=str(REPO_ROOT / 'strategies'),
        backtest_archive_root=str(archive_root),
        backtest_python=sys.executable,
        market_data_config='',
    )
    jobs = BacktestJobs(settings)

    # Primary wtgo rejected even when market_data_config is unset.
    jobs.groups = SimpleNamespace(
        rows=lambda: {
            'go-primary': {
                'strategy_id': 'go_macd_etf',
                'revision': 'r1',
                'definition': {'members': []},
            },
            'go-member': {
                'strategy_id': 'dual_thrust_etf',
                'revision': 'r1',
                'definition': {'members': [{'name': 'child', 'strategy': 'go_dual_thrust_demo'}]},
            },
        }
    )
    for gid in ('go-primary', 'go-member'):
        req = BacktestRequest(
            group_id=gid,
            group_revision='r1',
            start='2024-01-02',
            end='2024-01-03',
            initial_capital=100000,
        )
        with pytest.raises(Exception) as exc_info:
            jobs._prepare_group(req)
        assert getattr(exc_info.value, 'status_code', None) == 422
        assert exc_info.value.detail['code'] == 'wtgo_joint_unsupported'


def test_strategy_control_checks_online_wtporter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from guanheng_app import strategy_control as sc_mod
    from guanheng_app.run_admission import Admission
    from guanheng_app.strategy_control import OperationRequest, StrategyControl
    from uuid import uuid4

    monkeypatch.setattr(sc_mod, '_REPO_ROOT', tmp_path)

    fake_bin = tmp_path / 'wtgo'
    fake_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    fake_bin.chmod(0o755)
    monkeypatch.setenv('GUANHENG_WTGO_BIN', str(fake_bin))

    # Runtime directory with ONLY backtest Porter (missing online WtPorter).
    rt_bt_only = tmp_path / 'rt-bt-only'
    rt_bt_only.mkdir()
    (rt_bt_only / 'manifest.json').write_text(json.dumps({'wtpy_abi_revision': 12}), encoding='utf-8')
    (rt_bt_only / porter_library_name('backtest')).write_bytes(b'bt')
    monkeypatch.setenv('GUANHENG_WT_RUNTIME_DIR', str(rt_bt_only))

    strat_root = tmp_path / 'strategies'
    strat_dir = strat_root / 'go_macd_etf'
    strat_dir.mkdir(parents=True)
    (strat_dir / 'strategy.json').write_text(
        (REPO_ROOT / 'strategies/wtgo_demos/go_macd_etf/strategy.json').read_text(encoding='utf-8'),
        encoding='utf-8',
    )
    dep_file = strat_root / 'online.local.json'
    dep_file.write_text(json.dumps({'enable_execution': False}), encoding='utf-8')

    settings = ConsoleSettings(
        strategy_root=str(strat_root),
        online_python=sys.executable,
    )
    monitor = SimpleNamespace(
        control_enabled=lambda: True,
        bound_group=lambda: 'g1',
        registration=lambda deadline: {'group_id': 'g1', 'registered': False, 'running': False},
    )
    admission = Admission(tmp_path / 'control')
    ctrl = StrategyControl(settings, monitor, admission, runs_root=tmp_path / 'runs')
    manifest = StrategyManifest(strat_dir, 'go_macd_etf', 'online')

    static, err = ctrl.inspect_static_deployment(manifest)
    assert static is None
    assert err is not None and 'WtPorter' in err

    op = OperationRequest(
        action='start',
        operation_id=uuid4(),
        group_id='g1',
        strategy='go_macd_etf',
    )
    with pytest.raises(Exception) as exc_info:
        ctrl.submit(op)
    assert getattr(exc_info.value, 'status_code', None) == 409
    assert exc_info.value.detail['code'] == 'wtgo_unavailable'


def test_v1_manifest_rejects_wtgo_runtime(tmp_path: Path) -> None:
    folder = tmp_path / 'bad_v1_go'
    folder.mkdir()
    (folder / 'run.py').write_text('# stub\n', encoding='utf-8')
    (folder / 'strategy.json').write_text(
        json.dumps(
            {
                'schema_version': 1,
                'id': 'bad_v1_go',
                'name': 'Bad V1 Go',
                'engine': 'cta',
                'runtime': 'wtgo',
                'online': {'instruments': ['SSE.ETF.510300']},
            }
        ),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='schema_version 2'):
        StrategyManifest(folder, 'bad_v1_go', 'online')


def _make_fake_online_runner_deps(tmp_path: Path, script_body: str, monkeypatch: pytest.MonkeyPatch):
    from contextlib import ExitStack
    from strategies.host.drivers import DriverSession
    from strategies.host.runner import HostHeartbeat, OnlineRunner

    bin_dir = tmp_path / 'wtgo_bin'
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake_bin = bin_dir / 'wtgo'
    fake_bin.write_text(f'#!{sys.executable}\n{script_body}', encoding='utf-8')
    fake_bin.chmod(0o755)
    sha = hashlib.sha256(fake_bin.read_bytes()).hexdigest()
    (bin_dir / 'manifest.json').write_text(
        json.dumps(
            {
                'schema': 1,
                'wtpy_abi_revision': EXPECTED_ABI_REVISION,
                'sha256': sha,
                'strategies': [{'name': 'macdcross'}],
            }
        ),
        encoding='utf-8',
    )
    monkeypatch.setenv('GUANHENG_WTGO_BIN', str(fake_bin))

    rt_dir = tmp_path / 'wt_rt'
    rt_dir.mkdir(parents=True, exist_ok=True)
    (rt_dir / 'manifest.json').write_text(json.dumps({'wtpy_abi_revision': 12}), encoding='utf-8')
    (rt_dir / porter_library_name('online')).write_bytes(b'online')
    monkeypatch.setenv('GUANHENG_WT_RUNTIME_DIR', str(rt_dir))

    private_dir = tmp_path / 'private'
    private_dir.mkdir(parents=True, exist_ok=True)
    generated_dir = private_dir / 'generated'
    generated_dir.mkdir(exist_ok=True)
    runs_root = tmp_path / 'runs'
    runs_root.mkdir(parents=True, exist_ok=True)
    sess_file = tmp_path / 'sessions.json'
    sess_file.write_text('{}', encoding='utf-8')
    comm_file = tmp_path / 'commodities.json'
    comm_file.write_text('{}', encoding='utf-8')
    cont_file = tmp_path / 'contracts.json'
    cont_file.write_text('{}', encoding='utf-8')
    trader_lib = tmp_path / 'libTraderQmtProxy.so'
    trader_lib.write_bytes(b'trader')

    class DummyAccountLock:
        def __init__(self) -> None:
            self.committed = False

        def commit_last_writer(self, **kwargs) -> None:
            self.committed = True

    class DummyDriver:
        name = 'qmt_proxy'

        def locate(self, dep_path: Path, dep_cfg: dict, key: str) -> Path:
            return Path(dep_cfg[key]).resolve()

        def trader_config_dict(self, session) -> dict:
            return {}

        def check_runtime_alive(self, session, timeout=None) -> None:
            pass

        def query_positions(self, session) -> dict:
            return {}

        def verify_strict_baseline(self, **kwargs) -> None:
            pass

        def channel_state(self, session) -> tuple[str, str | None]:
            return 'ready', None

        def allow_write(self, session, stop_requested=False) -> bool:
            return not stop_requested

        def close_local_channel(self, session) -> bool:
            tc = session.trader_channel
            return True if tc is None else tc.drain(timeout=2.0)

    driver = DummyDriver()
    run_id = 'a' * 32
    session = DriverSession(
        driver_name='qmt_proxy',
        run_id=run_id,
        strategy_id='go_macd_etf',
        group_id=None,
        writable=False,
        deployment_path=tmp_path / 'online.local.json',
        deployment={},
        state_root=tmp_path,
        storage_root=tmp_path / 'storage',
        calendar_file=tmp_path / 'cal.json',
        session_file=sess_file,
        client_path=tmp_path / 'client.json',
        proxy_config={},
        client_id='c1',
        expected={'active_trade_route': 'local_paper'},
        identity_digest='id1',
        process_generation='gen1',
        recovery_id='rec1',
        runtime_dir=private_dir,
        sdk=None,
        account_lock=DummyAccountLock(),
        changed=Event(),
        collection_enabled=False,
    )
    heartbeat = HostHeartbeat(
        run_id=run_id,
        runs_root=runs_root,
        state_db=private_dir / 'commands.sqlite',
        identity_digest='id1',
        execution_mode='local_paper',
        launch_source='cli',
    )
    heartbeat.bind_driver_session(driver, session)
    reader_session = SimpleNamespace(closing=lambda starting=False: False)
    runner = OnlineRunner(REPO_ROOT, driver=driver, exit_process=False)
    manifest = StrategyManifest(REPO_ROOT / 'strategies/wtgo_demos/go_macd_etf', 'go_macd_etf', 'online')
    market = {'storage_root': tmp_path / 'storage', 'period': 'm5'}
    return SimpleNamespace(
        runner=runner,
        manifest=manifest,
        session=session,
        heartbeat=heartbeat,
        reader_session=reader_session,
        private_dir=private_dir,
        generated_dir=generated_dir,
        commodities_path=comm_file,
        contracts_path=cont_file,
        market=market,
        trader_lib=trader_lib,
        run_id=run_id,
        exit_stack_cls=ExitStack,
    )


def test_run_wtgo_online_env_token_graceful_stop_and_strict_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_script = """
import json, os, socket, sys, time
from pathlib import Path

spec_path = Path(sys.argv[sys.argv.index('--spec') + 1])
spec = json.loads(spec_path.read_text(encoding='utf-8'))
token = os.environ.get('GUANHENG_WTGO_IPC_TOKEN', '')
assert token, 'missing GUANHENG_WTGO_IPC_TOKEN in env'
assert 'ipc_token' not in spec, 'ipc_token must not be written into gh-wtgo-online.json'
(spec_path.parent / 'observed.json').write_text(json.dumps({
    'has_token_env': bool(token),
    'token_in_spec': 'ipc_token' in spec,
    'trader_check_lib': spec.get('trader_check_lib', ''),
}), encoding='utf-8')

host, port = spec['ipc_addr'].split(':')
with socket.create_connection((host, int(port)), timeout=5.0) as s:
    rf = s.makefile('rb')
    def rpc(p):
        p['token'] = token
        s.sendall((json.dumps(p) + '\\n').encode('utf-8'))
        return json.loads(rf.readline().decode('utf-8'))
    assert rpc({'op': 'before_run', 'trader_state': 20261225})['ok'] is True
    dup = rpc({'op': 'before_run', 'trader_state': 20261225})
    assert dup['ok'] is False
    rpc({'op': 'event', 'event': 'init_ready', 'detail': ''})
    rpc({'op': 'event', 'event': 'running', 'detail': ''})
    stop_file = Path(spec['stop_request_file'])
    deadline = time.monotonic() + 5.0
    while not stop_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert stop_file.exists(), 'wtgo-stop.json was not written'
    rpc({'op': 'event', 'event': 'trader_drained', 'detail': 'true'})
"""
    ctx = _make_fake_online_runner_deps(tmp_path, fake_script, monkeypatch)
    members = [dict(ctx.manifest.resolve_settings(), instance_name='m1')]
    dep_cfg = {'trader_library': str(ctx.trader_lib)}
    with ctx.exit_stack_cls() as stack:
        ctx.runner._run_wtgo_online(
            manifest=ctx.manifest,
            manifests={'go_macd_etf': ctx.manifest},
            members=members,
            member_names=['m1'],
            dep_path=tmp_path / 'online.local.json',
            dep_cfg=dep_cfg,
            session=ctx.session,
            market=ctx.market,
            commodities_path=ctx.commodities_path,
            contracts_path=ctx.contracts_path,
            private_dir=ctx.private_dir,
            generated_dir=ctx.generated_dir,
            lot=100,
            writable=True,
            paper_channel=None,
            allocation_seeds=None,
            heartbeat=ctx.heartbeat,
            reader_session=ctx.reader_session,
            run_id=ctx.run_id,
            run_descriptor={},
            stack=stack,
            max_run_seconds=1.5,
        )
    obs = json.loads((ctx.private_dir / 'observed.json').read_text(encoding='utf-8'))
    assert obs['has_token_env'] is True
    assert obs['token_in_spec'] is False
    assert obs['trader_check_lib'].endswith('libTraderQmtProxy.so')
    assert ctx.session.account_lock.committed is True
    assert ctx.session.trader_channel.drain(timeout=0.5) is True

    # Missing trader_library in strict writable mode must raise.
    ctx2 = _make_fake_online_runner_deps(tmp_path / 'missing_trader', fake_script, monkeypatch)
    with ctx2.exit_stack_cls() as stack:
        with pytest.raises(ValueError, match='trader_library'):
            ctx2.runner._run_wtgo_online(
                manifest=ctx2.manifest,
                manifests={'go_macd_etf': ctx2.manifest},
                members=members,
                member_names=['m1'],
                dep_path=tmp_path / 'missing_trader/online.local.json',
                dep_cfg={},
                session=ctx2.session,
                market=ctx2.market,
                commodities_path=ctx2.commodities_path,
                contracts_path=ctx2.contracts_path,
                private_dir=ctx2.private_dir,
                generated_dir=ctx2.generated_dir,
                lot=100,
                writable=True,
                paper_channel=None,
                allocation_seeds=None,
                heartbeat=ctx2.heartbeat,
                reader_session=ctx2.reader_session,
                run_id=ctx2.run_id,
                run_descriptor={},
                stack=stack,
                max_run_seconds=0.2,
            )


def test_run_wtgo_online_nonzero_exit_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail_script = """
import json, os, socket, sys
from pathlib import Path

spec_path = Path(sys.argv[sys.argv.index('--spec') + 1])
spec = json.loads(spec_path.read_text(encoding='utf-8'))
token = os.environ['GUANHENG_WTGO_IPC_TOKEN']
host, port = spec['ipc_addr'].split(':')
with socket.create_connection((host, int(port)), timeout=5.0) as s:
    rf = s.makefile('rb')
    msg = {'token': token, 'op': 'event', 'event': 'error', 'detail': 'boom startup'}
    s.sendall((json.dumps(msg) + '\\n').encode('utf-8'))
    rf.readline()
sys.exit(7)
"""
    ctx = _make_fake_online_runner_deps(tmp_path, fail_script, monkeypatch)
    members = [dict(ctx.manifest.resolve_settings(), instance_name='m1')]
    with pytest.raises(RuntimeError, match='boom startup'):
        with ctx.exit_stack_cls() as stack:
            ctx.runner._run_wtgo_online(
                manifest=ctx.manifest,
                manifests={'go_macd_etf': ctx.manifest},
                members=members,
                member_names=['m1'],
                dep_path=tmp_path / 'online.local.json',
                dep_cfg={'trader_library': str(ctx.trader_lib)},
                session=ctx.session,
                market=ctx.market,
                commodities_path=ctx.commodities_path,
                contracts_path=ctx.contracts_path,
                private_dir=ctx.private_dir,
                generated_dir=ctx.generated_dir,
                lot=100,
                writable=False,
                paper_channel=None,
                allocation_seeds=None,
                heartbeat=ctx.heartbeat,
                reader_session=ctx.reader_session,
                run_id=ctx.run_id,
                run_descriptor={},
                stack=stack,
                max_run_seconds=2.0,
            )


def test_run_wtgo_backtest_streaming_capital_guard_and_replay_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import date
    from strategies.host.runner import BacktestRunner

    archive_root = tmp_path / 'archive'
    archive_root.mkdir()
    monkeypatch.setenv('GUANHENG_BACKTEST_ARCHIVE_ROOT', str(archive_root))

    fake_bin = tmp_path / 'wtgo'
    fake_bin.write_text(
        f"""#!{sys.executable}
import json, sys
from pathlib import Path

spec_path = Path(sys.argv[sys.argv.index('--spec') + 1])
spec = json.loads(spec_path.read_text(encoding='utf-8'))
print('stream-line-1', flush=True)
print('stream-line-2', flush=True)
out_dir = Path(spec['out_dir'])
strat_out = out_dir / spec['member']['instance_name']
strat_out.mkdir(parents=True, exist_ok=True)
(strat_out / 'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\\n20190102,0,0,0,0\\n', encoding='utf-8')
(strat_out / 'trades.csv').write_text('code,time,direct,action,price,qty,tag,fee,barno\\n', encoding='utf-8')
(out_dir / 'bt-spec-seen.json').write_text(json.dumps(spec), encoding='utf-8')
""",
        encoding='utf-8',
    )
    fake_bin.chmod(0o755)
    monkeypatch.setenv('GUANHENG_WTGO_BIN', str(fake_bin))

    rt_dir = tmp_path / 'wt_rt'
    rt_dir.mkdir()
    (rt_dir / 'manifest.json').write_text(json.dumps({'wtpy_abi_revision': 12}), encoding='utf-8')
    (rt_dir / porter_library_name('backtest')).write_bytes(b'bt')
    monkeypatch.setenv('GUANHENG_WT_RUNTIME_DIR', str(rt_dir))

    runner = BacktestRunner(REPO_ROOT)
    manifest = StrategyManifest(REPO_ROOT / 'strategies/wtgo_demos/go_dual_thrust_demo', 'go_dual_thrust_demo', 'backtest')
    resolved = manifest.resolve_settings()
    # Inject invalid bool/NaN-string capital values to verify safe guard skips them without crashing.
    resolved['parameters'] = dict(resolved['parameters'], initial_capital_cny=True, capital='nan')

    result = runner._run_wtgo_backtest(
        manifest=manifest,
        resolved=resolved,
        is_sample=True,
        start_dt=date(2019, 1, 2),
        end_dt=date(2019, 1, 8),
        parsed_overrides=None,
        slippage=None,
        deployment_path=None,
        market_data_config=None,
        record_trace=True,
    )
    captured = capsys.readouterr()
    assert 'stream-line-1' in captured.out
    assert 'stream-line-2' in captured.out
    out_dir = Path(result['output_dir'])
    seen = json.loads((out_dir / 'bt-spec-seen.json').read_text(encoding='utf-8'))
    assert 'initial_capital' not in seen
    assert (out_dir / 'replay-bars.json').is_file()


def test_go_online_ipc_idle_unauth_does_not_block_and_no_takeover() -> None:
    srv = GoOnlineIPCServer(on_event=lambda e, d: None, allow_write=lambda: True)
    host, port = srv.addr.split(':')
    try:
        with socket.create_connection((host, int(port)), timeout=2.0) as idle_sock:
            # Idle unauthenticated client must NOT block legitimate client.
            with socket.create_connection((host, int(port)), timeout=2.0) as auth_sock:
                rf = auth_sock.makefile('rb')
                auth_sock.sendall((json.dumps({'token': srv.token, 'op': 'allow_write'}) + '\n').encode('utf-8'))
                assert json.loads(rf.readline().decode('utf-8')) == {'ok': True, 'allow': True}
                assert srv.has_active_client() is True

                # If the idle connection now tries to authenticate with the same valid token, reject it.
                idle_rf = idle_sock.makefile('rb')
                idle_sock.sendall((json.dumps({'token': srv.token, 'op': 'allow_write'}) + '\n').encode('utf-8'))
                resp = json.loads(idle_rf.readline().decode('utf-8'))
                assert resp['ok'] is False
                assert 'bound' in resp['error']

            # After authenticated client disconnects, reconnect with same token is still rejected.
            with socket.create_connection((host, int(port)), timeout=2.0) as second_sock:
                rf2 = second_sock.makefile('rb')
                resp2 = json.loads(rf2.readline().decode('utf-8'))
                assert resp2['ok'] is False
                assert 'bound' in resp2['error']
    finally:
        srv.close()


def test_go_online_ipc_failed_before_run_is_one_shot() -> None:
    attempts = 0

    def failing_before_run(_st: int) -> None:
        nonlocal attempts
        attempts += 1
        raise RuntimeError('baseline mismatch')

    srv = GoOnlineIPCServer(
        on_event=lambda e, d: None,
        allow_write=lambda: True,
        on_before_run=failing_before_run,
    )
    host, port = srv.addr.split(':')
    try:
        with socket.create_connection((host, int(port)), timeout=2.0) as sock:
            rf = sock.makefile('rb')

            def rpc(payload: dict) -> dict:
                sock.sendall((json.dumps(payload) + '\n').encode('utf-8'))
                return json.loads(rf.readline().decode('utf-8'))

            first = rpc({'token': srv.token, 'op': 'before_run', 'trader_state': 1})
            assert first['ok'] is False and 'baseline mismatch' in first['error']
            second = rpc({'token': srv.token, 'op': 'before_run', 'trader_state': 1})
            assert second['ok'] is False and 'before_run already attempted' in second['error']
            assert attempts == 1
    finally:
        srv.close()


def test_run_wtgo_online_before_run_timeout_skips_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import strategies.host.runner as runner_mod

    fake_script = """
import json, os, socket, sys
from pathlib import Path

spec_path = Path(sys.argv[sys.argv.index('--spec') + 1])
spec = json.loads(spec_path.read_text(encoding='utf-8'))
token = os.environ['GUANHENG_WTGO_IPC_TOKEN']
host, port = spec['ipc_addr'].split(':')
with socket.create_connection((host, int(port)), timeout=5.0) as s:
    rf = s.makefile('rb')
    msg = {'token': token, 'op': 'before_run', 'trader_state': 20261225}
    s.sendall((json.dumps(msg) + '\\n').encode('utf-8'))
    resp = json.loads(rf.readline().decode('utf-8'))
    (spec_path.parent / 'before_run_resp.json').write_text(json.dumps(resp), encoding='utf-8')
    if not resp.get('ok'):
        sys.exit(3)
"""
    ctx = _make_fake_online_runner_deps(tmp_path, fake_script, monkeypatch)

    orig_query = ctx.runner.driver.query_positions
    ticks = {'n': 0}

    def slow_query(session):
        ticks['n'] += 1
        return orig_query(session)

    ctx.runner.driver.query_positions = slow_query

    real_monotonic = runner_mod.monotonic
    call_idx = {'i': 0}

    def fake_monotonic():
        # Advance clock past 20.0s budget only after query_positions runs.
        if ticks['n'] > 0:
            call_idx['i'] += 1
            return real_monotonic() + 25.0
        return real_monotonic()

    monkeypatch.setattr(runner_mod, 'monotonic', fake_monotonic)

    members = [dict(ctx.manifest.resolve_settings(), instance_name='m1')]
    with pytest.raises(RuntimeError):
        with ctx.exit_stack_cls() as stack:
            ctx.runner._run_wtgo_online(
                manifest=ctx.manifest,
                manifests={'go_macd_etf': ctx.manifest},
                members=members,
                member_names=['m1'],
                dep_path=tmp_path / 'online.local.json',
                dep_cfg={'trader_library': str(ctx.trader_lib)},
                session=ctx.session,
                market=ctx.market,
                commodities_path=ctx.commodities_path,
                contracts_path=ctx.contracts_path,
                private_dir=ctx.private_dir,
                generated_dir=ctx.generated_dir,
                lot=100,
                writable=True,
                paper_channel=None,
                allocation_seeds=None,
                heartbeat=ctx.heartbeat,
                reader_session=ctx.reader_session,
                run_id=ctx.run_id,
                run_descriptor={},
                stack=stack,
                max_run_seconds=2.0,
            )

    resp = json.loads((ctx.private_dir / 'before_run_resp.json').read_text(encoding='utf-8'))
    assert resp['ok'] is False
    assert '超时' in resp['error']
    assert ctx.session.account_lock.committed is False


def test_run_wtgo_backtest_idle_timeout_and_invalid_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date
    from strategies.host.runner import BacktestRunner

    archive_root = tmp_path / 'archive'
    archive_root.mkdir()
    monkeypatch.setenv('GUANHENG_BACKTEST_ARCHIVE_ROOT', str(archive_root))

    rt_dir = tmp_path / 'wt_rt'
    rt_dir.mkdir()
    (rt_dir / 'manifest.json').write_text(json.dumps({'wtpy_abi_revision': 12}), encoding='utf-8')
    (rt_dir / porter_library_name('backtest')).write_bytes(b'bt')
    monkeypatch.setenv('GUANHENG_WT_RUNTIME_DIR', str(rt_dir))

    runner = BacktestRunner(REPO_ROOT)
    manifest = StrategyManifest(REPO_ROOT / 'strategies/wtgo_demos/go_dual_thrust_demo', 'go_dual_thrust_demo', 'backtest')
    resolved = manifest.resolve_settings()

    # (a) Invalid timeout env value falls back cleanly without crashing.
    fast_bin = tmp_path / 'wtgo_fast'
    fast_bin.write_text(
        f"""#!{sys.executable}
import json, sys
from pathlib import Path
spec_path = Path(sys.argv[sys.argv.index('--spec') + 1])
spec = json.loads(spec_path.read_text(encoding='utf-8'))
native = Path(spec['out_dir']) / spec['member']['instance_name']
native.mkdir(parents=True, exist_ok=True)
(native / 'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\\n20190102,0,0,0,0\\n', encoding='utf-8')
(native / 'trades.csv').write_text('code,time,direct,action,price,qty,tag,fee,barno\\n', encoding='utf-8')
print('done', flush=True)
""",
        encoding='utf-8',
    )
    fast_bin.chmod(0o755)
    monkeypatch.setenv('GUANHENG_WTGO_BIN', str(fast_bin))
    monkeypatch.setenv('GUANHENG_WTGO_BACKTEST_IDLE_TIMEOUT_SEC', 'not-a-number')
    res_fast = runner._run_wtgo_backtest(
        manifest=manifest,
        resolved=resolved,
        is_sample=True,
        start_dt=date(2019, 1, 2),
        end_dt=date(2019, 1, 8),
        parsed_overrides=None,
        slippage=None,
        deployment_path=None,
        market_data_config=None,
        record_trace=False,
    )
    assert Path(res_fast['output_dir']).is_dir()

    # (b) Child emitting periodic lines past idle_timeout total duration succeeds.
    chatty_bin = tmp_path / 'wtgo_chatty'
    chatty_bin.write_text(
        f"""#!{sys.executable}
import json, sys, time
from pathlib import Path
spec_path = Path(sys.argv[sys.argv.index('--spec') + 1])
spec = json.loads(spec_path.read_text(encoding='utf-8'))
native = Path(spec['out_dir']) / spec['member']['instance_name']
native.mkdir(parents=True, exist_ok=True)
for i in range(6):
    print(f'tick {{i}}', flush=True)
    time.sleep(0.25)
(native / 'funds.csv').write_text('date,closeprofit,positionprofit,dynbalance,fee\\n20190102,0,0,0,0\\n', encoding='utf-8')
(native / 'trades.csv').write_text('code,time,direct,action,price,qty,tag,fee,barno\\n', encoding='utf-8')
""",
        encoding='utf-8',
    )
    chatty_bin.chmod(0o755)
    monkeypatch.setenv('GUANHENG_WTGO_BIN', str(chatty_bin))
    monkeypatch.setenv('GUANHENG_WTGO_BACKTEST_IDLE_TIMEOUT_SEC', '0.8')
    res_chatty = runner._run_wtgo_backtest(
        manifest=manifest,
        resolved=resolved,
        is_sample=True,
        start_dt=date(2019, 1, 2),
        end_dt=date(2019, 1, 8),
        parsed_overrides=None,
        slippage=None,
        deployment_path=None,
        market_data_config=None,
        record_trace=False,
    )
    assert Path(res_chatty['output_dir']).is_dir()

    # (c) Silent hanging child triggers idle TimeoutError.
    hang_bin = tmp_path / 'wtgo_hang'
    hang_bin.write_text(
        f"""#!{sys.executable}
import time
time.sleep(30)
""",
        encoding='utf-8',
    )
    hang_bin.chmod(0o755)
    monkeypatch.setenv('GUANHENG_WTGO_BIN', str(hang_bin))
    monkeypatch.setenv('GUANHENG_WTGO_BACKTEST_IDLE_TIMEOUT_SEC', '0.3')
    with pytest.raises(TimeoutError, match='无输出超时'):
        runner._run_wtgo_backtest(
            manifest=manifest,
            resolved=resolved,
            is_sample=True,
            start_dt=date(2019, 1, 2),
            end_dt=date(2019, 1, 8),
            parsed_overrides=None,
            slippage=None,
            deployment_path=None,
            market_data_config=None,
            record_trace=False,
        )


def test_backtest_jobs_availability_finds_conda_style_wtpy_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_root = tmp_path / 'archive'
    archive_root.mkdir()
    fake_bin = tmp_path / 'wtgo'
    fake_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    fake_bin.chmod(0o755)
    monkeypatch.setenv('GUANHENG_WTGO_BIN', str(fake_bin))
    monkeypatch.delenv('GUANHENG_WT_RUNTIME_DIR', raising=False)

    conda_env = tmp_path / 'conda_env'
    fake_py = conda_env / 'python'
    fake_py.parent.mkdir(parents=True)
    fake_py.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    fake_py.chmod(0o755)

    win_wrapper = conda_env / 'Lib' / 'site-packages' / 'wtpy' / 'wrapper' / 'x64'
    win_wrapper.mkdir(parents=True)
    (win_wrapper / 'manifest.json').write_text(json.dumps({'wtpy_abi_revision': 12}), encoding='utf-8')
    (win_wrapper / porter_library_name('backtest')).write_bytes(b'bt')

    settings = ConsoleSettings(
        strategy_root=str(REPO_ROOT / 'strategies'),
        backtest_archive_root=str(archive_root),
        backtest_python=str(fake_py),
    )
    jobs = BacktestJobs(settings)
    assert jobs.availability('go_dual_thrust_demo') is None


def test_wtpy_native_results_non_demo_missing_parameters_defaults_empty(tmp_path: Path) -> None:
    archive_root = tmp_path / 'archive'
    run_dir = archive_root / 'custom_no_params' / '20261225-120500-000001-abcdef012345'
    run_dir.mkdir(parents=True)
    _write_csv(
        run_dir / 'funds.csv',
        ['date', 'closeprofit', 'positionprofit', 'dynbalance', 'fee'],
        [['20240102', '0', '0', '0', '0']],
    )
    _write_csv(
        run_dir / 'trades.csv',
        ['code', 'time', 'direct', 'action', 'price', 'qty', 'tag', 'fee', 'barno'],
        [],
    )
    (run_dir / 'run-settings.json').write_text(
        json.dumps({'strategy': 'custom_no_params', 'engine': 'CTA'}),
        encoding='utf-8',
    )
    run_id = wtpy_native_results.identity(archive_root, run_dir)
    _item, detail, _ = wtpy_native_results.read(archive_root, run_dir, run_id, lambda: None)
    assert detail['provenance']['parameters'] == {}

    # Explicit non-dict parameters must still be rejected.
    for bad in ([], 'bad', None):
        (run_dir / 'run-settings.json').write_text(
            json.dumps({'strategy': 'custom_no_params', 'engine': 'CTA', 'parameters': bad}),
            encoding='utf-8',
        )
        with pytest.raises(ValueError, match='不符'):
            wtpy_native_results.read(archive_root, run_dir, run_id, lambda: None)


def test_verify_wtgo_binary_sha256_cache_and_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import strategies.host.wtgo_runtime as wrt_mod

    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    fake_bin = bin_dir / 'wtgo'
    content1 = b'#!/bin/sh\n# v1\nexit 0\n'
    fake_bin.write_bytes(content1)
    fake_bin.chmod(0o755)
    sha1 = hashlib.sha256(content1).hexdigest()
    manifest_path = bin_dir / 'manifest.json'
    manifest_path.write_text(
        json.dumps({
            'schema': 1,
            'wtpy_abi_revision': EXPECTED_ABI_REVISION,
            'sha256': sha1,
            'strategies': ['macdcross'],
        }),
        encoding='utf-8',
    )

    hash_calls = 0
    real_sha256 = wrt_mod.hashlib.sha256

    def counting_sha256(data=b''):
        nonlocal hash_calls
        hash_calls += 1
        return real_sha256(data)

    monkeypatch.setattr(wrt_mod.hashlib, 'sha256', counting_sha256)

    verify_wtgo_binary(fake_bin)
    assert hash_calls == 1

    # Second call with same mtime_ns and size must hit cache.
    verify_wtgo_binary(fake_bin)
    assert hash_calls == 1


    # Change content and size (or mtime) -> cache invalidates and recomputes.
    content2 = b'#!/bin/sh\n# v2-longer-content\nexit 0\n'
    fake_bin.write_bytes(content2)
    sha2 = hashlib.sha256(content2).hexdigest()
    hash_calls = 0
    manifest_path.write_text(
        json.dumps({
            'schema': 1,
            'wtpy_abi_revision': EXPECTED_ABI_REVISION,
            'sha256': sha2,
            'strategies': ['macdcross'],
        }),
        encoding='utf-8',
    )
    verify_wtgo_binary(fake_bin)
    assert hash_calls == 1


def test_backtest_observation_wtpy_detail_maps_value_error_to_422(tmp_path: Path) -> None:
    from guanheng_app.backtest_observation import ArchiveError, BacktestArchive

    archive_root = tmp_path / 'archive'
    run_dir = archive_root / 'bad_custom' / '20261225-120600-000001-abcdef012345'
    run_dir.mkdir(parents=True)
    _write_csv(
        run_dir / 'funds.csv',
        ['date', 'closeprofit', 'positionprofit', 'dynbalance', 'fee'],
        [['20240102', '0', '0', '0', '0']],
    )
    _write_csv(
        run_dir / 'trades.csv',
        ['code', 'time', 'direct', 'action', 'price', 'qty', 'tag', 'fee', 'barno'],
        [],
    )
    # Invalid parameters type (list) triggers ValueError inside wtpy_native_results.read.
    (run_dir / 'run-settings.json').write_text(
        json.dumps({'strategy': 'bad_custom', 'engine': 'CTA', 'parameters': ['invalid']}),
        encoding='utf-8',
    )
    run_id = wtpy_native_results.identity(archive_root, run_dir)
    obs = BacktestArchive(archive_root)
    with pytest.raises(ArchiveError) as exc_info:
        obs.wtpy(run_id, '0' * 64, float('inf'), offset=0, limit=10)
    assert exc_info.value.code == 422


def test_backtest_jobs_prepare_group_rejects_invalid_member_manifest_422(tmp_path: Path) -> None:
    from datetime import date
    from fastapi import HTTPException
    from guanheng_app.backtest_jobs import BacktestRequest

    settings = ConsoleSettings(
        strategy_root=str(REPO_ROOT / 'strategies'),
        backtest_archive_root=str(tmp_path / 'archive'),
        market_data_config='',
    )
    jobs = BacktestJobs(settings)
    jobs.groups = SimpleNamespace(
        rows=lambda: {
            'g-broken': {
                'strategy_id': 'dual_thrust_etf',
                'revision': 'r1',
                'definition': {
                    'name': 'Broken',
                    'strategy': 'dual_thrust_etf',
                    'members': [{'name': 'm2', 'strategy': 'nonexistent_member_xyz'}],
                },
            }
        }
    )
    req = BacktestRequest(
        strategy='dual_thrust_etf',
        group_id='g-broken',
        group_revision='r1',
        initial_capital=100000,
        start=date(2024, 1, 2),
        end=date(2024, 1, 5),
    )
    with pytest.raises(HTTPException) as exc_info:
        jobs._prepare_group(req)
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail['code'] == 'member_manifest_invalid'


def test_allocation_status_decision_waiting_then_evaluated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_script = """import json, os, socket, sys
from pathlib import Path

spec_path = Path(sys.argv[sys.argv.index('--spec') + 1])
spec = json.loads(spec_path.read_text(encoding='utf-8'))
token = os.environ['GUANHENG_WTGO_IPC_TOKEN']
host, port = spec['ipc_addr'].split(':')
with socket.create_connection((host, int(port)), timeout=5) as sock:
    rf = sock.makefile('rb')
    def rpc(payload):
        payload['token'] = token
        sock.sendall((json.dumps(payload) + '\\n').encode('utf-8'))
        return json.loads(rf.readline().decode('utf-8'))
    assert rpc({'op': 'before_run', 'trader_state': 0})['ok']
    assert rpc({'op': 'event', 'event': 'init_ready', 'detail': ''})['ok']
    assert rpc({'op': 'event', 'event': 'running', 'detail': ''})['ok']
    assert rpc({
        'op': 'alloc_report_turn',
        'member_id': 'm1',
        'trading_day': 20261225,
        'wt_time': 935,
        'bar_label': 202612250935,
        'price': 3.5,
        'target_shares': 100,
        'main_bars_ready': True,
    })['ok']
    stop_path = Path(spec['stop_request_file'])
    import time
    for _ in range(100):
        if stop_path.exists():
            break
        time.sleep(0.05)
"""
    ctx = _make_fake_online_runner_deps(tmp_path, fake_script, monkeypatch)
    assert ctx.heartbeat.report['decision'] == 'waiting'

    class FakePaperChannel:
        def state(self) -> int:
            return 20261225

        def get_position(self, code: str) -> int:
            return 0

        def submit_target(self, **kwargs) -> None:
            pass

    monkeypatch.setattr(
        'strategies.host.runner.AllocationBatchCoordinator.member_total_shares',
        lambda self, m_id: 0,
    )
    monkeypatch.setattr(
        'strategies.host.runner.AllocationBatchCoordinator.report_turn',
        lambda self, **kwargs: None,
    )
    members = [dict(ctx.manifest.resolve_settings(), instance_name='m1', instruments=['SSE.ETF.510300'])]
    with ctx.exit_stack_cls() as stack:
        ctx.runner._run_wtgo_online(
            manifest=ctx.manifest,
            manifests={'go_macd_etf': ctx.manifest},
            members=members,
            member_names=['m1'],
            dep_path=tmp_path / 'online.local.json',
            dep_cfg={},
            session=ctx.session,
            market=ctx.market,
            commodities_path=ctx.commodities_path,
            contracts_path=ctx.contracts_path,
            private_dir=ctx.private_dir,
            generated_dir=ctx.generated_dir,
            lot=100,
            writable=True,
            paper_channel=FakePaperChannel(),
            allocation_seeds=[('m1', 100000.0, 0)],
            heartbeat=ctx.heartbeat,
            reader_session=ctx.reader_session,
            run_id=ctx.run_id,
            run_descriptor={},
            stack=stack,
            max_run_seconds=1.0,
        )
    assert ctx.heartbeat.report['decision'] == 'evaluated'
