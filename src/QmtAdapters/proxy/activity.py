"""记录本代已认证的 RPC 活动，供私有管理器和公开汇总分别取样。"""
import json
import os
from pathlib import Path
from threading import Lock
from time import time_ns


# 操作名来自服务实现。公开汇总只包含读操作；心跳只推进客户端活动时刻。
READS = frozenset(('GetSnapshot', 'WatchTicks', 'QueryBars', 'QueryBarsBatch', 'QueryDailySuspensions', 'QueryTicks', 'QueryAdjustmentFactors',
                   'GetInstrument', 'ListInstruments', 'GetTradingDays', 'GetAccount', 'ListPositions', 'ListOrders',
                   'ListFills', 'WatchTradeReports'))


class Activity:
    def __init__(self):
        self.lock = Lock()       # 磁盘快照由发布线程写；RPC 热路径只更新内存。
        self.clients = {}       # 已认证 client_id -> 本代最后活动 UTC 毫秒、当前 RPC 流数。
        self.success = {}       # 操作 -> 最近一次成功查询/实际数据帧的 UTC 毫秒；初始缺项。

    def record(self, client, operation=None, stream_delta=0):
        with self.lock:
            now = time_ns() // 1_000_000
            row = self.clients.setdefault(client, dict(active_streams=0, last_seen_ms=None))
            row['active_streams'] += stream_delta
            row['last_seen_ms'] = now
            if operation in READS:
                self.success[operation] = now

    def snapshot(self):
        with self.lock:
            return dict(pid=os.getpid(), published_at_ms=time_ns() // 1_000_000,
                        clients={key: row.copy() for key, row in self.clients.items()},
                        last_success_ms=self.success.copy())


def read_activity(pair):
    """读取私有管理快照；调用者再核 PID、公有控制代和新鲜度，历史文件不证明在线。"""
    try:
        return json.loads((Path(pair)/'client-activity.json').read_bytes())
    except FileNotFoundError:
        return None
