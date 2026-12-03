from datetime import date, timedelta
from statistics import fmean, pstdev

import pytest

from guanheng_app.observation.market_structure import SMALL, STAR, calculate, definition


def days(count):
    return [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(count)]


def test_small_cap_ignores_prior_volume_in_recent_window_and_marks_first_event():
    dates = days(31)
    price = [100] * 25 + [103] * 6
    benchmark = [100] * 31
    amounts = [100] * 20 + [80] * 11
    rows = calculate(SMALL, dates, price, benchmark, amounts=amounts)
    assert rows[23]['event_state'] is None
    assert rows[24]['amount_ratio'] == 0.8
    assert rows[25]['amount_ratio'] == pytest.approx(80 / 99)
    assert rows[25]['event_code'] == 1
    assert rows[26]['event_code'] == 0
    assert rows[30]['event_state'] == 0
    assert set(rows[-1]) <= definition(SMALL)['field_schema'].keys()


def test_star_score_uses_three_equal_zscores_and_a_gap_breaks_the_window():
    dates = days(280)
    stocks = {day: dict(top5_pct=40 + i % 7, median_return_pct=i % 11 - 5, sample_count=5000)
              for i, day in enumerate(dates)}
    price = [100 + i + i % 13 for i in range(len(dates))]
    benchmark = [100 + i for i in range(len(dates))]
    rows = calculate(STAR, dates, price, benchmark, stocks=stocks)
    def score(field):
        sample = [row[field] for row in rows[-252:]]
        return (sample[-1] - fmean(sample)) / pstdev(sample)
    assert rows[270]['score'] is None
    assert rows[-1]['score'] == pytest.approx(fmean(score(field) for field in
                                                  ('top5_pct', 'median_return_pct', 'relative_pp')))
    assert set(rows[-1]) <= definition(STAR)['field_schema'].keys()
    del stocks[dates[80]]
    rows = calculate(STAR, dates, price, benchmark, stocks=stocks)
    assert rows[-1]['score'] is None and rows[-1]['event_code'] is None


def test_star_retains_qualified_history_when_provider_changes():
    dates = days(280)
    stocks = {day: dict(top5_pct=40 + i % 7, median_return_pct=i % 11 - 5,
                       sample_count=5000, provider='BigQuant' if i < 279 else 'QMT')
              for i, day in enumerate(dates)}
    price = [100 + i + i % 13 for i in range(len(dates))]
    benchmark = [100 + i for i in range(len(dates))]
    switched = calculate(STAR, dates, price, benchmark, stocks=stocks)
    stocks[dates[-1]]['provider'] = 'BigQuant'
    same_provider = calculate(STAR, dates, price, benchmark, stocks=stocks)
    assert switched[-1]['score'] == same_provider[-1]['score']
    assert switched[-1]['concentration_z'] == same_provider[-1]['concentration_z']
    assert switched[-1]['event_code'] == same_provider[-1]['event_code']
    assert switched[-1]['stock_provider'] == 'QMT'
