"""两种迅投交易日接口、合法回调时机和缺失历史的来源边界。"""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'src/QmtAdapters'))
from agent.market import Source, SourceFault, calendar_date


class Dates:
    def __init__(self):
        self.calls = []
        self.days = ['20240102','20240103','20240104','20240105']

    def get_trading_dates(self, *args):
        self.calls.append(args)
        return self.days


class TestCalendar(unittest.TestCase):
    def setUp(self):
        self.context = Dates()
        self.profile = dict(operations=['GetTradingDays'],calendar_coverage={'SH':[20240101,20240107]},
                            calendar_weekday_closures={'SH':[20240101]})
        self.src = Source(self.context,self.profile,{})

    def query(self, first=20240101, last=20240107):
        return self.src.call('GetTradingDays',dict(exchange='SH', first_day=first, last_day=last))['days']

    def test_known_formats(self):
        for value in ('20240102', 20240102, 1704124800000, '2024-01-02', '20240102000000'):
            self.assertEqual(calendar_date(value),20240102)
        with self.assertRaises(SourceFault):
            calendar_date('unknown')

    def test_frozen_calendar_without_strptime(self):
        with patch.dict(sys.modules, {'_strptime': None}):
            for stamp in ('2024-01-02', '20240102235959', 20240102000000, 1704124800000, '20240102'):
                self.assertEqual(calendar_date(stamp), 20240102)
            self.assertEqual(calendar_date('2024-02-29'), 20240229)
            for stamp in ('2024-02-30', '20240230000000', '20240102250000',
                          '20240102126000', '20240102125960'):
                with self.assertRaises(ValueError):
                    calendar_date(stamp)
            self.src.api['get_trading_calendar'] = lambda *args: ['2024-01-02', '20240103093000']
            self.assertEqual(self.query(20240102, 20240103), [20240102, 20240103])

    def test_native_calendar_is_preferred(self):
        self.src.api['get_trading_calendar'] = lambda *args: [1704124800000, '20240103']
        self.assertEqual(self.query(20240102,20240103),[20240102,20240103])
        self.assertEqual(self.context.calls,[])

    def test_after_init_or_first_bar_required_once(self):
        with self.assertRaisesRegex(SourceFault,'FAILED_PRECONDITION'):
            self.query()
        self.src.prepare_index_calendar(self.context,'handlebar')
        self.src.prepare_index_calendar(self.context,'handlebar')
        self.assertEqual(self.context.calls,[('000001.SH','20240101','20240107',7,'1d')])
        self.assertEqual(self.query(),[20240102,20240103,20240104,20240105])
        self.assertEqual(self.query(20240106,20240107),[])

    def test_empty_after_init_retried_during_handlebar_and_missing_day_fails(self):
        self.context.days = []
        self.src.prepare_index_calendar(self.context,'after_init')
        self.context.days = ['20240102','20240104','20240105']
        self.src.prepare_index_calendar(self.context,'handlebar')
        self.assertEqual(len(self.context.calls),2)
        self.src.api['get_trading_calendar'] = lambda *args: []
        with self.assertRaisesRegex(SourceFault,'FAILED_PRECONDITION'):
            self.query()
        self.assertEqual(self.query(20240104,20240105),[20240104,20240105])
