"""破净口径、交易日预热、板块缓存与原归档合约回归。"""
from datetime import date, timedelta
import pytest
from pydantic import ValidationError

from guanheng_app.observation import breaknet
from guanheng_app.observation.contracts import SeriesQuery, ObservationError


def test_stock_threshold_denominator_and_market_segments():
    fields = ['date','code','pbMRQ']
    rows = [["2026-11-20", code, pb] for code, pb in [
        ('sh.600000','0.8'),('sz.000001','1'),('sh.601000','-0.2'),('sh.603000',''),
        ('sz.300001','0.5'),('sz.301001','101'),('sz.302001','2'),('sh.688001','0.9'),
        ('sh.689009','0.2'),('sh.900001','0.3')]]
    raw = breaknet.stock_day(fields, rows, '2026-11-20')
    result = breaknet.project([raw], 'main,chinext')[0]
    assert (raw['main_universe'], raw['main_valid'], raw['main_broken']) == (4,2,1)
    assert (result['sample_count'], result['broken_count'], result['ratio']) == (5,2,40)
    assert result['missing_count'] == result['excluded_count'] == 1
    assert raw['star_broken'] == 1
    assert set(raw) <= breaknet.definition()['field_schema'].keys()
    assert set(result) <= breaknet.definition()['field_schema'].keys()
    with pytest.raises(ObservationError):
        breaknet.stock_day(fields, rows+rows[:1], '2026-11-20')
    with pytest.raises(ObservationError):
        breaknet.stock_day(fields, [['2026-11-20','sh.600000','nan']], '2026-11-20')


def test_five_actual_sessions_warmup_and_unknown_gap():
    dates = ['2026-11-13','2026-11-16','2026-11-17','2026-11-18','2026-11-19','2026-11-20','2026-11-23']
    rows = [dict(breaknet.empty_day(day), main_valid=100, main_universe=100, main_broken=i+10)
            for i, day in enumerate(dates)]
    result = breaknet.project(rows, 'main')
    assert all(r['change5'] is None for r in result[:5])
    assert result[5]['change5'] == pytest.approx(5)
    assert result[6]['change5'] == pytest.approx(5)
    rows[3]['main_valid'] = None
    result = breaknet.project(rows, 'main')
    assert result[3]['ratio'] is None
    assert result[5]['change5'] is result[6]['change5'] is None
    calendar = [dict(date=day,is_open=1) for day in dates]
    padded = breaknet.calendar_rows(rows[:3]+rows[4:], calendar)
    assert len(padded) == 7 and padded[3]['main_valid'] is None
    assert breaknet.project(padded,'main')[6]['change5'] is None


def test_query_normalizes_and_rejects_empty_duplicate_or_unknown_segments():
    assert SeriesQuery(metric_id=breaknet.METRIC).segments == 'main'
    assert SeriesQuery(metric_id=breaknet.METRIC,segments='star,main').segments == 'main,star'
    for value in ('', 'main,main', 'other', 'main,'):
        with pytest.raises(ValidationError):SeriesQuery(metric_id=breaknet.METRIC,segments=value)


def test_reader_cache_and_pagination_keep_selected_denominator_and_warmup(tmp_path):
    from guanheng_app.observation.simple_store import SimpleObservationReader, SimpleStore
    store = SimpleStore(tmp_path)
    reader = SimpleObservationReader(store)
    rows = [dict(breaknet.empty_day((date(2026,11,1)+timedelta(days=i)).isoformat()),
                 main_valid=10,main_broken=2+i,main_universe=10,
                 star_valid=90,star_broken=1,star_universe=90) for i in range(6)]
    definition = breaknet.definition()
    store.write_dataset(breaknet.METRIC, rows)
    item = dict(dataset_id=breaknet.METRIC, dataset_version=None)
    main = reader.derived(item,definition,SeriesQuery(metric_id=breaknet.METRIC))
    combined = reader.derived(item,definition,SeriesQuery(metric_id=breaknet.METRIC,segments='main,star'))
    assert main[-1]['ratio'] == 70
    assert combined[-1]['ratio'] == 8
    assert combined[-1]['change5'] == 5
    assert reader.derived(item,definition,SeriesQuery(metric_id=breaknet.METRIC))[-1]['ratio'] == 70
