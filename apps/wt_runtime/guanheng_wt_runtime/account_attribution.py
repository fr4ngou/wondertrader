"""原Native归属回调的值边界；账本由ASA拥有，命令继续由原WT/Host拥有。"""
from __future__ import annotations

import ctypes as C
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import logging
import math
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, localcontext
import sys
from threading import RLock, local
from time import monotonic, perf_counter
from pathlib import Path
from traceback import extract_tb
from uuid import UUID, NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo


class AttributionError(RuntimeError):
    """有限原因码；失败保留原Native责任，不产生补发命令。"""


# 原件已经提交收件库，来源回调可以继续；归属由原收件重放。
_BROKER_PROJECTION_DEFERRED = object()


def _exception_diagnostic(error):
    """仅保留本地异常类型、固定原因和调用位置。"""
    from .account_allocation import AllocationError
    reason = None
    if type(error) in (AllocationError, AttributionError):
        reason = str(error)
    elif type(error) is TimeoutError and error.args == ('allocation_deadline',):
        reason = 'allocation_deadline'
    return {'exception_type': type(error).__name__, 'reason': reason,
            'frames': [{'file': Path(row.filename).name, 'function': row.name, 'line': row.lineno}
                       for row in extract_tb(error.__traceback__, limit=-16)]}


def _need(value, reason):
    if not value:
        raise AttributionError(reason)


class NativeEvent(C.Structure):
    """GhAttributionEventV1；指针仅由Native拥有，回调返回前完整复制。"""
    _pack_ = 8
    _fields_ = [
        ('size', C.c_uint32),  # 本结构字节数，严格核验ABI1布局。
        ('version', C.c_uint32),  # 独立归属ABI版本，固定1。
        ('kind', C.c_uint32),  # 原11类事件阶段，不能当金融总状态。
        ('thread_role', C.c_uint32),  # 1策略ctx、2执行owner、3原I/O worker。
        ('epoch', C.c_uint64),  # 原ctx代际；非ctx阶段可以为0。
        ('remaining_ms', C.c_uint64),  # 原阶段剩余毫秒；0表示该阶段未单独给D。
        ('json_bytes', C.c_uint32),  # 原UTF8字节数，最多2MiB，不含NUL。
        ('reserved', C.c_uint32),  # ABI1固定0。
        ('json_utf8', C.c_void_p),  # Native借用指针，跨回调使用前必须复制。
    ]


class NativeReply(C.Structure):
    """GhAttributionReplyV1；初值拒绝，成功完成持久动作后才明确答复。"""
    _pack_ = 8
    _fields_ = [
        ('size', C.c_uint32),  # 本结构大小，ABI1为24字节。
        ('version', C.c_uint32),  # 回复版本固定1。
        ('decision', C.c_int32),  # 0确认/允许，1仅authorize暂缓，-1失败。
        ('reserved', C.c_uint32),  # ABI1固定0。
        ('authorized_quantity', C.c_double),  # authorize整数份数，其余事件固定0。
    ]


NativeCallback = C.CFUNCTYPE(C.c_int32, C.POINTER(NativeEvent), C.POINTER(NativeReply), C.c_void_p)


@dataclass(frozen=True)
class AttributionEvent:
    kind: int  # 原Native阶段1至11。
    thread_role: int  # 原回调线程角色；不授跨线程ctx权限。
    epoch: int  # 原ctx epoch，不作为跨重启持久身份。
    body: dict  # 本次完整复制、已严格解析的JSON；handler同步拥有，不引用Native。
    raw: bytes  # 完整原UTF8正文，用于保存原接收证明；不输出整段私有配置。
    sha256: str  # 原事件正文SHA；Source证明另取body原source_sha256。
    deadline: float  # 单调绝对截止，复制/解析/handler共享且不得刷新。


def _pairs(values):
    result = {}
    for key, value in values:
        _need(key not in result, 'duplicate_json_key')
        result[key] = value
    return result


def _invalid_constant(value):
    raise AttributionError('nonfinite_json')


def _validate_tree(body):
    pending = [(body, 0)]
    while pending:
        value, depth = pending.pop()
        _need(depth <= 24, 'attribution_json_depth')
        if type(value) is float:
            _need(math.isfinite(value), 'nonfinite_json')
        elif type(value) is dict:
            pending.extend((child, depth + 1) for child in value.values())
        elif type(value) is list:
            pending.extend((child, depth + 1) for child in value)


