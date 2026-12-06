"""观衡按启动配置只读采集器发布的账户批次。"""
from datetime import datetime, timezone
from pathlib import Path

from .account_projection import DATATYPES, FIELD_MAP, integer, require, unknown
from .contracts.account import AccountField, AccountGroupV3, AccountOverviewV3, AccountRow, ProxyAccountSource
from .published_json import read_published

# 允许采集器错过一轮和遇到完整查询截止，避免长期显示停止前的数据为本轮结果。
MAX_AGE_SECONDS = 45
ERRORS = {
    'PERMISSION_DENIED': '当前客户端未获此账户查询授权',
    'UNAVAILABLE': 'QMT Proxy 或 Agent 未连接',
    'DEADLINE_EXCEEDED': '本轮查询超时',
    'INVALID_OBSERVATION': '来源、分页或字段校验失败',
}


def observe_proxy_account(filename, deadline):
    """返回配置的来源及查询原时点。进程停止或源异常按组降级。"""
    now = datetime.now(timezone.utc)
    source = None
    result = dict(status='unavailable', runtime_state='starting' if filename else 'unconfigured',
                  observed_at=now.isoformat(), trade_date=unknown('券商交易日暂不可核实'))
    reason = '等待 QMT Proxy 首轮账户采集' if filename else '尚未配置 QMT Proxy 账户采集'
    groups = {kind: AccountGroupV3(datatype=kind, status='unavailable', reason=reason) for kind in DATATYPES}
    try:
        frame = read_published(Path(filename), deadline) if filename else None
    except FileNotFoundError:
        frame = None
    if frame is not None:
        require(frame['schema'] == 'guanheng.qmt-proxy-account.v1' and integer(frame['revision'], 1))
        source = ProxyAccountSource(scope_id=frame['scope'], environment=frame['environment'])
        published = datetime.fromtimestamp(frame['published_ms']/1000, timezone.utc)
        # 本次请求可能恰好跨越原子发布时点，以读到文件后的时间作比较。
        now = datetime.now(timezone.utc)
        result['observed_at'] = now.isoformat()
        require(published <= now)
        stale = (now-published).total_seconds() > MAX_AGE_SECONDS
        result['runtime_state'] = 'faulted' if stale else 'ready'
        days = []
        for kind, group in groups.items():
            group.source = source
            batch = frame['groups'][kind]
            if stale or 'error' in batch:
                group.reason = ('QMT Proxy 账户采集快照已超时' if stale else
                                ERRORS.get(batch['error'], '本轮 QMT Proxy 查询失败'))
                continue
            received = datetime.fromtimestamp(batch['received_ms']/1000, timezone.utc)
            require(received <= published and len(batch['rows']) <= 4096)
            allowed = FIELD_MAP[kind].keys() | ({'market_value'} if kind == 'account' else
                                                {'direction'} if kind == 'position' else set())
            rows = [AccountRow(identity=row['identity'], fields={
                key: unknown() if row['fields'].get(key) is None else
                AccountField(availability='present', value=row['fields'][key]) for key in sorted(allowed)
            }) for row in batch['rows']]
            groups[kind] = AccountGroupV3(datatype=kind, status='complete', rows=rows, source=source,
                                          received_at=received.isoformat(), published_at=published.isoformat(),
                                          revision=frame['revision'])
            days.append(batch['trading_day'])
        if len(days) == len(DATATYPES) and len(set(days)) == 1:
            result.update(status='complete', trade_date=AccountField(availability='present', value=days[0]))
            reason = 'QMT Proxy 账户查询完成'
        elif days:
            result['status'] = 'partial'
            reason = ('查询跨越券商交易日；可用批次保留各自查询时间' if len(set(days)) > 1
                      else 'QMT Proxy 部分账户查询已完成')
        else:
            reason = ('QMT Proxy 账户采集已超时' if stale else '本轮 QMT Proxy 账户数据不可用')
    return AccountOverviewV3(**result, groups=groups, reason=reason)
