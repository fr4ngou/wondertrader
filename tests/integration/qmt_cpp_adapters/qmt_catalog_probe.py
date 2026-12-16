# -*- coding: ascii -*-
"""Standalone read-only model for QMT's embedded Python. Use a stopped test model.

Print only sector coverage and public instrument metadata. No account, subscription,
order, filesystem, network or Proxy API is used. Run once, then stop the model.
"""
import collections
import datetime as dt
import json
import re


def init(ContextInfo):
    ContextInfo.catalog_checked = False


def after_init(ContextInfo):
    if getattr(ContextInfo, 'catalog_checked', False):
        return
    ContextInfo.catalog_checked = True
    detail = (getattr(ContextInfo, 'get_instrument_detail', None)
              or getattr(ContextInfo, 'get_instrumentdetail', None))
    print('catalog detail=%s' % bool(detail))
    for code in ('000001.SZ', '600000.SH', '510300.SH', '159915.SZ'):
        try:
            row = detail(code)
            print('catalog %s %s' % (code, [(key, row.get(key)) for key in
                  ('InstrumentID', 'ExchangeID', 'ProductType', 'OpenDate', 'ExpireDate', 'PriceTick')]))
        except Exception as error:
            print('catalog %s %s' % (code, type(error).__name__))
    seen = set()
    for name in ('\u6caa\u6df1A\u80a1', '\u6caa\u6df1ETF'):
        try:
            rows = ContextInfo.get_stock_list_in_sector(name)
            groups = collections.Counter(code[:2] for code in rows
                                         if isinstance(code, str) and re.fullmatch(r'[0-9]{6}\.(SH|SZ)', code))
            print('catalog %s %s n=%d prefixes=%s' % (name, type(rows).__name__, len(rows), sorted(groups.items())))
            issues = collections.Counter()
            invalid_dates = collections.Counter()
            samples = {}
            for code in sorted(set(rows)):
                row, field = None, 'detail'
                try:
                    if code in seen:
                        issues['overlap'] += 1
                    seen.add(code)
                    row = detail(code)
                    field = 'identity'
                    if row.get('InstrumentID') != code[:6] or row.get('ExchangeID') != code[-2:]:
                        raise ValueError()
                    field = 'ProductType'
                    if row.get(field) not in (None, -1):
                        raise ValueError()
                    for field in ('OpenDate', 'ExpireDate'):
                        date = row.get(field)
                        if date and str(date) not in ('0', '99999999'):
                            text = str(date)
                            if len(text) != 8 or not text.isdigit():
                                raise ValueError()
                            dt.datetime(int(text[:4]), int(text[4:6]), int(text[6:]))
                    field = 'PriceTick'
                    if row.get(field) and float(row[field]) < 0:
                        raise ValueError()
                    field = 'InstrumentName'
                    json.dumps(row.get(field), ensure_ascii=False).encode('utf8')
                    field = 'suspended'
                    if callable(getattr(ContextInfo, 'is_suspended_stock', None)):
                        try:
                            ContextInfo.is_suspended_stock(code, 1)
                        except (AttributeError, NotImplementedError, RuntimeError, TypeError):
                            pass
                except Exception as exc:
                    key = field + '/' + type(exc).__name__
                    issues[key] += 1
                    if field in ('OpenDate', 'ExpireDate'):
                        invalid_dates[str(row.get(field))[:12]] += 1
                    if key not in samples:
                        samples[key] = (code, str(row.get(field))[:35] if isinstance(row, dict) else '-')
            print('catalog %s issues=%s examples=%s' % (name, dict(issues), samples))
            if invalid_dates:
                print('catalog invalid dates distinct=%d common=%s range=%s' %
                      (len(invalid_dates), invalid_dates.most_common(6),
                       (min(invalid_dates), max(invalid_dates))))
        except Exception as error:
            print('catalog %s %s' % (name, type(error).__name__))


def handlebar(ContextInfo):
    if not getattr(ContextInfo, 'catalog_checked', False):
        after_init(ContextInfo)
