"""用内存中的 Proxy 分页替身验证在线策略的只读历史通道。"""
from datetime import date, datetime
from pathlib import Path
import sys
from types import SimpleNamespace as Record
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'strategies' / 'strategy_v1_wtpy'))
from live_account import Broker, SHANGHAI


def midnight(day):
    return int(datetime(2024, 4, day, tzinfo=SHANGHAI).timestamp()) * 1000


def bar(day):
    return Record(start_ms=midnight(day), trading_day=20240400 + day,
                  open=3.1, high=3.4, low=2.9, close=3., volume=1500, amount=4612.)


def page(start, end, rows, *, token=b'', version='v1', gaps=()):
    return Record(bars=rows, info=Record(scanned=Record(start_ms=midnight(start), end_ms=midnight(end)),
                  next_page_token=token, gaps=gaps, source_version=version))


class HistoryReaderTest(unittest.TestCase):
    def setUp(self):
        self.broker = Broker.__new__(Broker)
        self.broker.timeout = 10
        self.calls = []
        self.broker.history_messages = Record(
            BAR_PERIOD_DAY=2, ADJUSTMENT_RAW=1, ADJUSTMENT_FORWARD_RATIO=4,
            QueryBarsRequest=lambda **kwargs: Record(
                query=Record(instrument=Record(), range=Record(), page_token=b''), **kwargs))

    def query(self, pages, adjustment='front_ratio'):
        def read(request, timeout):
            self.assertGreater(timeout, 0)
            q = request.query
            self.calls.append((q.instrument.stock_code, q.range.start_ms, q.range.end_ms, request.period,
                               request.adjustment, request.allow_download_if_missing, q.page_token))
            return next(source)
        source = iter(pages)
        self.broker.history = Record(QueryBars=read)
        return self.broker.daily_bars('510300.SH', date(2024, 4, 1), date(2024, 4, 4), adjustment)

    def test_read_only_versions_and_continuations(self):
        for adjustment, wire in [('front_ratio', 4), ('raw', 1)]:
            with self.subTest(adjustment=adjustment):
                self.calls.clear()
                version, rows = self.query([page(1, 2, [bar(1)], token=b'next'),
                                            page(2, 4, [bar(2), bar(3)])], adjustment)
                self.assertEqual((version, [b.trading_day for b in rows]), ('v1', [20240401, 20240402, 20240403]))
                self.assertEqual(self.calls, [('510300.SH', midnight(1), midnight(4), 2, wire, False, token)
                                               for token in (b'', b'next')])

    def test_partial_or_inconsistent_pages_fail(self):
        first = page(1, 2, [bar(1)], token=b'next')
        for invalid in [page(2, 4, [], version='v2'), page(2, 4, [], gaps=[Record()]),
                        page(3, 4, []), page(2, 3, []), page(2, 3, [], token=b'next'),
                        page(2, 4, [bar(3), bar(2)]), page(2, 4, [bar(1)])]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.query([first, invalid])

    def test_bad_time_and_market_values_fail(self):
        for attr, value in [('trading_day', 20240402), ('low', -1), ('open', float('nan')),
                            ('amount', float('inf')), ('start_ms', midnight(1) + 1)]:
            row = bar(1)
            setattr(row, attr, value)
            with self.subTest(attr=attr), self.assertRaises(ValueError):
                self.query([page(1, 4, [row])])

    def test_deadline_covers_all_pages(self):
        with patch('live_account.time.monotonic', side_effect=[0., 1., 11.]), self.assertRaises(TimeoutError):
            self.query([page(1, 2, [bar(1)], token=b'next')])
        self.assertEqual(len(self.calls), 1)

    def test_calendar_uses_inclusive_wire_range_and_both_exchanges(self):
        self.broker.reference_messages = Record(TradingDaysRequest=Record)
        calls = []
        def calendar(req, timeout):
            calls.append((req.exchange, req.first_day, req.last_day))
            return Record(days=[20240401, 20240402])
        self.broker.reference = Record(GetTradingDays=calendar)
        days = self.broker.trading_days(date(2024, 4, 1), date(2024, 4, 4))
        self.assertEqual(days, (date(2024, 4, 1), date(2024, 4, 2)))
        self.assertEqual(calls, [(e, 20240401, 20240403) for e in ('SH', 'SZ')])

    def test_calendar_rejects_drift_invalid_or_unsorted_days(self):
        self.broker.reference_messages = Record(TradingDaysRequest=Record)
        for days in ([20240401, 20240401], [20240402, 20240401], [20240402], [20240404]):
            self.broker.reference = Record(GetTradingDays=lambda req, timeout:
                Record(days=[20240401] if req.exchange == 'SH' else days))
            with self.subTest(days=days), self.assertRaises(ValueError):
                self.broker.trading_days(date(2024, 4, 1), date(2024, 4, 4))
