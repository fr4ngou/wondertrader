"""Read a complete, single-version instrument catalogue before opening a Writer."""
from contextlib import closing
from datetime import datetime
import re
from zoneinfo import ZoneInfo

from .connections import runtime, verify_runtime_role


def catalogue(reference, request, day):
    from proxy.collection_profile import STOCK_OR_ETF
    contracts = {'SSE': {}, 'SZSE': {}}
    skipped, seen, tokens = {}, set(), set()
    token, version = b'', None
    while True:
        page = reference.ListInstruments(request(page_size=512, page_token=token), timeout=60)
        if version is None:
            version = page.instrument_version
        if not re.fullmatch('[0-9a-f]{64}', version) or page.instrument_version != version:
            raise ValueError('证券目录版本在读取过程中变化')
        for item in page.instruments:
            symbol = item.instrument.stock_code
            if (not STOCK_OR_ETF.fullmatch(symbol) or symbol in seen or
                    item.product_type not in ('STOCK','ETF')):
                raise ValueError('全推证券名称、类型或唯一性校验失败')
            seen.add(symbol)
            if item.listing_day and item.listing_day > day:
                skipped[symbol] = 'before_listing'
                continue
            if item.delisting_day and item.delisting_day < day:
                skipped[symbol] = 'after_delisting'
                continue
            exchange = 'SSE' if symbol.endswith('.SH') else 'SZSE'
            code = symbol[:6]
            contracts[exchange][code] = dict(code=code, exchg=exchange, name=item.name or code,
                                              product='ETF' if item.product_type == 'ETF' else 'STK')
        token = page.next_page_token
        if not token:
            break
        if token in tokens or not page.instruments or len(seen) > 100000:
            raise ValueError('证券目录分页异常')
        tokens.add(token)
    return contracts, version, skipped


def verified_scope(cfg, day, calendar):
    from qmt.proxy.v1.reference_pb2 import ListInstrumentsRequest
    from sdk.python_client import Client
    info = runtime(cfg['client_config'], cfg['client_stubs'])
    verify_runtime_role(info, 'fullpush')
    if not info.get('agent_ready') or info.get('calendar_version') != calendar['version']:
        raise ValueError('全推 Agent 未就绪，或日历版本与观衡不一致')
    # ListInstruments 只返回当前目录，禁止把今天的成分倒填成历史日清单。
    shanghai = ZoneInfo('Asia/Shanghai')
    observed = datetime.fromtimestamp(int(info.get('server_time_ms') or 0) / 1000, shanghai)
    if observed.strftime('%Y%m%d') != str(day):
        raise ValueError('全推网关日期与采集日期不符')
    with closing(Client(cfg['client_config'])) as sdk:
        result = catalogue(sdk.reference, ListInstrumentsRequest, day)
    if datetime.now(shanghai).strftime('%Y%m%d') != str(day):
        raise ValueError('读取证券目录时已经跨日')
    return result
