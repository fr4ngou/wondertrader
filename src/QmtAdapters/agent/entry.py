# -*- coding: utf-8 -*-
"""此正文冻结在私有 strategy.py 内。终端定时回调拥有 QMT 上下文和共享内存。"""
import threading
import time
from datetime import datetime, timedelta
from guanheng_qmt_shm_agent.transport import LocalTransport
from guanheng_qmt_shm_agent.protocol import TransportBudget, canonical
from guanheng_qmt_shm_agent.source_connection import SourceConnection, TickCredit
from guanheng_qmt_shm_agent.builtin_shm import (
    HISTORY_WINDOW_OPS, HISTORY_WIRE, QUOTE_WIRE, PendingIO, READ_WINDOW_OPS, read_window_slots,
)

_link = None
_history_ready = _quotes_ready = False
_reply = None
# 同代已接纳的只读窗口或行情续帧。逆序存放，只在终端线程上消费。
_pending_reads = []
_retry_at = 0
_cleanup_pending = False    # 保留失败的句柄和原 owner，下一次重连前先重试清理。
_closed = True


def init(ContextInfo):
    global _closed, _native
    if not _closed:
        raise RuntimeError("QMT Proxy Agent already active")
    # 配对配置给出目标回调周期。实际唤醒间隔由券商终端调度。
    interval_ms = _settings["profile"].get("agent_tick_ms", 100)
    if type(interval_ms) is not int or interval_ms < 1:
        raise ValueError("agent_tick_ms must be a positive integer")
    _native = TradingSource(ContextInfo, _settings['profile'], globals()) if _settings['profile'].get('trade_binding') else Source(ContextInfo, _settings['profile'], globals())
    ContextInfo.run_time("agent_tick", "%dnMilliSecond" % interval_ms,
                         (datetime.now() + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"))
    _closed = False


def _dispatch(req):
    global _history_ready, _quotes_ready
    reply = {'v': 1, 'id': req['id']}
    try:
        trade = req['op'] in ('PlaceLimitOrder', 'CancelOrder')
        if req['v'] != 1:
            raise SourceFault('DATA_LOSS')
        if int(time.time() * 1000) >= req['expires_ms']:
            raise SourceFault('TRADE_EXPIRED_BEFORE_DISPATCH' if trade else 'DEADLINE_EXCEEDED')
        args = req['args']
        if trade:
            # SDK 最迟进入时刻同时受原业务命令和这次 SHM/RPC 的剩余预算约束。
            args = dict(args, expires_ms=min(args['expires_ms'], req['expires_ms']))
        elif req['op'] == 'QueryBars':
            if not _history_ready:
                raise SourceFault('FAILED_PRECONDITION')
            args = dict(args, expires_ms=req['expires_ms'])
        if req['op'] == 'Ping' and 'history_wire' in args:
            _history_ready = args['history_wire'] == HISTORY_WIRE
            caps = {'history_wire': HISTORY_WIRE} if _history_ready else {}
            _quotes_ready = 'collection' in _settings['profile'] and args.get('quote_wire') == QUOTE_WIRE
            if _quotes_ready:
                caps['quote_wire'] = QUOTE_WIRE
            return dict(reply, result=caps)
        capture = req['op'] == 'PollQuotes' and 'collection' in _settings['profile']
        if capture and not _quotes_ready:
            raise SourceFault('FAILED_PRECONDITION')
        value = _native.call(req['op'], args)
        if req['op'] == 'PollQuotes' and 'quote_index' in req:
            received = len(value['ticks'])
            remaining = value.pop('queued_after')
        if capture:
            value = dict(shape='ticks', protobuf=_pb_TickBatch(value))
        binary = req['op'] == 'QueryBars' or capture
        size = len(value['protobuf']) if binary else len(canonical(value))
        if size + 1024 > _settings['max_frame']:
            if req['op'] == 'QueryBars':
                raise SourceFault('BAR_LIMIT')
            raise SourceFault('RESOURCE_EXHAUSTED')
        reply['result'] = value
        if req['op'] == 'PollQuotes' and 'quote_index' in req:
            reply['quote_more'] = _continue_quotes(req, received, remaining)
    except SourceFault as exc:
        reply['error'] = str(exc)
    except (KeyError, TypeError, ValueError, OverflowError):
        reply['error'] = 'DATA_LOSS'
    except Exception:
        reply['error'] = 'UNAVAILABLE'
    return reply


def _open_window(req):
    """整窗验证通过才接纳子请求。伪造写入、重复身份或未配对的窗口终止本代。"""
    slots = read_window_slots(_settings.get('transport', {}))
    args = req.get('args')
    requests = args.get('requests') if isinstance(args, dict) else None
    if (type(req.get('v')) is not int or req['v'] != 1 or not isinstance(requests, list)
            or not 2 <= len(requests) <= slots or not isinstance(req.get('id'), str)
            or not req['id'] or type(req.get('expires_ms')) is not int):
        raise ValueError('invalid read window')
    first = requests[0]
    history = isinstance(first, dict) and first.get('op') in HISTORY_WINDOW_OPS
    if history and (not _history_ready or len(requests) > 2 or _settings['profile'].get('trade_binding')):
        raise ValueError('unsupported history window')
    allowed = HISTORY_WINDOW_OPS if history else READ_WINDOW_OPS
    ids = {req['id']}
    for item in requests:
        if (not isinstance(item, dict) or item.get('op') not in allowed
                or type(item.get('v')) is not int or item['v'] != 1
                or not isinstance(item.get('args'), dict) or type(item.get('expires_ms')) is not int
                or item['expires_ms'] > req['expires_ms'] or not isinstance(item.get('id'), str)
                or not item['id'] or item['id'] in ids):
            raise ValueError('invalid read window member')
        ids.add(item['id'])
    _pending_reads.extend(reversed(requests))


def _open_quote_poll(req):
    """验证本次轮询的回复额度；序号和可续取数由本端从零建立。"""
    args = req['args']
    slots = read_window_slots(_settings.get('transport', {}))
    if (type(req.get('v')) is not int or req['v'] != 1 or not isinstance(req.get('id'), str)
            or not req['id'] or type(req.get('expires_ms')) is not int
            or set(args) != {'count', 'reply_slots'} or type(args['count']) is not int or args['count'] < 1
            or type(args['reply_slots']) is not int or not 2 <= args['reply_slots'] <= slots):
        raise ValueError('invalid quote reply window')
    _pending_reads.append(dict(req, quote_index=0, remaining=0))


def _continue_quotes(req, received, remaining):
    index, args = req['quote_index'], req['args']
    if index:
        remaining = min(remaining, req['remaining'] - received)
    if received != args['count'] or remaining <= 0 or index + 1 >= args['reply_slots']:
        return False
    # 即使回调期间又来了新行情，后续最多读取首次观测中尚未交付的条数。
    _pending_reads.append(dict(req, quote_index=index+1, remaining=remaining,
                               args=dict(args, count=min(args['count'], remaining))))
    return True


def _quote_part(req):
    reply = _dispatch(req)
    reply['quote_index'] = req['quote_index']
    reply.setdefault('quote_more', False)
    return reply


def _retire_source():
    """旧连接及全部订阅清理成功后才允许握手。失败时按已有重连间隔继续。"""
    global _link, _cleanup_pending, _retry_at, _history_ready, _quotes_ready
    _history_ready = _quotes_ready = False
    try:
        if _link is not None:
            _link.close()
            _link = None
        _native.reset_quotes()
    except Exception as exc:
        if not _cleanup_pending:
            print('QMT Proxy Agent cleanup pending ({})'.format(type(exc).__name__))
        _cleanup_pending = True
        _retry_at = time.monotonic() + _settings['reconnect_seconds']
        return False
    _cleanup_pending = False
    return True


def agent_tick(ContextInfo):
    global _link, _reply, _retry_at
    if _closed or time.monotonic() < _retry_at:
        return
    if _cleanup_pending and not _retire_source():
        return
    if _link is None:
        transport = LocalTransport(route=_settings['route'], secret=bytes.fromhex(_settings['secret_hex']),
                                   max_frame=_settings['max_frame'], profile=_settings['profile'],
                                   transport=_settings['transport'])
        _link = SourceConnection(transport, TransportBudget(_settings['connect_seconds'], _settings['io_seconds']),
                                 threading.Event())
    slice_end = time.monotonic() + _settings['profile'].get('agent_tick_ms', 100) / 1000.0
    credit = TickCredit(_settings['max_frame'])
    try:
        _link.poll(credit)
        if _reply is None and not _pending_reads:
            req = _link.receive(credit)
            if not isinstance(req, dict) or 'id' not in req:
                raise ValueError('invalid source request')
            if req.get('op') == 'ReadWindow':
                _open_window(req)
            elif req.get('op') == 'PollQuotes' and isinstance(req.get('args'), dict) and 'reply_slots' in req['args']:
                _open_quote_poll(req)
            else:
                _reply = _dispatch(req)
        if not _pending_reads:
            _link.send(_reply, credit)
            _reply = None
            return
        # 每回调沿用认证运输的四帧预算；慢的原生查询返回后交还终端，
        # 剩余条目下次继续。环满时保留已求值的回复，绝不重复调用券商。
        while True:
            if _reply is None:
                if time.monotonic() >= slice_end:
                    return
                credit.require()
                req = _pending_reads.pop()
                _reply = _quote_part(req) if req['op'] == 'PollQuotes' else _dispatch(req)
            _link.send(_reply, credit)
            _reply = None
            if not _pending_reads or time.monotonic() >= slice_end:
                return
    except PendingIO:
        return
    except (OSError, ValueError, TimeoutError):
        _reply = None
        _pending_reads[:] = []
        if _retire_source():
            _retry_at = time.monotonic() + _settings['reconnect_seconds']


def after_init(ContextInfo):
    if not _closed:
        _native.prepare_index_calendar(ContextInfo, 'after_init')


def handlebar(ContextInfo):
    if not _closed:
        _native.prepare_index_calendar(ContextInfo, 'handlebar')


def stop(ContextInfo):
    global _link, _reply, _closed, _cleanup_pending, _retry_at, _history_ready, _quotes_ready
    _history_ready = _quotes_ready = False
    _closed = True
    if _link is not None:
        _link.close()
        _link = None
    _reply = None
    _pending_reads[:] = []
    _native.close()
    _cleanup_pending, _retry_at = False, 0
