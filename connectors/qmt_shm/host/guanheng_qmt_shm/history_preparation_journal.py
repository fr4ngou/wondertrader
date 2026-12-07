"""补齐复用同一bound Journal；已派发中断永远按未知结果保留。"""
import time
from guanheng_qmt_shm_agent.history_preparation import OPERATION, require_live, now_ms
from guanheng_qmt_shm_agent.read_capabilities import FULL_TICK
from .bound import MAX_METADATA_BYTES
from .bound_journal import BoundReadJournal
from .journal import JournalFull


class HistoryPreparationJournal(BoundReadJournal):
    def __init__(self, *args, clock, **kwargs):
        self.preparation_clock = clock
        self._shared_quotes = FULL_TICK in kwargs['read_profile']['read_operations']
        self._quote_next = True
        self._read_slots = kwargs['read_profile']['control_profile']['max_pending_calls']
        self.preparation_scope = kwargs['read_profile']['operation_profiles'][OPERATION]['limits']
        super().__init__(*args, **kwargs)

    def _bound_lane_capacities(self):
        quote_bytes = self.max_request_bytes + self.max_result_bytes + MAX_METADATA_BYTES
        # 按原控制并发额度划分容量，至少给历史请求留一份完整额度。
        reserve = min(self._read_slots, self.max_records - 1, self.max_journal_bytes // quote_bytes - 1)
        if not self._shared_quotes or not reserve:
            return {}
        return {
            'quote': (reserve, reserve * quote_bytes),
            'history': (self.max_records - reserve, self.max_journal_bytes - reserve * quote_bytes),
        }

    def _check_bound_capacity(self, db, operation, reservation):
        capacities = self._bound_lane_capacities()
        if not capacities:
            return super()._check_bound_capacity(db, operation, reservation)
        is_quote = operation == FULL_TICK
        maximum_rows, maximum_bytes = capacities['quote' if is_quote else 'history']
        count, used = db.execute('''SELECT COUNT(*), COALESCE(SUM(reserved_bytes),0)
            FROM read_operations WHERE (operation_id=?)=?''', (FULL_TICK, is_quote)).fetchone()
        if count >= maximum_rows or used + reservation > maximum_bytes:
            raise JournalFull('communication Journal admission capacity exhausted')
        # 旧版历史记录可能跨过新额度，仍受整个账本的原上界约束。
        super()._check_bound_capacity(db, operation, reservation)

    def _next_queued_bound(self, db):
        if not self._shared_quotes:
            return super()._next_queued_bound(db)
        # 收完一批才能再派发。两类都等待时交替领取，类内保持原顺序。
        row = db.execute('''SELECT request_id,operation_id,body,expires_at,admitted_binding
            FROM read_operations WHERE state='queued'
            ORDER BY (operation_id=?) != ?, seq LIMIT 1''', (FULL_TICK, self._quote_next)).fetchone()
        if row is not None:
            self._quote_next = row[1] != FULL_TICK
        return row

    def _admit_new_bound(self, request, queue_timeout_ms):
        if request['operation_id'] == OPERATION:
            remaining = require_live(request['arguments'], self.preparation_scope, self.preparation_clock)
            return time.time() + min(queue_timeout_ms, remaining) / 1000
        return super()._admit_new_bound(request, queue_timeout_ms)

    def _queued_bound_failure(self, request):
        if request['operation_id'] == OPERATION and now_ms(self.preparation_clock) >= request['arguments']['deadline_ms']:
            return 'preparation_not_executed'
        return super()._queued_bound_failure(request)

    def _interrupted_result(self, rid, operation, code):
        if operation == OPERATION:
            # 只准原领取前的三项事实授未执行；其余中断原因保守保持未知。
            code = ('preparation_not_executed' if code in
                ('queue_timeout', 'source_binding_changed', 'preparation_not_executed') else 'preparation_unknown')
            result = super()._interrupted_result(rid, operation, code)
            result['error_message'] = ('历史补齐结果未知；保留原ID，先回读核查，禁止自动重试'
                if code == 'preparation_unknown' else '历史补齐在派发前结束，未执行下载')
            return result
        return super()._interrupted_result(rid, operation, code)