class AttributionBridge:
    """同配置线程注册一次，持有callback至全部原worker回收。

    handler(event)同步返回：authorize为允许的整数份数（0表示暂缓），
    其余阶段返回None。handler不得重入Native控制/交易API，不执行Source网络读取。
    callback_seconds为声明的本地持久回调资源预算；有原阶段D时取二者较早值。
    本对象不调用下单/撤单、不维护第二份订单队列或归属数据库。
    """

    def __init__(self, handler, *, callback_seconds, clock=monotonic):
        _need(callable(handler) and callable(clock), 'callback_handler')
        _need(type(callback_seconds) in (int, float) and math.isfinite(callback_seconds)
              and callback_seconds > 0, 'callback_budget')
        self._handler, self._clock, self._seconds = handler, clock, callback_seconds
        self._callback = NativeCallback(self._receive)
        self._runtime = None
        self._failure = None
        self._failure_diagnostic = None
        self._borrow = local()
        self._owner = None

    def bind_owner(self, owner):
        """仅由同次CtaRuntime装配绑定；不创建另一把金融租约。"""
        _need(self._owner is None and callable(getattr(owner, 'financial_borrowed', None)), 'attribution_owner')
        self._owner = owner

    @property
    def callback_active(self):
        """仅当前真实Native回调线程的同步借用；不能跨线程保存。"""
        return bool(getattr(self._borrow, 'active', False))

    def owner_check(self):
        """借用原Runtime账户租约；配置/退出后及普通后台线程均无账本写权限。"""
        _need(self._owner is not None and self._owner.financial_borrowed(), 'attribution_owner_not_borrowed')

    @property
    def failure(self):
        """最近原异常供受控owner诊断；不把异常或源正文自动打印。"""
        return self._failure

    @property
    def failure_diagnostic(self):
        """原回调阶段、原异常及失败原因落账结果，供进程结束时写入私有收据。"""
        return self._failure_diagnostic

    def register(self, runtime):
        """原run前向已核SHA的Runtime DLL注册；其负责传给同次Managed/Standard。"""
        _need(self._runtime is None, 'callback_already_registered')
        version = getattr(runtime, 'gh_cta_attribution_abi_version', None)
        layout = getattr(runtime, 'gh_cta_attribution_layout', None)
        configure = getattr(runtime, 'gh_cta_attribution_configure', None)
        _need(version is not None and layout is not None and configure is not None, 'attribution_capability')
        version.argtypes, version.restype = [], C.c_uint32
        layout.argtypes, layout.restype = [C.c_uint32], C.c_uint64
        _need(version() == 1 and layout(1) == C.sizeof(NativeEvent)
              and layout(2) == C.sizeof(NativeReply), 'attribution_layout')
        configure.argtypes, configure.restype = [NativeCallback, C.c_void_p], C.c_int32
        _need(configure(self._callback, None) == 0, 'attribution_registration')
        self._runtime = runtime  # 原运行体/回调一并保留至进程owner正常回收。

    def _receive(self, event_pointer, reply_pointer, user):
        previous_borrow = self.callback_active
        started = self._clock()
        phase = 'validate_header'
        kind = role = remaining_ms = event_sha256 = deadline = None
        try:
            _need(not previous_borrow, 'attribution_callback_reentry')
            _need(bool(event_pointer) and bool(reply_pointer), 'attribution_pointer')
            header, reply = event_pointer.contents, reply_pointer.contents
            _need(reply.size == C.sizeof(NativeReply) and reply.version == 1
                  and reply.reserved == 0, 'attribution_reply_layout')
            reply.decision, reply.authorized_quantity = -1, 0
            _need(header.size == C.sizeof(NativeEvent) and header.version == 1
                  and header.reserved == 0 and 1 <= header.kind <= 12
                  and header.thread_role in (1, 2, 3), 'attribution_event_layout')
            _need((header.kind == 1 and header.thread_role == 1 and header.epoch > 0)
                  or (header.kind in (2, 3, 4, 5, 10, 12) and header.thread_role == 2)
                  or (header.kind in (6, 7, 8, 9, 11) and header.thread_role in (2, 3)),
                  'attribution_thread_role')
            _need(header.kind not in (7, 8, 9, 12) or header.remaining_ms > 0, 'attribution_original_deadline')
            kind, role, remaining_ms = header.kind, header.thread_role, header.remaining_ms
            phase = 'decode_event'
            seconds = min(self._seconds, remaining_ms / 1000) if remaining_ms else self._seconds
            deadline = started + seconds
            _need(0 < header.json_bytes <= 2 * 1024 * 1024 and bool(header.json_utf8), 'attribution_body_size')
            raw = C.string_at(header.json_utf8, header.json_bytes)
            body = json.loads(raw.decode('utf-8'), object_pairs_hook=_pairs, parse_constant=_invalid_constant)
            _need(type(body) is dict, 'attribution_body_type')
            _validate_tree(body)
            event_sha256 = hashlib.sha256(raw).hexdigest()
            _need(self._clock() < deadline, 'attribution_deadline')
            event = AttributionEvent(kind, role, header.epoch, body, raw, event_sha256, deadline)
            self._borrow.active = True
            phase = 'handle_event'
            quantity = self._handler(event)
            phase = 'validate_reply'
            if quantity is _BROKER_PROJECTION_DEFERRED:
                _need(header.kind in (8, 9, 12) and self._clock() < started + remaining_ms / 1000,
                      'attribution_deadline')
                reply.decision = 0
                return 0
            _need(self._clock() < deadline, 'attribution_deadline')
            if header.kind == 4:
                requested = body.get('requested_quantity')
                _need(type(requested) in (int, float) and math.isfinite(requested)
                      and requested > 0 and requested == int(requested), 'attribution_requested_quantity')
                _need(type(quantity) is int and 0 <= quantity <= requested, 'attribution_authorized_quantity')
                _need(body.get('side') in ('buy', 'sell') and
                      (body['side'] == 'sell' or quantity % 100 == 0), 'attribution_authorized_lot')
                reply.decision, reply.authorized_quantity = (0, quantity) if quantity else (1, 0)
            else:
                _need(quantity is None, 'attribution_notification_reply')
                reply.decision = 0
            return 0
        except BaseException as error:
            self._failure = error
            recording_error = getattr(error, '_attribution_recording_error', None)
            self._failure_diagnostic = dict(
                phase=phase, event_kind=kind, thread_role=role, event_sha256=event_sha256,
                remaining_ms=remaining_ms, elapsed_ms=round((self._clock()-started)*1000, 3),
                budget_ms=None if deadline is None else round((deadline-started)*1000, 3),
                exception=_exception_diagnostic(error),
                recording_failure=None if recording_error is None else _exception_diagnostic(recording_error))
            return -1  # C ABI不抛异常；原Native保留UUID/责任并关闭后继写入。
        finally:
            self._borrow.active = previous_borrow


