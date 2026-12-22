"""账户读模型、独占命令身份和可重放的柜台事件。数据库位于实例的私有配对目录。"""
import json
import logging
import math
import re
import sqlite3
import threading
import time
import uuid
from decimal import Decimal
from functools import partial
from pathlib import Path

import grpc
from guanheng_qmt_shm_agent.trading_contract import validate_call_result
from google.protobuf.json_format import ParseDict
from qmt.proxy.v1 import accounts_pb2 as acct
from qmt.proxy.v1 import orders_pb2 as orders
from qmt.proxy.v1 import reports_pb2 as reports
from proxy import trade_mode, trade_route
from proxy.polling import AdaptivePoll
from proxy.services import business_day, check, rpc
from shm.channel import SourceError, SourceNotDispatched, TradeDispatchTimeout


BASELINE_BITS = {
    'GetAccount': 1,
    'ListPositions': 2,
    'ListOrders': 4,
    'ListFills': 8,
}
FULL_BASELINE_MASK = 0b1111


def checked_uuid(value):
    try:
        check(str(uuid.UUID(value)) == value)
    except ValueError:
        raise SourceError('INVALID_ARGUMENT') from None
    return value


def fixed_price(text):
    check(len(text) <= 64 and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', text))
    number = Decimal(text)
    check(number > 0)
    whole, _, fraction = format(number, 'f').partition('.')
    return (whole + '.' + fraction.rstrip('0')).rstrip('.')


def user_label(value):
    check(0 < len(value.encode('utf-8')) <= 63 and value.strip() and
         all(ord(c) >= 32 and not 127 <= ord(c) <= 159 for c in value))
    return value


def now_ms():
    return time.time_ns() // 1000000


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


class TradeServices:
    def init_trades(self, pair_dir):
        self.paper_fault = False
        self.paper = None
        self.paper_symbols = frozenset()
        self.paper_expiry = float('inf')
        self.trade_profile = self.cfg['channel']['profile']
        self.trade_binding = self.trade_profile.get('trade_binding') or {}
        self.trade_lock = threading.RLock()
        self.trade_updates = threading.Condition(self.trade_lock)
        self.trade_stop = threading.Event()
        self.trade_poll_wake = threading.Event()  # 可产生新回报的本地派发和关闭会提前唤醒采集。
        self.trade_worker = None
        self.trade_db = None
        self.trade_owner = None
        self.trade_observed = None
        self.trade_observed_generation = None  # 对应最近追平的 SHM 握手代，公开观察不复用上代成功。
        self.trade_backlog_at = None  # 最近一次成功推进、且尚未追到尾部的单调时刻。
        self.pair_dir = Path(pair_dir)
        self.route_managed = False
        self.effective_trade_mode = None
        self.effective_account_environment = 'simulation'
        self.route_epoch = 1
        self.booted_switching = False
        self._route_commit_cache = None
        self._baseline_cache = {}
        if not self.trade_binding:
            return
        run_gen = getattr(self, 'run_generation', None)
        route = trade_route.read_route(pair_dir)
        if route is not None:
            sw_state = route.get('switch_state', 'committed')
            if sw_state == 'failed':
                raise RuntimeError('QMT trading route switch failed and is unconfirmed; confirm route before starting Proxy')
            if sw_state == 'switching' and (not run_gen or run_gen != route.get('pending_generation')):
                raise RuntimeError('QMT trading route switch was interrupted before confirmation; confirm route before starting Proxy')
            self.booted_switching = (sw_state == 'switching')
        ledger_path, effective_mode, self.route_managed = trade_route.ledger_db_path(
            pair_dir, self.trade_profile, route=route, active_generation=run_gen
        )
        self.effective_trade_mode = effective_mode
        if effective_mode == 'local_paper':
            self.effective_account_environment = 'simulation'
        else:
            self.effective_account_environment = self.trade_binding.get('account_environment') or 'live'
        if self.route_managed and route:
            self.route_epoch = int(route.get('route_epoch') or 1)
        # 老配对沿用当时的行情间隔；新配对可单独调整交易回报采集。
        self.trade_poll_seconds = self.cfg.get('trade_report_poll_seconds', self.cfg.get('quote_poll_seconds', .25))
        if (type(self.trade_poll_seconds) not in (int, float) or not math.isfinite(self.trade_poll_seconds)
                or self.trade_poll_seconds <= 0):
            raise ValueError('trade report poll interval must be finite and positive')
        # 留出来源往返时间，只有真正追到来源尾部才会刷新 RPC 就绪期限。
        self.trade_cadence = AdaptivePoll(min(self.trade_poll_seconds, self.cfg['rpc_timeout_seconds'] / 2))
        # SHM 握手是异步的，第二个进程不能在此之前把仍在途的命令改为“重启后未知”。
        self.trade_owner = sqlite3.connect(Path(pair_dir) / 'trade.owner.sqlite3',timeout=0,check_same_thread=False)
        try:
            self.trade_owner.execute('BEGIN EXCLUSIVE')
        except sqlite3.OperationalError:
            self.trade_owner.close()
            self.trade_owner = None
            raise RuntimeError('QMT trading pair already has an active Proxy') from None
        self.trade_db = sqlite3.connect(ledger_path, check_same_thread=False)
        self.trade_db.row_factory = sqlite3.Row
        self.trade_db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS commands(
              binding TEXT NOT NULL, id TEXT NOT NULL, owner TEXT NOT NULL,
              operation TEXT NOT NULL, payload TEXT NOT NULL, stamp INTEGER NOT NULL,
              phase INTEGER NOT NULL, reason TEXT, signal INTEGER, reconciled INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(binding,id));
            CREATE TABLE IF NOT EXISTS intents(
              binding TEXT NOT NULL, owner TEXT NOT NULL, operation TEXT NOT NULL, identity TEXT NOT NULL,
              head_id TEXT NOT NULL, PRIMARY KEY(binding,owner,operation,identity));
            CREATE TABLE IF NOT EXISTS events(
              seq INTEGER PRIMARY KEY AUTOINCREMENT, binding TEXT NOT NULL, cursor BLOB UNIQUE NOT NULL,
              payload TEXT NOT NULL, fill_id TEXT UNIQUE);
            CREATE TABLE IF NOT EXISTS checkpoints(
              binding TEXT PRIMARY KEY, epoch TEXT NOT NULL, sequence INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS route_meta(
              key TEXT PRIMARY KEY, value INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS client_reconciliations(
              client_id TEXT PRIMARY KEY, route_epoch INTEGER NOT NULL,
              baseline_mask INTEGER NOT NULL, stamp INTEGER NOT NULL);
            """)
        # 单个运行中的 Proxy 独占配对的 SHM。上次未完成的派发可能已经到达柜台。
        with self.trade_db:
            trade_mode.initialize(self.trade_db)
            cols = {row[1] for row in self.trade_db.execute('PRAGMA table_info(events)')}
            if 'route_epoch' not in cols:
                self.trade_db.execute('ALTER TABLE events ADD COLUMN route_epoch INTEGER NOT NULL DEFAULT 1')
            # 老配对数据库没有业务号索引；旧记录保留，重开同一业务号不会新派单。
            if self.trade_db.execute('PRAGMA user_version').fetchone()[0] == 0:
                for row in self.trade_db.execute('SELECT * FROM commands ORDER BY rowid'):
                    args = json.loads(row['payload'])['command']
                    ident = args['entrust_id'] if row['operation']=='PlaceLimitOrder' else args['original_command_id']
                    self.trade_db.execute('INSERT OR REPLACE INTO intents VALUES(?,?,?,?,?)',
                                          (row['binding'],row['owner'],row['operation'],ident,row['id']))
                self.trade_db.execute('PRAGMA user_version=1')
            self.trade_db.execute("UPDATE commands SET phase=5,reason='proxy_restarted',stamp=? WHERE phase=2",
                                  (now_ms(),))
            if self.route_managed:
                binding_id = self.trade_binding['binding_id']
                prev_row = self.trade_db.execute(
                    "SELECT value FROM route_meta WHERE key='last_route_epoch'"
                ).fetchone()
                prev_epoch = prev_row[0] if prev_row is not None else None
                max_ev_epoch = self.trade_db.execute(
                    'SELECT max(route_epoch) FROM events WHERE binding=?', (binding_id,)
                ).fetchone()[0]
                if max_ev_epoch is not None and (
                    (prev_epoch is not None and self.route_epoch > prev_epoch)
                    or (prev_epoch is None and self.route_epoch > max_ev_epoch)
                ):
                    self._append(binding_id, {'gap': True})
                self.trade_db.execute("INSERT OR REPLACE INTO route_meta VALUES('last_route_epoch', ?)",
                                      (self.route_epoch,))
        saved = self.trade_db.execute('SELECT epoch,sequence FROM checkpoints WHERE binding=?',
                                      (self.trade_binding['binding_id'],)).fetchone()
        self.trade_checkpoint = tuple(saved) if saved else ('', 0)
        if effective_mode == 'local_paper':
            from proxy.paper import PaperBroker
            from proxy.paper_config import market_profile, validate_runtime_paper
            if self.route_managed:
                paper_settings = validate_runtime_paper(self.trade_profile, route['paper_broker'])
                runtime_profile = dict(self.trade_profile, paper_broker=paper_settings)
                if not isinstance(self.channel, trade_route.PaperRouteChannelGuard):
                    self.channel = trade_route.PaperRouteChannelGuard(self.channel)
            else:
                market_profile(self.trade_profile)
                runtime_profile = self.trade_profile
            with self.trade_updates, self.trade_db:
                self.paper = PaperBroker(self.trade_db, runtime_profile,
                                        lambda event: self._append(self.trade_binding['binding_id'], event))
                self.paper_started_ms = now_ms()
                self.paper.expire(self.paper_started_ms)
            self._paper_changed()
            return
        if 'PollTradeReports' in self.trade_profile['operations']:
            self.trade_worker = threading.Thread(target=self._collect, name='qmt-trade-reports', daemon=True)
            self.trade_worker.start()

    def _paper_changed(self):
        # 挂单是内部行情消费者。只修改自己的标的集合，外部订阅的租约与游标独立。
        from datetime import datetime
        from proxy.paper import SHANGHAI
        with self.trade_updates:
            rows = self.paper.open_orders()
            symbols = frozenset(row['symbol'] for row in rows)
            self.paper_expiry = min((datetime.strptime(str(row['day']), '%Y%m%d').replace(
                tzinfo=SHANGHAI,hour=15).timestamp() for row in rows), default=float('inf'))
            if symbols != self.paper_symbols:
                for symbol in self.paper_symbols - symbols:
                    self.paper.last_tick.pop(symbol,None)
                with self.lock:
                    self.paper_symbols = symbols
                    self.poll_revision += 1
                    self.lock.notify_all()
            self.trade_updates.notify_all()

    def expire_paper(self):
        with self.trade_updates:
            if self.trade_stop.is_set():
                return
            with self.trade_db:
                self.paper.expire(now_ms())
            self._paper_changed()

    def match_paper(self, ticks):
        with self.trade_updates:
            if self.trade_stop.is_set() or self.paper_fault:
                return
            try:
                with self.trade_db:
                    stamp = now_ms()
                    for tick in ticks:
                        if tick.time_ms > self.paper_started_ms and tick.instrument.stock_code in self.paper_symbols:
                            self.paper.tick(tick, stamp)
                self._paper_changed()
            except Exception:
                self.paper_fault = True
                self.trade_updates.notify_all()
                logging.exception('Paper broker suspended matching; restart after checking ledger and calendar')

    def close_trades(self):
        with self.trade_updates:
            self.trade_stop.set()
            self.trade_poll_wake.set()
            self.trade_updates.notify_all()
        if self.trade_worker:
            self.trade_worker.join()
        with self.trade_lock:
            if self.trade_db:
                self.trade_db.close()
                self.trade_db = None
            if self.trade_owner:
                self.trade_owner.close()
                self.trade_owner = None

    @property
    def ledger_generation(self):
        if self.paper is None:
            return ''
        # 未重置的初始账本沿用本配对的稳定身份；重置时产生全新 UUID。
        return self.paper.generation or 'initial'

    def _check_target(self, request):
        target = request.expected
        check(target.source_id == self.cfg['source_id']
              and target.binding_id == self.trade_binding['binding_id']
              and target.active_trade_route == self.effective_trade_mode
              and target.route_epoch == self.route_epoch
              and target.paper_ledger_generation == self.ledger_generation
              and self._route_write_committed(), 'FAILED_PRECONDITION')

    def authorize(self, principal, binding, operation=None):
        check(binding and binding == self.trade_binding.get('binding_id') and
             binding in principal.get('bindings', ()), 'PERMISSION_DENIED')
        if operation:
            check(operation in self.trade_profile['operations'], 'PERMISSION_DENIED')
            if self.route_managed and operation in trade_mode.WRITE_OPERATIONS:
                # 多实例双路由模式严格按证书 writes_enabled 控制写权限；无路由文件的旧配对沿用 trade_mode 保持向后兼容。
                check(principal.get('writes_enabled') is True, 'PERMISSION_DENIED')

    def query_account(self, op, req, ctx, principal, result_type=None, field=None):
        self.authorize(principal, req.binding_id, op)
        # 观衡自动观察只允许本地撮合。客户端检查后若端口已切到柜台，也不能转发查询。
        if ('x-qmt-paper-only', '1') in getattr(ctx, 'invocation_metadata', lambda: ())():
            check(self.paper is not None and self._route_write_committed(), 'FAILED_PRECONDITION')
        key = (principal['client_id'], op, req.binding_id, getattr(req, 'page_size', 0))
        if result_type and req.page_token:
            data, offset = self.pages.read(req.page_token, key)
        else:
            args = {'binding_id': req.binding_id}
            if op == 'ListOrders':
                args['pending'] = self._unresolved(req.binding_id)
            if self.paper:
                ticks = ()
                if op in ('GetAccount', 'ListPositions'):
                    with self.trade_lock:
                        symbols = sorted(self.paper.marks())
                    if symbols:
                        try:
                            snapshot = self.channel.call('GetSnapshot', {'codes': symbols}, self.deadline(ctx))
                            ticks = snapshot['ticks']
                        except SourceError:
                            pass  # 行情不可用时沿用最近成交估值。
                with self.trade_lock:
                    if time.time() >= self.paper_expiry:
                        self.expire_paper()
                    data = self.paper.query(op, now_ms())
                    marks = self.paper.marks() if ticks else {}
                if marks:
                    if op == 'GetAccount':
                        self.paper.mark_account(data, marks, ticks)
                    elif op == 'ListPositions':
                        self.paper.mark_positions(data, marks, ticks)
            else:
                data = self.channel.call(op, args, self.deadline(ctx))
            if args.get('pending'):
                checked = set(data.get('reconciled', ()))
                check(checked <= {r['id'] for r in args['pending']}, 'DATA_LOSS')
                with self.trade_lock, self.trade_db:
                    self.trade_db.executemany('UPDATE commands SET reconciled=1 WHERE binding=? AND id=? AND phase=5',
                                              [(req.binding_id, command_id) for command_id in checked])
            offset = 0
        observation = dict(binding_id=req.binding_id, trading_day=data['trading_day'],
                           source_id=self.cfg['source_id'], observed_at_ms=data['observed_at_ms'])
        observation.update(active_trade_route=self.effective_trade_mode,
                           process_generation=self.runtime_generation,
                           paper_ledger_generation=self.ledger_generation)
        if not offset:
            today = business_day(now_ms())
            prev = self.observed_day
            observed_day = max(prev[1], data['trading_day']) if (prev and prev[0] == today) else data['trading_day']
            self.observed_day = (today, observed_day)
        obs_fields = acct.AccountObservation.DESCRIPTOR.fields_by_name
        if 'account_environment' in obs_fields:
            observation['account_environment'] = (
                getattr(self, 'effective_account_environment', None)
                or ('simulation' if self.paper is not None else (self.trade_binding.get('account_environment') or 'live'))
            )
        if 'route_epoch' in obs_fields:
            observation['route_epoch'] = int(self.route_epoch)
        rows = data['rows']
        if result_type is None:
            check(len(rows) == 1, 'DATA_LOSS')
            parsed = ParseDict(dict(rows[0], observation=observation), acct.AccountBalance())
            self._record_baseline_step(principal['client_id'], op)
            return parsed
        stop = min(len(rows), offset + min(req.page_size or self.cfg['page_size'], self.cfg['page_size']))
        result = ParseDict({'info': {'observation': observation}, field: rows[offset:stop]}, result_type())
        if stop < len(rows):
            result.info.next_page_token = self.pages.retain(key, data, stop)
        else:
            self._record_baseline_step(principal['client_id'], op)
        return result

    def _route_write_committed(self) -> bool:
        """切换过渡拉起的新代必须在管理器提交切换并将 switch_state 落盘为 committed 后才允许下单/撤单。"""
        if not self.route_managed:
            return True
        rfile = trade_route.route_file(self.pair_dir)
        try:
            st = rfile.stat()
        except OSError:
            return False
        sig = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
        cached = self._route_commit_cache
        if cached is not None and cached[0] == sig:
            return cached[1]
        try:
            cur = trade_route.read_route(self.pair_dir)
        except Exception:
            return False
        run_gen = getattr(self, 'run_generation', None)
        ok = bool(
            cur is not None
            and cur.get('switch_state', 'committed') == 'committed'
            and cur.get('mode') == self.effective_trade_mode
            and int(cur.get('route_epoch') or 1) == self.route_epoch
        )
        if self.booted_switching:
            ok = ok and bool(run_gen and cur.get('committed_generation') == run_gen)
        self._route_commit_cache = (sig, ok)
        return ok

    def _client_reconciled(self, client_id):
        # 每次进程启动、切换和重置均须重新完成基线，旧进程的持久化掩码不能授权。
        return self._baseline_cache.get(client_id, 0) == FULL_BASELINE_MASK

    def _record_baseline_step(self, client_id, op):
        with self.trade_lock:
            self._baseline_cache[client_id] = self._baseline_cache.get(client_id, 0) | BASELINE_BITS[op]

    @rpc
    def GetAccount(self, req, ctx, principal):
        return self.query_account('GetAccount', req, ctx, principal)

    @rpc
    def ListPositions(self, req, ctx, principal):
        return self.query_account('ListPositions', req, ctx, principal, acct.PositionPage, 'positions')

    @rpc
    def ListOrders(self, req, ctx, principal):
        return self.query_account('ListOrders', req, ctx, principal, acct.OrderPage, 'orders')

    @rpc
    def ListFills(self, req, ctx, principal):
        return self.query_account('ListFills', req, ctx, principal, acct.FillPage, 'fills')

    def _unresolved(self, binding):
        pending = []
        with self.trade_lock:
            for row in self.trade_db.execute('SELECT * FROM commands WHERE binding=? AND phase=5 AND reconciled=0',
                                             (binding,)):
                cmd = json.loads(row['payload'])['command']
                if cmd['operation'] == 'order.insert':
                    pending.append(dict(id=row['id'], insert=cmd))
                else:
                    original = self.trade_db.execute('SELECT payload FROM commands WHERE binding=? AND id=?',
                                                     (binding,cmd['original_command_id'])).fetchone()
                    pending.append(dict(id=row['id'], insert=json.loads(original[0])['command'], broker=cmd['broker_order_id']))
        return pending

    def _record(self, key):
        row = self.trade_db.execute('SELECT * FROM commands WHERE binding=? AND id=?',
                                     (key.binding_id, key.command_id)).fetchone()
        if row:
            self._check_record_scope(row)
        return row

    def _check_record_scope(self, row):
        stored = json.loads(row['payload']).get('target')
        check(stored == self._record_scope(), 'FAILED_PRECONDITION')

    def _record_scope(self):
        return [self.cfg['source_id'], self.trade_binding['binding_id'], self.effective_trade_mode,
                self.route_epoch, self.ledger_generation]

    @staticmethod
    def _receipt(key, record):
        check(record is not None, 'NOT_FOUND')
        result = orders.CommandReceipt(key=key, phase=record['phase'], updated_at_ms=record['stamp'])
        # 此前已生成的配对继续使用冻结的消息类，新配对附加独立终态证据。
        if record['reconciled'] and 'terminal_order_observed' in result.DESCRIPTOR.fields_by_name:
            result.terminal_order_observed = True
        if record['reason']:
            result.reason_code = record['reason']
        if record['signal'] is not None:
            result.cancel_signal_sent = bool(record['signal'])
        return result

    @rpc
    def GetCommand(self, req, ctx, principal):
        self.authorize(principal, req.binding_id)
        self._check_target(req)
        checked_uuid(req.command_id)
        with self.trade_lock:
            record = self._record(req)
            check(record and record['owner'] == principal['client_id'], 'NOT_FOUND')
            return self._receipt(req, record)

    @rpc
    def PlaceLimitOrder(self, req, ctx, principal):
        self.authorize(principal, req.key.binding_id, 'PlaceLimitOrder')
        check(re.fullmatch(r'[0-9]{6}\.(SH|SZ)', req.instrument.stock_code) and
             0 < req.quantity < 2**53 and req.side in (1, 2))
        command = dict(symbol=req.instrument.stock_code, quantity=req.quantity, order_type='limit',
                       limit_price=fixed_price(req.limit_price), side='buy' if req.side == 1 else 'sell',
                       entrust_id=user_label(req.client_order_id), operation='order.insert',
                       sdk_user_order_id=checked_uuid(req.key.command_id).replace('-', ''))
        # 内核 user_tag 必填；外部未指定时以原业务号作为私有缺省值。
        tag = user_label(req.client_tag) if req.HasField('client_tag') else None
        command['user_tag'] = tag or command['entrust_id']
        return self._dispatch('PlaceLimitOrder', req, ctx, principal, command, tag)

    @rpc
    def CancelOrder(self, req, ctx, principal):
        self.authorize(principal, req.key.binding_id, 'CancelOrder')
        check(req.original_command_id != req.key.command_id and
             re.fullmatch(r'[!-~]{1,128}', req.broker_order_id))
        command = dict(original_command_id=checked_uuid(req.original_command_id), operation='order.cancel',
                       broker_order_id=req.broker_order_id, entrust_id=req.original_command_id, user_tag=req.original_command_id)
        return self._dispatch('CancelOrder', req, ctx, principal, command, None)

    def _dispatch(self, op, req, ctx, principal, command, tag):
        key = req.key
        self._check_target(key)
        binding = key.binding_id
        command.update(command_id=checked_uuid(key.command_id), binding_id=binding, schema_version='qmt.trade-command.v1')
        payload = dict(command=command, expires_ms=req.expires_at_ms, binding_id=binding, client_tag=tag)
        encoded = encode(dict(payload, target=self._record_scope()))
        owner = principal['client_id']
        if self.paper and op == 'PlaceLimitOrder' and now_ms() < req.expires_at_ms:
            with self.trade_lock:
                needs_reference = self._record(key) is None
                if needs_reference:
                    self.authorize(principal, binding, op)
                    check(not trade_mode.unavailable_reason(self.trade_profile), 'PERMISSION_DENIED')
                    check(self._route_write_committed(), 'FAILED_PRECONDITION')
                    if not self.route_managed:
                        check(trade_mode.enabled(self.trade_db,self.cfg['source_id']), 'PERMISSION_DENIED')
                    elif not self._client_reconciled(owner):
                        check(False, 'FAILED_PRECONDITION')
                    if self.paper is not None or 'PollTradeReports' in self.trade_profile['operations']:
                        check(self._reports_ready(), 'FAILED_PRECONDITION')
            if needs_reference:
                # 源查询在事务外执行，下面持锁重新核验命令身份、权限和截止时间。
                symbol = command['symbol']
                deadline = min(self.deadline(ctx), time.monotonic()+(req.expires_at_ms-now_ms())/1000)
                ref = self.channel.call('GetInstrument', {'stock_code':symbol}, deadline)
                check(ref.get('instrument',{}).get('stock_code') == symbol and ref.get('is_trading') is not False,
                      'FAILED_PRECONDITION')
                price = Decimal(command['limit_price'])
                check(price <= 1000000 and price.as_tuple().exponent >= -3)
                step = Decimal(str(ref.get('price_tick',0)))
                check(step.is_finite() and step >= Decimal('0.001') and price % step == 0)
                day, local = self.paper.day(now_ms())
                check(day == int(local.strftime('%Y%m%d')), 'FAILED_PRECONDITION')
                days = self.trading_days(dict(exchange=symbol[-2:],first_day=day,last_day=day),deadline)
                check(days.get('days') == [day], 'FAILED_PRECONDITION')
        with self.trade_lock, self.trade_db:
            self.trade_db.execute('BEGIN IMMEDIATE')
            record = self._record(key)
            if record:
                check(record['owner'] == owner and record['payload'] == encoded, 'ALREADY_EXISTS')
                return self._receipt(key, record)
            self.authorize(principal, binding, op)
            check(not trade_mode.unavailable_reason(self.trade_profile), 'PERMISSION_DENIED')
            check(self._route_write_committed(), 'FAILED_PRECONDITION')
            if not self.route_managed:
                check(trade_mode.enabled(self.trade_db, self.cfg['source_id']), 'PERMISSION_DENIED')
            elif not self._client_reconciled(owner):
                check(False, 'FAILED_PRECONDITION')
            if op == 'CancelOrder':
                old = self.trade_db.execute('SELECT * FROM commands WHERE binding=? AND id=?',
                                             (binding, req.original_command_id)).fetchone()
                check(old and old['owner'] == owner and old['operation'] == 'PlaceLimitOrder' and
                     old['phase'] in (4, 5), 'FAILED_PRECONDITION')
                self._check_record_scope(old)
                payload['original'] = json.loads(old['payload'])['command']
            if op == 'PlaceLimitOrder':
                if self.paper is not None or 'PollTradeReports' in self.trade_profile['operations']:
                    check(self._reports_ready(), 'FAILED_PRECONDITION')
                fenced = self.trade_db.execute('SELECT 1 FROM commands WHERE binding=? AND phase IN (2,5) '
                                               'AND reconciled=0 LIMIT 1', (binding,)).fetchone()
                check(not fenced, 'FAILED_PRECONDITION')
            # 不同命令 UUID 不能再次发出同一笔业务委托或未确定的撤单。
            identity = command['entrust_id'] if op == 'PlaceLimitOrder' else command['original_command_id']
            intent_key = (binding,owner,op,identity)
            prior = self.trade_db.execute(
                'SELECT c.phase,c.signal FROM intents i JOIN commands c ON c.binding=i.binding AND c.id=i.head_id '
                'WHERE i.binding=? AND i.owner=? AND i.operation=? AND i.identity=?', intent_key).fetchone()
            if prior:
                check(op == 'CancelOrder' and (prior['phase']==3 or (prior['phase']==4 and prior['signal']==0)),
                      'ALREADY_EXISTS')
            self.trade_db.execute('INSERT OR REPLACE INTO intents VALUES(?,?,?,?,?)', (*intent_key,key.command_id))
            stamp = now_ms()
            expired = req.expires_at_ms <= stamp
            self.trade_db.execute('INSERT INTO commands(binding,id,owner,operation,payload,stamp,phase,reason) '
                                  'VALUES(?,?,?,?,?,?,?,?)', (binding,key.command_id,owner,op,encoded,stamp,
                                                             3 if expired else 2,'deadline_expired' if expired else None))
            if self.paper and not expired:
                self.paper.expire(stamp)
                try:
                    signal = self.paper.dispatch(command,stamp)
                    phase, reason = 4, None
                except SourceError as exc:
                    phase, reason, signal = 3, exc.code, None
                self.trade_db.execute('UPDATE commands SET phase=?, reason=?, signal=? WHERE binding=? AND id=?',
                                      (phase,reason,signal,binding,key.command_id))
        if self.paper:
            self._paper_changed()
        elif not expired:
            until = min(self.deadline(ctx), time.monotonic() + (req.expires_at_ms-now_ms())/1000)
            frozen = dict(command, account_id=self.trade_binding['account_id'],
                          account_type=self.trade_binding['account_type'])
            late_response = None
            try:
                reply = validate_call_result(self.channel.call(op, payload, until), frozen)
                phase = {'sdk_returned': 4, 'definitely_not_called': 3, 'unknown': 5}[reply['stage']]
                reason, signal = reply.get('error_code'), reply.get('signal_sent')
            except TradeDispatchTimeout as exc:
                phase, reason, signal = 5, exc.code, None
                late_response = exc.response
            except SourceError as exc:
                # 这些是交易 Agent 明确的派发前拒绝。传输超时/失联则保留未知。
                known = isinstance(exc, SourceNotDispatched) or exc.code in (
                    'PERMISSION_DENIED', 'FAILED_PRECONDITION', 'INVALID_ARGUMENT')
                phase, reason, signal = (3 if known else 5), exc.code, None
                if known and reason == 'DEADLINE_EXCEEDED':
                    reason = 'deadline_expired'
            except Exception:
                phase, reason, signal = 5, 'invalid_dispatch_result', None
            with self.trade_lock, self.trade_db:
                self.trade_db.execute('UPDATE commands SET phase=?, reason=?, signal=?, stamp=? WHERE binding=? AND id=?',
                                      (phase,reason,signal,now_ms(),binding,key.command_id))
            if phase in (4, 5):
                self.trade_poll_wake.set()
            if late_response is not None:
                late_response.add_done_callback(partial(self._resolve_undispatched, binding, frozen))
        with self.trade_lock:
            return self._receipt(key, self._record(key))

    def _resolve_undispatched(self, binding, command, future):
        try:
            result = validate_call_result(future.result(), command)
        except SourceNotDispatched as exc:
            reason = 'deadline_expired' if exc.code == 'DEADLINE_EXCEEDED' else exc.code
        except Exception:
            return
        else:
            if result['stage'] != 'definitely_not_called':
                return
            reason = result['error_code']
        with self.trade_lock:
            if self.trade_db is not None:
                with self.trade_db:
                    self.trade_db.execute(
                        'UPDATE commands SET phase=3, reason=?, stamp=? '
                        'WHERE binding=? AND id=? AND phase=5 AND reconciled=0',
                        (reason, now_ms(), binding, command['command_id']))

    def _reports_ready(self):
        # 心跳反映 Agent 已成功交付到来源尾部。有效期使用实例原有的 RPC 超时预算。
        if self.paper is not None:
            return not (self.trade_stop.is_set() or self.paper_fault)
        return self.trade_observed is not None and time.monotonic()-self.trade_observed <= self.cfg['rpc_timeout_seconds']

    def _append(self, binding, event):
        if event.get('gap'):
            event = {'gap': True}
        fill_key = None
        if 'fill' in event:
            fill = event['fill']
            fill_key = encode([binding, event['trading_day'], fill['instrument']['stock_code'][-2:], fill['execution_id']])
            old = self.trade_db.execute('SELECT payload,route_epoch FROM events WHERE fill_id=?', (fill_key,)).fetchone()
            if old:
                previous = json.loads(old[0])
                prior, incoming = previous['fill'], dict(fill)
                old_fee, new_fee = prior.pop('actual_fee', None), incoming.pop('actual_fee', None)
                if old_fee == '0':
                    old_fee = None
                if new_fee == '0':
                    new_fee = None
                if prior == incoming:
                    if new_fee is None or old_fee == new_fee:
                        return
                    # 迟到费用补到原游标，保留原委托归属。两次已知费用冲突仍按缺口处理。
                    if old_fee is None:
                        # 跨代历史不改写，新代消费者只通过当前账户成交查询核对。
                        if old[1] != self.route_epoch:
                            return
                        previous['fill'] = fill
                        self.trade_db.execute('UPDATE events SET payload=? WHERE fill_id=? AND route_epoch=?',
                                              (encode(previous), fill_key, self.route_epoch))
                        return
                event, fill_key = {'gap': True}, None
        self.trade_db.execute('INSERT INTO events(binding,cursor,payload,fill_id,route_epoch) VALUES(?,?,?,?,?)',
                              (binding,uuid.uuid4().bytes,encode(event),fill_key,self.route_epoch))

    def _link_event(self, binding, event):
        event = dict(event)
        token = event.pop('remark', None)
        if not token or not re.fullmatch('[0-9a-f]{32}', token):
            return event
        ident = str(uuid.UUID(hex=token))
        record = self.trade_db.execute('SELECT payload FROM commands WHERE binding=? AND id=? AND operation=?',
                                       (binding,ident,'PlaceLimitOrder')).fetchone()
        if record is None:
            return event
        cmd = json.loads(record[0])['command']
        fact = event.get('order') or event.get('fill')
        if not fact or fact['instrument']['stock_code'] != cmd['symbol'] or fact['side'] != (1 if cmd['side']=='buy' else 2):
            return event
        if 'order' in event and (fact['ordered_quantity'] != cmd['quantity'] or
                                 Decimal(fact.get('limit_price','0')) != Decimal(cmd['limit_price'])):
            return event
        event.update(command_id=ident, client_order_id=cmd['entrust_id'])
        return event

    def _pump_once(self):
        binding = self.trade_binding['binding_id']
        with self.trade_lock:
            epoch, seq = self.trade_checkpoint
        generation = getattr(self.channel, 'generation', None)
        batch = self.channel.call('PollTradeReports', dict(binding_id=binding, epoch=epoch, after=seq, count=64),
                                  time.monotonic()+self.cfg['rpc_timeout_seconds'])
        with self.trade_updates:
            if self.trade_db is None or self.trade_checkpoint != (epoch, seq):
                # 关库或另一次采集已推进游标，此批不能覆盖更新的已提交位置。
                return
            changed = epoch != batch['epoch']
            if changed:
                seq = 0
            gap = (epoch and changed) or seq+1 < batch['first']
            with self.trade_db:
                if gap:
                    self._append(binding, {'gap': True})
                seq = max(seq, batch['first']-1)
                for index, row in batch['items']:
                    check(index == seq+1, 'DATA_LOSS')
                    self._append(binding, self._link_event(binding, row))
                    seq = index
                checkpoint = (batch['epoch'], seq)
                if checkpoint != self.trade_checkpoint:
                    self.trade_db.execute('INSERT OR REPLACE INTO checkpoints VALUES(?,?,?)', (binding, *checkpoint))
            # 回报和游标由同一事务提交。失败时仍从原持久位置重试，等待者只见已提交事件。
            self.trade_checkpoint = checkpoint
            caught_up = seq == batch['last'] if 'last' in batch else len(batch['items']) < 64
            now = time.monotonic()
            progressed = bool(batch['items']) and not caught_up
            was_draining = self.trade_backlog_at is not None
            self.trade_backlog_at = now if progressed else None
            self.trade_observed = now if caught_up else None
            self.trade_observed_generation = generation if caught_up else None
            self.trade_cadence.after(bool(batch['items']), backlog=progressed)
            if gap or batch['items'] or was_draining:
                self.trade_updates.notify_all()
            return progressed

    def _collect(self):
        while True:
            # 先消费唤醒，再检查停止标记。在源调用或提交期间到达的派发会触发下一轮。
            self.trade_poll_wake.clear()
            if self.trade_stop.is_set():
                return
            try:
                if self._pump_once():
                    continue  # 上一页已提交，下一次重新进入 FIFO，让其他请求也有机会执行。
            except Exception as exc:
                with self.trade_updates:
                    if self.trade_observed is not None or self.trade_backlog_at is not None:
                        logging.warning('Trade report collection interrupted (%s)', type(exc).__name__)
                        self.trade_updates.notify_all()
                    self.trade_observed = self.trade_backlog_at = None  # 恢复后从上次持久游标重读。
                    self.trade_cadence.reset()
            self.trade_poll_wake.wait(self.trade_cadence.delay)

    def _wake_trade_readers(self):
        with self.trade_updates:
            self.trade_updates.notify_all()

    def WatchTradeReports(self, req, ctx):
        client = None
        try:
            principal = self.principal(ctx)
            self.authorize(principal, req.binding_id, 'PollTradeReports')
            self._check_target(req)
            binding = req.binding_id
            # gRPC 取消的流立即释放 worker，兼容只提供 is_active 的同步测试上下文。
            add_callback = getattr(ctx, 'add_callback', None)
            if add_callback and not add_callback(self._wake_trade_readers):
                return
            with self.trade_lock:
                if self.trade_stop.is_set():
                    return
                if self.route_managed and not self._client_reconciled(principal['client_id']):
                    check(False, 'OUT_OF_RANGE')
                if req.WhichOneof('start') == 'after_cursor':
                    item = self.trade_db.execute('SELECT seq, route_epoch FROM events WHERE binding=? AND cursor=?',
                                                 (binding,req.after_cursor)).fetchone()
                    check(item is not None, 'OUT_OF_RANGE')
                    if self.route_managed:
                        check(item['route_epoch'] == self.route_epoch, 'OUT_OF_RANGE')
                    seq = item['seq']
                else:
                    check(req.initial == reports.REPLAY_START_EARLIEST_RETAINED)
                    seq = self.trade_db.execute('SELECT coalesce(max(seq),0) FROM events WHERE binding=? AND payload=?',
                                                (binding,encode({'gap':True}))).fetchone()[0]
            client = principal['client_id']
            self.activity.record(client, stream_delta=1)
            next_heartbeat = 0
            while True:
                with self.trade_updates:
                    if self.trade_stop.is_set() or not ctx.is_active():
                        return
                    items = list(self.trade_db.execute('SELECT seq,cursor,payload FROM events WHERE binding=? AND seq>? '
                                                       'ORDER BY seq LIMIT 64', (binding,seq)))
                    if not items:
                        if self.trade_backlog_at is not None:
                            # 等下一页或故障通知。持续采集时不发送已经追平的心跳。
                            remaining = self.cfg['rpc_timeout_seconds'] - (time.monotonic()-self.trade_backlog_at)
                            check(remaining > 0, 'UNAVAILABLE')
                            self.trade_updates.wait(remaining)
                            continue
                        check(self._reports_ready(),'UNAVAILABLE')
                        remaining = next_heartbeat - time.monotonic()
                        if remaining > 0:
                            # 检查事件和开始等待持有同一把锁，心跳无需延迟任何已提交业务回报。
                            self.trade_updates.wait(remaining)
                            continue
                        next_heartbeat = time.monotonic() + self.cfg['heartbeat_seconds']
                for item in items:
                    if self.trade_stop.is_set() or not ctx.is_active():
                        return
                    principal = self.principal(ctx)
                    self.authorize(principal, binding, 'PollTradeReports')
                    row = json.loads(item['payload'])
                    check(not row.get('gap'), 'OUT_OF_RANGE')
                    if 'command_id' in row:
                        with self.trade_lock:
                            if self.trade_stop.is_set():
                                return
                            link = self.trade_db.execute('SELECT owner FROM commands WHERE binding=? AND id=?',
                                                         (binding,row['command_id'])).fetchone()
                        if not link or link[0] != principal['client_id']:
                            # 同账户的策略可看到柜台事实，各自的私有业务号仅投影给原调用者。
                            row.pop('command_id')
                            row.pop('client_order_id',None)
                    frame = reports.TradeFrame()
                    ParseDict(row, frame.event)
                    frame.event.cursor = item['cursor']
                    seq = item['seq']
                    self.activity.record(client, 'WatchTradeReports')
                    yield frame
                if not items:
                    self.authorize(self.principal(ctx), binding, 'PollTradeReports')
                    frame = reports.TradeFrame()
                    frame.heartbeat.proxy_time_ms = now_ms()
                    self.activity.record(client)
                    yield frame
        except SourceError as exc:
            ctx.abort(getattr(grpc.StatusCode, exc.code, grpc.StatusCode.UNKNOWN), exc.code)
        finally:
            if client is not None:
                self.activity.record(client, stream_delta=-1)
