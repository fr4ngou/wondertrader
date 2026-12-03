"""备用 PB 路径覆盖逐股缺口、闭市日、原值复用与凭证边界。"""

import json

import pytest

from guanheng_app.observation import ant_bse_pb
from guanheng_app.observation.source_errors import SourceFailure

DAY = '2024-12-27'
OLD = '920185.BJ'
NEW = '920799.BJ'
KEY = 'fixture-credential'
SOURCE = dict(id=ant_bse_pb.SOURCE_ID, kind=ant_bse_pb.KIND, url=ant_bse_pb.URL,
              symbols=[OLD, NEW], date_policy='cn-closed-day', history_from=DAY,
              overlap_days=3, tables=[ant_bse_pb.TABLE])


def response(rows):
    return dict(status='SUCCESS', results=[dict(url=ant_bse_pb.ENDPOINT,
        meta=dict(fields=['pb_lf', 'symbol', 'trading_day', 'pb_mrq']), data=rows)])


@pytest.mark.parametrize('symbol,day', [(NEW,'2024-12-26'),('600519.SH',DAY)])
def test_rejects_wrong_date_or_security(symbol, day):
    body = json.dumps(response([[2, symbol, day + ' 00:00:00', 1]]))
    with pytest.raises(SourceFailure, match='ant_pb_response_invalid'):
        ant_bse_pb._parse(body, DAY, {NEW})
