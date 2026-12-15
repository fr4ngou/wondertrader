"""用完整 Agent 帧预算压测历史分片、分页和不可分的单毫秒窗口。"""
from mock_terminal import CODE, OPEN, Frame

_COUNT = 12000
_DENSE = '510500.SH'


def install_history(terminal):
    """同样数量的合成 Tick 分别铺在连续毫秒和单一毫秒，保留其他模拟器入口。"""
    original = terminal.get_market_data_ex

    def history(**args):
        code, = args['stock_code']
        if args['period'] != 'tick' or code not in (CODE, _DENSE):
            return original(**args)
        if args['subscribe'] or args['fill_data']:
            raise AssertionError('expected readonly history')
        return {code: Frame([dict(terminal.tick, time=OPEN+(0 if code == _DENSE else i), volume=i+1)
                             for i in range(_COUNT)])}

    terminal.get_market_data_ex = history


def read_large_history(sdk):
    import grpc
    from qmt.proxy.v1 import history_pb2 as history

    req = history.QueryTicksRequest()
    req.query.instrument.stock_code = CODE
    req.query.range.start_ms, req.query.range.end_ms = OPEN, OPEN+_COUNT
    delivered, pages = 0, 0
    versions = set()
    while True:
        page = sdk.history.QueryTicks(req, timeout=sdk.timeout)
        versions.add(page.info.source_version)
        pages += 1
        for tick in page.ticks:
            if (tick.instrument.stock_code != CODE or tick.time_ms != OPEN+delivered
                    or tick.volume != (delivered+1)*100):
                raise ValueError('incorrect historical Tick identity, order or volume')
            delivered += 1
        if not page.info.next_page_token:
            break
        req.query.page_token = page.info.next_page_token
    if delivered != _COUNT or len(versions) != 1:
        raise ValueError('incomplete or inconsistent historical pages')

    req.query.ClearField('page_token')
    req.query.instrument.stock_code = _DENSE
    req.query.range.end_ms = OPEN+1
    try:
        sdk.history.QueryTicks(req, timeout=sdk.timeout)
    except grpc.RpcError as error:
        if error.code() != grpc.StatusCode.RESOURCE_EXHAUSTED:
            raise
    else:
        raise ValueError('oversized single-millisecond window unexpectedly succeeded')
    return dict(workload='history', status='OK', delivered=delivered, expected=_COUNT, pages=pages,
                unsplittable='RESOURCE_EXHAUSTED')
