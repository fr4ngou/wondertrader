from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace as Obj
import sqlite3
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT/'apps/guanheng_manager'), str(ROOT/'src/QmtAdapters'),
                str(ROOT/'connectors/qmt_shm/agent')]

from agent.market import Source
from guanheng_manager.instrument_scope import catalogue
from proxy.exchange_calendar import calendar_version, configure_calendar, load_calendar
from scripts.qmt_calendar import export


def test_terminal_calendar_rollover(tmp_path):
    from proxy.generate import generate
    assert generate(tmp_path) == 0
    sys.path.insert(0, str(tmp_path))
    from proxy.paper import PaperBroker
    base = json.loads((ROOT/'src/QmtAdapters/proxy/readonly.example.json').read_bytes())
    version = calendar_version(base)
    new = dict(calendar_coverage={e:[20261201,20270131] for e in ('SH','SZ')},
               calendar_weekday_closures={e:[20270101] for e in ('SH','SZ')})
    path = tmp_path / '.manager/calendar.json'
    source = tmp_path / 'sample.json'
    source.write_text(json.dumps(new))
    updated = export(source, path, '合成日历')
    assert updated != version
    cfg = {'channel':dict(profile=base)}
    configure_calendar(cfg, tmp_path)
    assert calendar_version(base) == version
    broker = PaperBroker(sqlite3.connect(':memory:'), dict(cfg['channel']['profile'],paper_broker={}), None)
    stamp = int(datetime(2027,1,1,4,tzinfo=timezone.utc).timestamp()*1000)
    assert broker.day(stamp)[0] == 20261231
    agent = Source(None, base, {})
    assert agent.calendar(dict(exchange='SH', first_day=20270101, last_day=20270104,
                               calendar=dict(version=updated,bounds=new['calendar_coverage']['SH'],
                                             holidays=[20270101]))) == {'days':[20270104]}
    path.write_text(path.read_text().replace('20270101','20270104'))
    with pytest.raises(ValueError):
        load_calendar(path)

    # Without .manager/calendar.json, profile calendar still populates runtime_calendar.
    profile_cfg = {'channel': dict(profile=base)}
    configure_calendar(profile_cfg, tmp_path / 'no-manager')
    assert profile_cfg['calendar_version'] == version
    assert profile_cfg['runtime_calendar']['version'] == version
    assert profile_cfg['runtime_calendar']['calendar_coverage'] == base['calendar_coverage']
    assert profile_cfg['runtime_calendar']['calendar_weekday_closures'] == base['calendar_weekday_closures']


def test_scope_rejects_version_mixing():
    def row(code, first, last=0):
        return Obj(instrument=Obj(stock_code=code), name=code, product_type='ETF',
                   listing_day=first, delisting_day=last)

    class Pages:
        version = 'a'*64

        def ListInstruments(self, query, timeout):
            if query.page_token:
                return Obj(instrument_version=self.version, instruments=[row('159915.SZ',20250101)],
                           next_page_token=b'')
            return Obj(instrument_version='a'*64, instruments=[row('510300.SH',20270101),
                        row('510050.SH',20240101,20260101)], next_page_token=b'b')

    pages = Pages()
    rows, version, excluded = catalogue(pages, Obj, 20261211)
    assert version == pages.version and set(rows['SZSE']) == {'159915'}
    assert excluded == {'510300.SH':'before_listing','510050.SH':'after_delisting'}
    pages.version = 'b'*64
    with pytest.raises(ValueError):
        catalogue(pages, Obj, 20261211)


def test_writer_stop_does_not_close_reused_handles():
    from unittest.mock import Mock, call
    from guanheng_manager.writer import WindowsWriter

    writer = WindowsWriter.__new__(WindowsWriter)
    writer.job, writer.process, writer.pid = 9, 7, 3
    writer.kernel = Mock()
    writer.kernel.WaitForSingleObject.return_value = 258
    with pytest.raises(RuntimeError, match='无法核实'):
        writer.stop()
    writer.stop()
    assert not writer.alive()
    assert writer.kernel.CloseHandle.call_args_list == [call(9), call(7)]


def test_legacy_writer_exit_requires_positive_evidence():
    from unittest.mock import Mock, patch
    from manager import setup

    with patch.object(setup, 'os', name='posix') as platform:
        platform.name = 'posix'
        platform.kill.side_effect = PermissionError()
        assert not setup._legacy_writer_exited(11)
        platform.kill.side_effect = ProcessLookupError()
        assert setup._legacy_writer_exited(11)
    kernel = Mock()
    kernel.OpenProcess.return_value = 0x100000001
    with patch.object(setup, 'os') as platform, patch('ctypes.WinDLL', create=True, return_value=kernel):
        platform.name = 'nt'
        for result in (0, 258, 0xffffffff):
            kernel.WaitForSingleObject.return_value = result
            assert setup._legacy_writer_exited(11) == (result == 0)
        assert kernel.CloseHandle.call_count == 3