class AttributionCoordinator:
    """同步连接原Native事件与唯一ASA；不连接Source、不持有第二份金融账。

    fee_bound(symbol,side,quantity,price)由部署者提供已声明的整组费用上界；
    settlement_day(ISO交易日)由已核交易日历提供，不能用自然日加一天。
    ctx在完整目标setter前调用prepare_intent，回调只消费这些已备值及ASA快照。
    所有原Source事实先保存ASA inbox，再应用；合法O先于D的终态保留待续。
    """

    def __init__(self, allocation, *, control_id, account_scope_sha256, strategy_ids,
                 fee_bound, settlement_day, clock=monotonic, utcnow=lambda: datetime.now(timezone.utc),
                 trading_day_qualified=None, account_observation_day=None, execution_scale=1.0,
                 configured_universes=None, broker_query_observation=None):
        _need(type(control_id) is str and str(UUID(control_id)) == control_id, 'attribution_control')
        _need(type(account_scope_sha256) is str and len(account_scope_sha256) == 64
              and all(c in '0123456789abcdef' for c in account_scope_sha256), 'attribution_account_scope')
        _need(type(strategy_ids) is tuple and bool(strategy_ids)
              and len(set(strategy_ids)) == len(strategy_ids), 'attribution_strategies')
        _need(callable(fee_bound) and callable(settlement_day), 'attribution_fact_providers')
        _need(account_observation_day is None or callable(account_observation_day), 'attribution_fact_providers')
        self.allocation, self.strategy_ids = allocation, strategy_ids
        self._configured_universes = configured_universes  # 固定seed的每策略执行池，用于装配时核对。
        _need(type(execution_scale) in (int, float) and math.isfinite(execution_scale)
              and execution_scale > 0, 'attribution_execution_scale')
        self._execution_scale = float(execution_scale)  # 与原Local配置同源的数量倍数。
        self._control, self._scope = control_id, account_scope_sha256
        self._fee_bound, self._settlement = fee_bound, settlement_day
        self._clock, self._utcnow = clock, utcnow
        self._broker_query_observation = broker_query_observation  # 生产使用现有后台日志队列。
        self._lock, self._metadata, self._plan = RLock(), {}, None
        self._target_prices = {}  # 从本次策略setter到原WT完整合并提交的共同报价。
        self._internal_waiting = {}  # 对向归属未完成的证券及可重评原因。
        self._seen_strategies, self._merged, self._armed = set(), {}, False
        self._native_targets = {}  # 原Local保留的每证券原目标。全量提交中省略的证券不授新准入。
        self._has_commit = False  # 本代两份策略意图齐备后收到过原WT全量提交。
        self._execution_targets = {}  # 本轮在Local按其配置倍数取整后的标准ETF目标。
        self._account_fingerprint, self._last_mutating_fill_ms = None, 0
        self._retry_broker_projection = False  # 已收件的投影超时，原委托等待账本追平。
        self._sell_restore_pending = {}  # 重启时待恢复的活跃卖单，每个原委托保留最新状态。
        self._broker_projection_needs_account = False  # 重放完成后先核对账户再恢复授权。
        self._reconcile_pending = True  # 首次接管先重放收件，正常热读复用已核账户版本。
        self._qualified_account = None  # 最近通过对账的P/A来源与券商委托变化版本。
        self._order_revision = 0  # 实际卖单冻结依据改变时撤销本轮快读资格。
        self._inbox_cursor = 0  # 原inbox分页水位，仅观察调度；unknown原件不阻塞后页。
        self._order_sources = {}  # 当前原O投影，原始每次证明保存在唯一ASA inbox。
        self._trading_day_qualified = trading_day_qualified
        self._account_observation_day = account_observation_day  # 官方日历按实际P/A接收上海日选择最近已开市日。
        self._authorizations = {}  # 仅保存原Local预览到紧接group的同次准入值；没有金融占款/命令状态。

    def _identity(self, *parts):
        return str(uuid5(NAMESPACE_URL, json.dumps((self._scope, *parts), sort_keys=True, separators=(',', ':'))))

    def _enter(self, deadline):
        _need(self._lock.acquire(timeout=max(0, deadline-self._clock())), 'attribution_deadline')
        if self._clock() >= deadline:
            self._lock.release()
            raise AttributionError('attribution_deadline')

    def verify_profile_targets(self, targets):
        """实际profile输出执行证券池与分账初始化材料核同。"""
        if self._configured_universes is not None:
            actual = {strategy_id: frozenset(symbols) for strategy_id, symbols in targets.items()}
            _need(actual == self._configured_universes, 'shared_account_profile_universe')

    def view(self, strategy_id, *, deadline):
        return self.allocation.view(strategy_id, deadline=deadline)

    def strategy_state(self, strategy_id, *, deadline):
        return self.allocation.strategy_state(strategy_id, deadline=deadline)

    def load_strategy_state(self, strategy_id, key, *, deadline):
        return self.allocation.load_strategy_state(strategy_id, key, deadline=deadline)

    def commit_strategy_state(self, strategy_id, update, *, deadline):
        return self.allocation.commit_strategy_state(strategy_id, update, deadline=deadline)

    def restore_strategy_target(self, strategy_id, key, *, deadline):
        return self.allocation.recovery_target(strategy_id, key, deadline=deadline)

    def strategy_history(self, strategy_id, *, deadline):
        return self.allocation.strategy_history(strategy_id, deadline=deadline)

    def close(self, deadline):
        return self.allocation.close(deadline)

    def observe_context(self, context, *, deadline, max_age_seconds):
        """仅Managed借用内读取原完整P/A，核同D及O冻结后更新ASA/T+1。

        返回None为已核同；明确等待原因只影响本轮策略决策。原账户事实及策略
        归属继续分别保存，不能把旧P/新A或未覆盖实际D的观察用于释放买入责任。
        """
        from .account_allocation import AccountSnapshot, AllocationError, OwnedPosition, SellReservation
        broker = context.broker_observation()
        if not broker.positions_known or not broker.account_known:
            return 'account_observation_unknown'
        now_ms = self._utcnow().timestamp()*1000
        received = (broker.position_received_ms, broker.account_received_ms)
        if any(t is None or not t <= now_ms < t+max_age_seconds*1000 for t in received):
            return 'account_observation_stale'
        if min(received) < self._last_mutating_fill_ms:
            return 'account_observation_before_actual_fill'
        received_day = datetime.fromtimestamp(min(received)/1000, timezone.utc).astimezone(ZoneInfo('Asia/Shanghai')).date().isoformat()
        day = received_day if self._account_observation_day is None else self._account_observation_day(received_day)
        if day is None:
            return 'account_observation_day_unqualified'
        _need(type(day) is str and date.fromisoformat(day).isoformat() == day and day <= received_day,
              'attribution_account_observation_day')
        if self._trading_day_qualified is not None and not self._trading_day_qualified(day):
            return 'account_trading_day_unqualified'
        account_key = (broker.position_revision, broker.account_revision, received, day)
        if (not self._reconcile_pending and not self._broker_projection_needs_account
                and self._qualified_account ==
                (account_key, self._order_revision, self._last_mutating_fill_ms)):
            return None
        self._enter(deadline)
        try:
            if self._reconcile_pending:
                try:
                    self.replay_pending(deadline=deadline)
                except TimeoutError as error:
                    if not self._retry_broker_projection or error.args != ('allocation_deadline',):
                        raise
                    return 'account_broker_projection_pending'
            if self._retry_broker_projection:
                return 'account_broker_projection_pending'
            if min(received) < self._last_mutating_fill_ms:
                return 'account_observation_before_actual_fill'
            account_body = asdict(broker)
            account_body.pop('published_epoch_ms')  # 展示副本发布不生成一份新的券商P/A。
            fingerprint = hashlib.sha256(json.dumps((self._control, day, account_body, self._order_sources), sort_keys=True,
                separators=(',', ':'), allow_nan=False).encode()).hexdigest()
            if fingerprint == self._account_fingerprint:
                self._qualified_account = (account_key, self._order_revision, self._last_mutating_fill_ms)
                self._broker_projection_needs_account = False
                return None
            positions = []
            for row in broker.positions:
                _need(row.is_long, 'attribution_short_position')
                positions.append(OwnedPosition(row.symbol, self._quantity(row.quantity), self._quantity(row.sellable)))
            reservations = []
            for tag, source in self._order_sources.items():
                if source['side'] != 'sell' or source['terminal'] or not source['remaining_quantity']:
                    continue
                command = self.allocation.lookup_prepared(tag, deadline=deadline)
                if command is not None:
                    reservations.append(SellReservation(command.command_id,
                        self._quantity(source['remaining_quantity']), source['source_sha256']))
            prior = self.strategy_state(self.strategy_ids[0], deadline=deadline)
            available = self._source_available_cap(repr(broker.available))
            snapshot = AccountSnapshot(prior.account_revision+1, day, available, tuple(positions), fingerprint, tuple(reservations))
            try:
                self.allocation.observe_account(snapshot, deadline=deadline)
            except AllocationError as error:
                if error.reason in ('account_position_mismatch', 'account_sellable_mismatch',
                                    'account_freeze_unbound', 'account_future_day', 'account_stale'):
                    return error.reason
                raise
            self._account_fingerprint = fingerprint
            self._qualified_account = (account_key, self._order_revision, self._last_mutating_fill_ms)
            self._broker_projection_needs_account = False
            return None
        finally:
            self._lock.release()

    def prepare_intent(self, strategy_id, epoch, *, source_sha256, known_at,
                       buy_price_caps, common_prices, strategy_state=None, recovery_target=None, deadline):
        """原ctx setter前保存本轮不可变元数据；同策略只保留最新借用epoch。"""
        _need(strategy_id in self.strategy_ids and type(epoch) is int and epoch > 0, 'attribution_intent')
        _need(type(buy_price_caps) is dict and type(common_prices) is tuple, 'attribution_intent')
        self._enter(deadline)
        try:
            self._metadata[strategy_id] = (epoch, source_sha256, known_at, dict(buy_price_caps), common_prices,
                                           strategy_state, recovery_target)
        finally:
            self._lock.release()

    @staticmethod
    def _quantity(value):
        _need(type(value) in (int, float) and math.isfinite(value) and value >= 0
              and value == int(value), 'attribution_quantity')
        return int(value)

    @staticmethod
    def _price(value):
        _need(type(value) is str, 'attribution_price')
        result = Decimal(value)
        _need(result.is_finite() and result > 0, 'attribution_price')
        return result

    @staticmethod
    def _source_precision(value, quantum):
        """校验原double及可证明尾差；不改变来源正文与SHA。"""
        _need(type(value) is str and 0 < len(value) <= 128, 'source_cash_precision_unproven')
        number = Decimal(value)
        _need(number.is_finite(), 'source_cash_precision_unproven')
        binary = float(number)
        _need(math.isfinite(binary), 'source_cash_precision_unproven')
        epsilon = 4 * sys.float_info.epsilon * abs(binary)
        step = Decimal(quantum)
        _need(epsilon < float(step)/4, 'source_cash_precision_unproven')
        return number, step, Decimal.from_float(epsilon)

    @staticmethod
    def _source_decimal(value, quantum):
        """成交价、成交额等经济事实只收敛可证明的double尾差，实际离档值仍待核。"""
        number, step, epsilon = AttributionCoordinator._source_precision(value, quantum)
        with localcontext() as context:
            context.prec = 64
            normalized = number.quantize(step, rounding=ROUND_HALF_UP)
            _need(abs(number-normalized) <= epsilon, 'source_cash_precision_unproven')
        return normalized

    @staticmethod
    def _source_available_cap(value):
        """券商可用余额只作可买上限，一律向下取分；原余额证据及策略现金保持。"""
        number, step, _ = AttributionCoordinator._source_precision(value, '.01')
        _need(number >= 0, 'source_cash_precision_unproven')
        with localcontext() as context:
            context.prec = 64
            return number.quantize(step, rounding=ROUND_DOWN)

    def _group(self, body):
        _need(type(body.get('instance_id')) is str and body['instance_id'], 'attribution_group')
        generation, group = body.get('native_generation'), body.get('group_id')
        _need(type(generation) is int and generation > 0 and type(group) is int and group > 0, 'attribution_group')
        return f"{self._control}:{body['instance_id']}:{generation}:{group}"

    @staticmethod
    def _wt_identity(body):
        # 原mapper为owned提供稳定原user_tag；缺身份保留原事实，禁止靠revision猜。
        tag = body.get('user_tag')
        _need(type(tag) is str and bool(tag), 'attribution_wt_identity_missing')
        return tag

    def refresh_internal(self, read_prices, *, deadline):
        """合格账户观察后的自然调度只复查待结转证券。"""
        if not self._internal_waiting:
            return
        self._enter(deadline)
        try:
            if self._armed and self._internal_waiting and self._can_settle_internal():
                self._current_plan(deadline, read_prices(tuple(self._internal_waiting)))
        finally:
            self._lock.release()

    def _can_settle_internal(self):
        # 预览到bind之间仍归原计划。实际成交或冻结变化后，等最新券商观察核同。
        return (not self._authorizations and not self._broker_projection_needs_account
                and self._qualified_account is not None
                and self._qualified_account[1:] == (self._order_revision, self._last_mutating_fill_ms))

    def _current_plan(self, deadline, prices=()):
        intents = self.allocation.current_targets(deadline=deadline)
        observations = {sid: self.allocation.view(sid, deadline=deadline) for sid in self.strategy_ids}
        # 已绑定组、成交、占款或WT目标变化后重评。原意图继续提供策略归属和买入上界。
        fingerprint = repr((intents, tuple((sid, v.positions, v.pending_groups, v.ledger_cash_cny,
                            v.reserved_cash_cny, v.unknown_fee_count) for sid, v in observations.items()),
                            tuple(sorted(self._execution_targets.items()))))
        if not self._can_settle_internal():
            prices = ()
        price_key = tuple(sorted((p.symbol, p.price_cny, p.qualified, p.participants,
            tuple(datetime.fromisoformat(p.known_at.replace('Z','+00:00')) >=
                  datetime.fromisoformat(intents[sid].known_at.replace('Z','+00:00'))
                  for sid in p.participants if intents.get(sid) is not None)) for p in prices))
        if (self._plan is None or self._plan[0] != fingerprint
                or (self._plan[2] != price_key and any(
                    self._internal_waiting.get(price.symbol) not in (None, 'internal_pending_group')
                    for price in prices))):
            # 同一目标可经其他目标后再次出现；每次重新生效都要建立新计划，
            # 历史同形计划的剩余份额仍用于核对原组，不能替代当前计划。
            previous_plan_id = None if self._plan is None else self._plan[1]
            plan_id = self._identity(self._control, 'plan', previous_plan_id, fingerprint)
            result = self.allocation.plan(plan_id, prices, deadline=deadline,
                                          execution_targets=self._execution_targets)
            self._plan = fingerprint, result.plan_id, price_key
            self._internal_waiting = {symbol: reason for symbol, reason in result.blocked_reasons.items()
                                      if reason != 'pending_group'}
        return self._plan[1]

    def _accept_execution_targets(self, deadline):
        # 原生提交携带风控、过滤、路由后的目标。这里只确认支持的策略范围和Local账户数量单位。
        self._armed = False
        if not self._has_commit or self._seen_strategies != set(self.strategy_ids):
            return
        intents = self.allocation.current_targets(deadline=deadline)
        _need(all(intents[sid] is not None for sid in self.strategy_ids), 'attribution_intent_missing')
        symbols = {target.symbol for sid in self.strategy_ids for target in intents[sid].targets}
        effective = {}
        for symbol, quantity in self._merged.items():
            if symbol in symbols:
                scaled = quantity * self._execution_scale
                _need(math.isfinite(scaled) and 0 <= scaled <= 2**53-1, 'attribution_quantity')
                # 原WT Local的std::round正数中点向上，不能用Python银行家舍入。
                whole = int(scaled)
                effective[symbol] = whole + int(scaled - whole >= 0.5)
        self._execution_targets = effective
        self._armed = True

    def _command(self, body, deadline):
        command = self.allocation.lookup_prepared(self._wt_identity(body), deadline=deadline)
        _need(command is not None, 'attribution_command_unmapped')
        provided = body.get('command_id')
        _need(provided is None or provided == command.command_id, 'attribution_command_conflict')
        return command

    def _source(self, event, event_id, command):
        from .account_allocation import FeeFact, FillFact, TerminalFact
        body, deadline = event.body, event.deadline
        if command is not None:
            provided = body.get('command_id')
            _need(provided is None or provided == command.command_id, 'attribution_command_conflict')
        if event.kind == 8:
            day = datetime.strptime(str(body['trading_date']), '%Y%m%d').date().isoformat()
            tick = body['trade_time']
            _need(type(tick) is int and 0 <= tick < 240000000, 'attribution_trade_time')
            executed = datetime.strptime(str(body['trading_date']), '%Y%m%d').replace(
                hour=tick//10000000, minute=tick//100000 % 100, second=tick//1000 % 100,
                microsecond=tick % 1000*1000, tzinfo=ZoneInfo('Asia/Shanghai')).astimezone(timezone.utc)
            settlement = self._settlement(day) if body['side'] == 'buy' else day
            amount = self._source_decimal(body['amount_cny'], '.01')
            applied_new_fill = self.allocation.apply_fill(FillFact(body['trade_id'], command.command_id,
                self._quantity(body['quantity']), self._source_decimal(body['price_cny'], '.001'), amount, None, day, settlement,
                body['source_sha256'], body['symbol'], body['side'], executed_at=executed.isoformat()), deadline=deadline)
            fee_changed = False
            if body.get('fee_cny') is not None:
                # 原 finite decimal 字符串直接进入费用精度边界；本金/价格继续沿原档位校验。
                _need(type(body['fee_cny']) is str and 0 < len(body['fee_cny']) <= 128,
                      'source_cash_precision_unproven')
                fee_changed = self.allocation.apply_fee(FeeFact(event_id, body['trade_id'],
                    Decimal(body['fee_cny']), body['source_sha256'], source_event_id=event_id), deadline=deadline)
            if applied_new_fill or fee_changed:
                # 提交结果未知时也要求账户重新核对，避免沿用成交前的资金与持仓。
                self._last_mutating_fill_ms = self._utcnow().timestamp()*1000
            return 'new_fill' if applied_new_fill else 'duplicate_fill'
        elif event.kind == 9:
            tag = self._wt_identity(body)
            child = self.allocation.lookup_wt_child(tag, deadline=deadline)
            # 只投影尚有责任的自有SELL冻结；历史/外国O原件完整保留在inbox。
            # 持久原终态排除乱序旧active O，内存无需另存无界终态墓碑。
            resolved = child is not None and child.terminal_state in ('filled', 'cancelled', 'rejected', 'not_called')
            if body['terminal'] or resolved:
                if self._order_sources.pop(tag, None) is not None:
                    self._order_revision += 1
            elif self._is_new_sell_observation(body, tag):
                self._order_sources[tag] = dict(body)
                self._order_revision += 1
            if body['terminal']:
                state = {48: 'filled', 50: 'cancelled', 52: 'rejected', 53: 'cancelled'}.get(body['order_state'])
                _need(state is not None, 'attribution_order_state')
                self.allocation.apply_terminal(TerminalFact(event_id, command.group_id, command.command_id,
                    state, body['source_sha256'], self._quantity(body['filled_quantity'])), deadline=deadline)
        else:
            _need(event.kind == 11, 'attribution_source_kind')
            if body['dispatch_not_entered']:
                _need(body['phase'] in (0, 3) and body['filled_quantity'] == 0, 'attribution_not_called_proof')
                command = self.allocation.lookup_prepared(self._wt_identity(body), deadline=deadline)
                proof = body.get('source_sha256') or event.sha256  # 明确本地证明，不伪造Source结果。
                if command is None:
                    self.allocation.record_child_not_called(self._group(body), self._wt_identity(body), proof, deadline=deadline)
                else:
                    _need(body.get('command_id') in (None, command.command_id), 'attribution_command_conflict')
                    self.allocation.apply_terminal(TerminalFact(event_id, command.group_id, command.command_id,
                        'not_called', proof, 0), deadline=deadline)
            elif body['phase'] == 5:
                command = self._command(body, deadline)
                self.allocation.apply_terminal(TerminalFact(event_id, command.group_id, command.command_id,
                    'unknown', body.get('source_sha256') or event.sha256), deadline=deadline)
            # SDKReturned/Queued/Dispatching沿原Host责任；此通知不授券商终态。

    def _is_new_sell_observation(self, body, tag, previous=None):
        if body.get('terminal') is not False or body.get('side') != 'sell' or not body.get('remaining_quantity'):
            return False
        if previous is None:
            previous = self._order_sources.get(tag)
        return (previous is None or body['filled_quantity'] > previous['filled_quantity']
                or (body['filled_quantity'] == previous['filled_quantity']
                    and body['remaining_quantity'] < previous['remaining_quantity']))

    def _project_source(self, event, event_id, command):
        try:
            outcome = self._source(event, event_id, command)
        except Exception as error:
            reason, recorded = self._record_event_failure(event_id, error, event.deadline)
            # O先于D或插入结果缺归属时，保留原事实等待核查。
            if not recorded or reason not in (
                    'terminal_missing_fills', 'attribution_command_unmapped', 'attribution_wt_identity_missing'):
                raise
            self._reconcile_pending = True
            return 'pending'
        else:
            self.allocation.mark_event_applied(event_id, deadline=event.deadline)
            return outcome or 'applied'

    def _broker_fact(self, event):
        tag = event.body.get('user_tag')
        return (self._identity('source', event.kind, event.sha256), event.raw, event.body.get('source_sha256'),
                tag if type(tag) is str and tag else None)

    def _receive_source(self, event):
        if event.kind in (8, 9):
            return self._receive_broker_events(event.kind, (event,), event.deadline)
        event_id = self._identity('source', event.kind, event.sha256)
        inbox = self.allocation.receive_event(event_id, str(event.kind), event.raw,
                    event.body.get('source_sha256'), deadline=event.deadline)
        if not inbox.applied:
            self._project_source(event, event_id, None)

    def _observe_broker_query(self, kind, received, outcomes, started, stored, *, deferred):
        if self._broker_query_observation is None:
            return
        self._broker_query_observation(
            kind=kind, rows=len(received),
            previously_applied=sum(inbox.applied for inbox, _ in received),
            unbound=sum(command is None for _, command in received),
            new_fills=outcomes.count('new_fill'), duplicate_fills=outcomes.count('duplicate_fill'),
            applied_orders=outcomes.count('applied'), pending=outcomes.count('pending'),
            receive_ms=round((stored - started)*1000, 3),
            projection_ms=round((perf_counter() - stored)*1000, 3), deferred=deferred)

    def _receive_broker_events(self, kind, events, deadline, *, query=False):
        received_at = self._clock()
        # Windows 部署的 monotonic 仅用于原截止，高精度计数器专用于耗时。
        measured_at = perf_counter() if query else None
        facts = tuple(self._broker_fact(event) for event in events)
        received = self.allocation.receive_broker_events(str(kind), facts, deadline=deadline)
        stored_at = perf_counter() if query else None
        pending = {}
        restore_sells = {}
        for event, (inbox, command) in zip(events, received, strict=True):
            if command is None or inbox.event_id in pending:
                continue
            if inbox.applied:
                # 已入账卖单的活跃冻结在进程重启后由柜台查询重建。
                if kind == 9 and self._is_new_sell_observation(event.body, event.body.get('user_tag')):
                    tag = self._wt_identity(event.body)
                    existing = restore_sells.get(tag) or self._sell_restore_pending.get(tag)
                    if self._is_new_sell_observation(event.body, tag, existing[1].body if existing else None):
                        restore_sells[tag] = (inbox.event_id, event, command)
                continue
            if event.sha256 != inbox.payload_sha256:
                event = AttributionEvent(kind, event.thread_role, event.epoch, json.loads(inbox.raw_json),
                                         inbox.raw_json, inbox.payload_sha256, deadline)
            pending[inbox.event_id] = (event, command)
        outcomes = []
        error = None
        if pending or restore_sells:
            def project():
                nonlocal error
                try:
                    for event_id, (event, command) in pending.items():
                        outcomes.append(self._project_source(event, event_id, command))
                    for event_id, event, command in restore_sells.values():
                        self._source(event, event_id, command)
                except Exception as failure:
                    error = failure

            # 已成功的前序行、已应用标记和冲突原件一起提交。
            try:
                self.allocation.project_broker_batch(project, deadline=deadline)
                if error is not None:
                    raise error
            except TimeoutError as failure:
                # 原收件已确认。涉及业务冲突的原失败仍按原路径处理。
                if error is not None and not isinstance(error, TimeoutError):
                    raise error from failure
                if failure.args != ('allocation_deadline',):
                    raise
                self._sell_restore_pending.update(restore_sells)
                self._retry_broker_projection = self._reconcile_pending = True
                self._broker_projection_needs_account = True
                logging.getLogger(__name__).warning(
                    'broker_projection_deferred kind=%s rows=%d first_event_id=%s elapsed_ms=%.1f reason=allocation_deadline',
                    kind, len(events), next(iter(pending)) if pending else next(iter(restore_sells.values()))[0],
                    (self._clock() - received_at)*1000)
                if query:
                    self._observe_broker_query(kind, received, outcomes, measured_at, stored_at, deferred=True)
                return _BROKER_PROJECTION_DEFERRED
            for tag in restore_sells:
                self._sell_restore_pending.pop(tag, None)
        if query:
            self._observe_broker_query(kind, received, outcomes, measured_at, stored_at, deferred=False)

    def _receive_query_batch(self, event):
        body = event.body
        _need(set(body) == {'kind', 'rows'} and type(body['kind']) is int and body['kind'] in (8, 9)
              and type(body['rows']) is list and 1 <= len(body['rows']) <= 64, 'attribution_query_batch')
        kind = body['kind']
        rows = []
        for item in body['rows']:
            _need(self._clock() < event.deadline, 'attribution_deadline')
            _need(type(item) is str, 'attribution_query_row')
            raw = item.encode('utf-8')
            row = json.loads(item, object_pairs_hook=_pairs, parse_constant=_invalid_constant)
            _need(type(row) is dict and row.get('source_kind') == 'query-result', 'attribution_query_row')
            _validate_tree(row)
            rows.append(AttributionEvent(kind, event.thread_role, event.epoch, row, raw,
                                         hashlib.sha256(raw).hexdigest(), event.deadline))
        return self._receive_broker_events(kind, tuple(rows), event.deadline, query=True)

    def _record_event_failure(self, event_id, error, deadline):
        reason = getattr(error, 'reason', str(error) if type(error) is AttributionError else type(error).__name__)
        try:
            self.allocation.mark_event_failed(event_id, reason, deadline=deadline)
        except Exception as recording_error:
            error._attribution_recording_error = recording_error
            return reason, False
        return reason, True

    def replay_pending(self, *, deadline, limit=100):
        """原owner用本轮绝对D续核已接收事实；不联网、不重发原命令。

        limit是一次读取分页量，未处理原件继续留在ASA；它不限制目标/交易数量。
        后续原D或新owner机会可继续调用。经济幂等及全部proof仍由ASA验证。
        """
        self._enter(deadline)
        try:
            page = self.allocation.pending_events(limit=limit, after_sequence=self._inbox_cursor,
                                                  replayable_only=True, deadline=deadline)
            if not page and self._inbox_cursor:
                self._inbox_cursor = 0
                page = self.allocation.pending_events(limit=limit, replayable_only=True, deadline=deadline)
            self._reconcile_pending = bool(page)
            for inbox in page:
                body = json.loads(inbox.raw_json, object_pairs_hook=_pairs, parse_constant=_invalid_constant)
                if inbox.kind == '7':
                    # 收件恢复只核已持久的关联/原NoCall，永不补发prepared或授新许可。
                    tag = self._wt_identity(body)
                    command = self.allocation.lookup_prepared(tag, deadline=deadline)
                    child = self.allocation.lookup_wt_child(tag, deadline=deadline)
                    if command is not None:
                        _need(command.command_id == body['command_id'] and command.command_sha256 == body['command_sha256']
                              and command.quantity == self._quantity(body['quantity'])
                              and command.limit_price_cny == self._price(body['limit_price_cny']),
                              'attribution_command_conflict')
                        self.allocation.mark_event_applied(inbox.event_id, deadline=deadline)
                    elif child is not None and child.not_called:
                        self.allocation.mark_event_applied(inbox.event_id, deadline=deadline)
                    else:
                        self.allocation.mark_event_failed(inbox.event_id, 'original_prepared_requires_query', deadline=deadline)
                    self._inbox_cursor = inbox.sequence
                    continue
                event = AttributionEvent(int(inbox.kind), 2, 0, body, inbox.raw_json, inbox.payload_sha256, deadline)
                if self._receive_source(event) is _BROKER_PROJECTION_DEFERRED:
                    return
                self._inbox_cursor = inbox.sequence
            if self._sell_restore_pending:
                def restore():
                    for event_id, event, command in self._sell_restore_pending.values():
                        body = event.body
                        if self._is_new_sell_observation(body, body.get('user_tag')):
                            self._source(replace(event, deadline=deadline), event_id, command)

                self.allocation.project_broker_batch(restore, deadline=deadline)
                self._sell_restore_pending.clear()
            if self._retry_broker_projection and not self.allocation.pending_events(
                    limit=1, replayable_only=True, deadline=deadline):
                self._retry_broker_projection = self._reconcile_pending = False
                logging.getLogger(__name__).info('broker_projection_recovered')
        finally:
            self._lock.release()

    def __call__(self, event):
        from .account_allocation import GroupBinding, PreparedCommand, Target, TargetIntent, WTChild
        self._enter(event.deadline)
        try:
            body, deadline = event.body, event.deadline
            if event.kind == 1:
                sid = body['strategy_id'];metadata = self._metadata.get(sid)
                _need(sid in self.strategy_ids and metadata is not None and metadata[0] == event.epoch,
                      'attribution_intent_metadata')
                targets = tuple(Target(row['symbol'], self._quantity(row['quantity']), metadata[3].get(row['symbol']))
                                for row in body['targets'])
                previous = self.allocation.current_targets(deadline=deadline)[sid]
                recovery_target = metadata[6]
                if recovery_target is not None:
                    _need(previous is not None and previous.intent_id == recovery_target and metadata[5] is None
                          and previous.targets == tuple(sorted(targets, key=lambda item: item.symbol))
                          and (previous.source_sha256, previous.known_at) == metadata[1:3],
                          'attribution_recovery_target_changed')
                    self._armed = False
                else:
                    intent_id = self._identity(self._control, sid, event.epoch, event.sha256)
                    revision = (previous.revision if previous is not None and previous.intent_id == intent_id
                                else self.allocation.view(sid, deadline=deadline).revision+1)
                    self.allocation.record_targets(TargetIntent(intent_id, sid, revision, targets,
                        metadata[1], metadata[2]), strategy_state=metadata[5], deadline=deadline)
                    if previous is None or previous.intent_id != intent_id:
                        self._armed = False  # 首setter前的新意图须等原WT合并commit，旧已绑定组仍继续原责任。
                self._seen_strategies.add(sid)
                self._target_prices.update((price.symbol, price) for price in metadata[4])
            elif event.kind in (2, 3):
                prices = ()
                if event.kind == 2:
                    prices = tuple(self._target_prices.values())
                    self._target_prices.clear()
                    rows = body['targets']
                    _need(type(rows) is list and len({row['symbol'] for row in rows}) == len(rows), 'attribution_targets')
                    self._merged = {row['symbol']: self._quantity(row['quantity']) for row in rows}
                    self._native_targets.update(self._merged)
                    self._has_commit = self._seen_strategies == set(self.strategy_ids)
                else:
                    symbol, delta = body['symbol'], body['quantity_delta']
                    _need(type(delta) in (int, float) and math.isfinite(delta)
                          and delta == int(delta), 'attribution_quantity')
                    target = self._quantity(self._native_targets.get(symbol, 0) + delta)
                    self._native_targets[symbol] = self._merged[symbol] = target
                self._accept_execution_targets(deadline)
                if self._armed:
                    self._current_plan(deadline, prices)
            elif event.kind == 4:
                if self._broker_projection_needs_account or not self._armed or body['symbol'] not in self._execution_targets:
                    return 0
                quantity, price = self._quantity(body['requested_quantity']), self._price(body['limit_price_cny'])
                fee = self._fee_bound(body['symbol'], body['side'], quantity, price)
                authorization = self.allocation.preview_group(self._current_plan(deadline), body['symbol'], body['side'],
                    quantity, price, fee, deadline=deadline)
                key = body['instance_id'], body['symbol'], body['side']
                self._authorizations.pop(key, None)
                if authorization.quantity:
                    self._authorizations[key] = authorization
                return authorization.quantity
            elif event.kind == 5:
                quantity, price = self._quantity(body['quantity']), self._price(body['limit_price_cny'])
                key = body['instance_id'], body['symbol'], body['side']
                authorization = self._authorizations.pop(key, None)
                _need(authorization is not None and authorization.quantity == quantity
                      and authorization.limit_price_cny == price, 'attribution_group_without_authorization')
                # ctx可在authorize后提交新意图；原WT尚在执行旧commit，此组严格沿已授权原plan。
                self.allocation.bind_group(authorization.plan_id, GroupBinding(self._group(body), body['symbol'],
                    body['side'], quantity, price, authorization.fee_bound_cny), deadline=deadline)
            elif event.kind == 6:
                self.allocation.record_wt_child(WTChild(self._group(body), self._wt_identity(body),
                    self._quantity(body['quantity']), self._price(body['limit_price_cny']), event.sha256), deadline=deadline)
            elif event.kind == 7:
                event_id = self._identity('prepared', event.sha256)
                received = self.allocation.receive_event(event_id, '7', event.raw, None, deadline=deadline)
                _need(not received.applied, 'attribution_original_command_requires_query')
                try:
                    permit = self.allocation.bind_prepared(PreparedCommand(self._group(body), self._wt_identity(body),
                        body['command_id'], body['command_sha256'], self._quantity(body['quantity']),
                        self._price(body['limit_price_cny'])), deadline=deadline)
                    _need(permit.first_binding, 'attribution_original_command_requires_query')
                    self._reconcile_pending = True  # 已持久未关联的回报现在可沿新绑定的原委托重放。
                except Exception as error:
                    self._record_event_failure(event_id, error, deadline)
                    raise
                self.allocation.mark_event_applied(event_id, deadline=deadline)
            elif event.kind == 10:
                self.allocation.record_group_end(self._group(body), body['accepted_children'], event.sha256, deadline=deadline)
            elif event.kind == 12:
                return self._receive_query_batch(event)
            else:
                return self._receive_source(event)
            return None
        finally:
            self._lock.release()


def create_runtime_attribution(native, configuration, control_directory, control_id, *, deadline):
    """固定共享账户材料装配入口；默认单策略调用方不进入此可选路径。"""
    from .shared_account_configuration import create_runtime_attribution as create
    return create(native, configuration, control_directory, control_id, deadline=deadline)
