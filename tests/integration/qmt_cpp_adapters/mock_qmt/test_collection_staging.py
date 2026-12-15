"""完整的原生 DSB 应按日直接发布，读取一次性迭代器也须校验顺序。"""
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from .test_collection import CODE, Files, SHANGHAI, expected_recent
from proxy.collection_archive import Bar, PERIODS, index, label, publish_day


def test_complete_native_staging_needs_no_history_query(tmp_path):
    stage, final = tmp_path / 'stage', tmp_path / 'published'
    stage.mkdir()
    day = 20261209
    (stage / 'marker.ini').write_text(f'[markers]\nSD0930={day}\n')
    start = datetime(2026, 12, 9, tzinfo=SHANGHAI)
    codec, source = Files(), Mock()
    source.query.side_effect = AssertionError('本地已齐，不应补数')
    expected = {}
    for period, (directory, native_period) in PERIODS.items():
        path = Path('his') / directory / 'SSE' / '510300.dsb'
        stamps = expected_recent([day], period, start, start + timedelta(days=1))
        rows = [Bar(date=day, time=label(t, period)[1], open=1, high=3, low=1, close=2, vol=10, money=20)
                for t in stamps]
        assert rows
        expected[path] = b''.join(map(bytes, rows))
        codec.publish(stage / path, [Bar(date=20261208), *rows, Bar(date=20261210)], native_period)
    result = publish_day(codec, source, stage, final, day, [CODE])
    source.query.assert_not_called()
    assert result['state'] == 'published' and not result['source_versions']
    assert set(result['finished']) == {f'{CODE}/{period}' for period in ('m1', 'm5', 'd1')}
    for path, payload in expected.items():
        assert (final / path).read_bytes() == payload


@pytest.mark.parametrize('times', [(2, 1), (1, 1)])
def test_index_rejects_unordered_and_duplicate_labels(times):
    with pytest.raises(ValueError, match='乱序或重复'):
        index((Bar(date=20261209, time=t) for t in times), 'm1')
