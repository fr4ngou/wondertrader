# -*- coding: utf-8 -*-
"""与 market.py 同一冻结命名空间；账户绑定、交易原线程及柜台回报由 Agent 拥有。"""
from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4
from guanheng_qmt_shm_agent.trading_contract import terminal_insert_observed, validate_trade_binding
from guanheng_qmt_shm_agent.trading_kernel import TradingKernel, snapshot_order, snapshot_deal


def trade_field(row, name, default=None):
    if type(row) is dict:
        return row.get(name, default)
    try:
        return getattr(row, name, default)
    except Exception:
        raise SourceFault('DATA_LOSS')


def amount(value):
    require(type(value) in (int, float, str), 'DATA_LOSS')
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        raise SourceFault('DATA_LOSS')
    require(number.is_finite(), 'DATA_LOSS')
    return format(number, 'f')


def shares(value):
    require(type(value) is int and 0 <= value < 2 ** 53, 'DATA_LOSS')
    return value


def optional_amount(value):
    if value is None:
        return None
    require(type(value) in (int, float, str), 'DATA_LOSS')
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        raise SourceFault('DATA_LOSS')
    if not number.is_finite() or abs(number) > 2 ** 53 - 1:
        return None
    if number.as_tuple().exponent < -18:
        number = number.quantize(Decimal('1e-18'), rounding=ROUND_HALF_UP)
    text = format(number, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return '0' if text in ('', '-0') else text


def optional_signed_shares(value):
    if value is None:
        return None
    require(type(value) is int, 'DATA_LOSS')
    if abs(value) > 2 ** 53 - 1:
        return None
    return value


def trade_day(row):
    values = {day_number(source_day(value)) for value in (
        trade_field(row, 'm_strTradingDay'), trade_field(row, 'm_strTradingDate')) if value}
    require(len(values) <= 1, 'DATA_LOSS')
    return next(iter(values)) if values else None


def trade_event_day(row, date_key, snapshot_day):
    event_date = trade_field(row, date_key)
    return day_number(source_day(event_date)) if event_date else snapshot_day


def trade_row(kind, row):
    inst = symbol(row['m_strInstrumentID'] + '.' + row['m_strExchangeID'])
    broker = row.get('m_strOrderSysID')
    require(isinstance(broker, str) and broker.strip(), 'FAILED_PRECONDITION')
    result = dict(broker_order_id=broker, instrument={'stock_code': inst},
                  side={48: 1, 49: 2}.get(row.get('m_nOffsetFlag'), 0))
    if kind == 'order':
        state = row.get('m_nOrderStatus')
        result.update(ordered_quantity=shares(row['m_nVolumeTotalOriginal']),
                      filled_quantity=shares(row['m_nVolumeTraded']),
                      status={48: 1, 49: 1, 50: 2, 51: 5, 52: 5, 53: 6, 54: 6,
                              55: 3, 56: 4, 57: 7}.get(state, 0))
        require(result['filled_quantity'] <= result['ordered_quantity'], 'DATA_LOSS')
        if state is not None:
            result['source_order_status'] = state
        if row.get('m_nOrderPriceType') == 50 and row.get('m_dLimitPrice') is not None:
            result['limit_price'] = amount(row['m_dLimitPrice'])
        if result['filled_quantity'] and row.get('m_dTradedPrice') is not None:
            result['average_fill_price'] = amount(row['m_dTradedPrice'])
        # 经纪商自由文本可能包含账号，不原样发布。
        prefix, target = 'Insert', 'created_at_ms'
    else:
        ident = row.get('m_strTradeID')
        require(isinstance(ident, str) and ident.strip(), 'DATA_LOSS')
        result.update(execution_id=ident, quantity=shares(row['m_nVolume']), price=amount(row['m_dPrice']))
        # 同一费用的 SDK 别名只计一次。缺失或冲突时保留成交，等待核对。
        values = [row.get(key) for key in ('m_dCommission', 'm_dComission', 'm_dComssion')]
        try:
            fees = {Decimal(str(value)) for value in values if value is not None}
            if len(fees) == 1:
                fee = fees.pop()
                if fee.is_finite() and fee >= 0:
                    result['actual_fee'] = format(fee.normalize(), 'f') if fee else '0'
        except ArithmeticError:
            pass
        prefix, target = 'Trade', 'executed_at_ms'
    d, t = row.get('m_str'+prefix+'Date'), row.get('m_str'+prefix+'Time')
    if d and t:
        day = source_day(d)
        clock = str(t).replace(':', '')
        if len(clock) == 5:
            clock = '0' + clock
        require(len(clock) == 6 and clock.isdigit(), 'DATA_LOSS')
        stamp = day.replace(hour=int(clock[:2]), minute=int(clock[2:4]), second=int(clock[4:6]))
        result[target] = int(stamp.timestamp() * 1000)
    return result


def account_amounts(row, bound_currency):
    currency = trade_field(row, 'm_strMoneyType', '')
    if currency in ('CNY', 'RMB', '人民币'):
        source = 'ACCOUNT_CURRENCY_SOURCE_QMT'
    else:
        # 缺字段与来源空串都表示币种未知。显式外币、错误类型不能由配置覆盖。
        require(currency == '' and bound_currency == 'CNY', 'FAILED_PRECONDITION')
        source = 'ACCOUNT_CURRENCY_SOURCE_BINDING'
    result = dict(currency_source=source)
    for source, target in (('m_dBalance', 'total_assets'), ('m_dAvailable', 'available_cash'),
                           ('m_dFrozenCash', 'frozen_cash'), ('m_dInstrumentValue', 'market_value')):
        value = trade_field(row, source)
        if value is not None:
            result[target] = amount(value)
    for source, target in (('m_dPreBalance', 'previous_balance'), ('m_dCommission', 'commission'),
                           ('m_dFrozenMargin', 'frozen_margin'), ('m_dFrozenCommission', 'frozen_commission'),
                           ('m_dPositionProfit', 'position_profit'), ('m_dFloatProfit', 'float_profit')):
        value = optional_amount(trade_field(row, source))
        if value is not None:
            result[target] = value
    return result


def position_row(row):
    result = dict(instrument={'stock_code': symbol(trade_field(row, 'm_strInstrumentID') + '.' +
                                                   trade_field(row, 'm_strExchangeID'))},
                  quantity=shares(trade_field(row, 'm_nVolume')))
    for source, target in (('m_nCanUseVolume', 'sellable_quantity'),
                           ('m_nYesterdayVolume', 'yesterday_quantity'), ('m_nFrozenVolume', 'frozen_quantity')):
        value = trade_field(row, source)
        if value is not None:
            result[target] = shares(value)
    onroad = optional_signed_shares(trade_field(row, 'm_nOnRoadVolume'))
    if onroad is not None:
        result['onroad_quantity'] = onroad
    for source, target in (('m_dAvgPrice', 'average_price'), ('m_dOpenPrice', 'open_price'),
                           ('m_dMarketValue', 'market_value'), ('m_dPositionProfit', 'position_profit'),
                           ('m_dFloatProfit', 'float_profit')):
        value = optional_amount(trade_field(row, source))
        if value is not None:
            result[target] = value
    return result


class TradingSource(Source):
    def __init__(self, context, profile, injected):
        super().__init__(context, profile, injected)
        self.binding = profile.get('trade_binding')
        self.account_currency = configured_account_currency(profile)
        self.kernel = None
        self.report_queue = deque()
        self.report_epoch = str(uuid4())
        self.report_seq = 0
        self.report_limit = profile.get('max_trade_reports', 4096)
        require(type(self.report_limit) is int and self.report_limit > 0)
        if self.binding:
            self.binding = validate_trade_binding(self.binding, allow_simulation=True)
            context.set_account(self.binding['account_id'])
            if profile.get('writes_enabled') is True:
                self.kernel = TradingKernel(context, binding=self.binding, passorder=injected['passorder'],
                                            cancel=injected['cancel'], writes_enabled=True, allow_simulation=True)

    def handlers(self):
        handlers = super().handlers()
        for op, kind in (('GetAccount', 'account'), ('ListPositions', 'position'),
                         ('ListOrders', 'order'), ('ListFills', 'deal')):
            handlers[op] = lambda args, k=kind: self.account_query(args, k)
        handlers.update(PollTradeReports=self.poll_reports,
                        PlaceLimitOrder=lambda a: self.execute_trade(a, 'order.insert'),
                        CancelOrder=lambda a: self.execute_trade(a, 'order.cancel'))
        return handlers

    def bind(self, args):
        require(self.binding and args.get('binding_id') == self.binding['binding_id'], 'PERMISSION_DENIED')

    def rows(self, kind):
        values = self.api['get_trade_detail_data'](self.binding['account_id'], 'stock', kind)
        require(type(values) is list, 'UNAVAILABLE')
        require(all(trade_field(row, 'm_strAccountID', self.binding['account_id']) == self.binding['account_id']
                    for row in values), 'DATA_LOSS')
        if kind == 'account':
            require(len(values) == 1 and trade_field(values[0], 'm_strAccountID') == self.binding['account_id'],
                    'FAILED_PRECONDITION')
        return values

    def account_query(self, args, kind):
        self.bind(args)
        values = self.rows(kind)
        date_key = {'order': 'm_strInsertDate', 'deal': 'm_strTradeDate'}.get(kind)
        if date_key:
            account_day = trade_day(self.rows('account')[0])
            require(account_day is not None, 'FAILED_PRECONDITION')
            selected = []
            for row in values:
                snapshot_day = trade_day(row)
                day = trade_event_day(row, date_key, snapshot_day)
                require(all(d is None or d <= account_day for d in (snapshot_day, day)), 'FAILED_PRECONDITION')
                if day in (None, account_day):
                    selected.append(row)
                elif kind == 'order':
                    # 旧日未终结委托不能静默隐藏，避免启动核账误判为空挂单。
                    require(trade_field(row, 'm_nOrderStatus') in (53, 54, 56, 57), 'FAILED_PRECONDITION')
            trading_day = account_day
        else:
            days = {trade_day(row) for row in values}
            days.discard(None)
            if not days and kind != 'account':
                days.add(trade_day(self.rows('account')[0]))
            require(len(days) == 1 and None not in days, 'FAILED_PRECONDITION')
            selected = values
            trading_day = days.pop()
        converters = {'account': lambda row: account_amounts(row, self.account_currency), 'position': position_row,
                      'order': lambda row: trade_row('order', snapshot_order(row)),
                      'deal': lambda row: trade_row('fill', snapshot_deal(row, projection_version=3))}
        answer = dict(rows=[converters[kind](row) for row in selected], trading_day=trading_day,
                      observed_at_ms=int(time.time()*1000))
        if kind == 'order' and args.get('pending'):
            raw = [snapshot_order(row) for row in values]
            checked = []
            for item in args['pending']:
                cmd = dict(item['insert'], account_id=self.binding['account_id'], account_type='stock')
                if not item.get('broker') and item['id'] != cmd['command_id']:
                    continue
                if terminal_insert_observed(cmd, raw):
                    matched = next(row for row in raw if row.get('m_strRemark') == cmd['sdk_user_order_id'])
                    if item.get('broker') in (None, matched['m_strOrderSysID']):
                        checked.append(item['id'])
                        if self.kernel:
                            self.kernel.observe_order_query([cmd], raw, cancel_id=item['id'] if item.get('broker') else None)
            answer['reconciled'] = checked
        return answer

    def execute_trade(self, args, operation):
        self.bind(args)
        require(self.kernel and self.cfg.get('writes_enabled') is True, 'PERMISSION_DENIED')
        cmd = dict(args['command'], account_id=self.binding['account_id'], account_type='stock')
        require(cmd.get('operation') == operation and cmd.get('binding_id') == args['binding_id'])
        if operation == 'order.cancel':
            proof = args['original']
            rows = [snapshot_order(row) for row in self.rows('order')]
            matched = [r for r in rows if r.get('m_strOrderSysID') == cmd['broker_order_id']]
            require(len(matched) == 1, 'FAILED_PRECONDITION')
            row = matched[0]
            require(row.get('m_strAccountID') == self.binding['account_id'] and
                    row.get('m_strRemark') == proof['sdk_user_order_id'] and
                    row.get('m_strInstrumentID', '')+'.'+row.get('m_strExchangeID', '') == proof['symbol'] and
                    row.get('m_nOffsetFlag') == (48 if proof['side'] == 'buy' else 49) and
                    row.get('m_nVolumeTotalOriginal') == proof['quantity'] and
                    row.get('m_dLimitPrice') == float(proof['limit_price']) and
                    row.get('m_nOrderStatus') in (49, 50, 55), 'FAILED_PRECONDITION')
        until = time.monotonic() + (args['expires_ms']/1000. - time.time())
        return self.kernel.execute(cmd, deadline=until, phase='live_drain')

    def on_trade_report(self, kind, row):
        if not self.binding or 'PollTradeReports' not in self.cfg['operations']:
            return
        with self.lock:
            try:
                account = trade_field(row, 'accountID' if kind == 'rejection' else 'm_strAccountID')
                require(bool(account), 'DATA_LOSS')
                if account != self.binding['account_id']:
                    return
                if kind == 'rejection':
                    require(trade_field(row, 'opType') in (23, 24), 'DATA_LOSS')
                    event = dict(rejection=dict(operation=1, reason_code='qmt_order_error'), trading_day=trade_day(row))
                else:
                    src = snapshot_order(row) if kind == 'order' else snapshot_deal(row, projection_version=3)
                    projected = trade_row(kind, src)
                    # 成交瞬间的零可能是 SDK 初值，留给逐笔查询核实。
                    if kind == 'fill' and projected.get('actual_fee') == '0':
                        projected.pop('actual_fee')
                    event = {kind: projected, 'remark': src.get('m_strRemark'),
                             'trading_day': trade_event_day(
                                 src, 'm_strInsertDate' if kind == 'order' else 'm_strTradeDate', trade_day(row))}
                    stamp = projected.get('executed_at_ms' if kind == 'fill' else 'created_at_ms')
                    if stamp and kind == 'fill':
                        event['source_time_ms'] = stamp
            except Exception:
                event = {'gap': True}
            self.report_seq += 1
            self.report_queue.append((self.report_seq, event))
            if len(self.report_queue) > self.report_limit:
                self.report_queue.popleft()

    def poll_reports(self, args):
        self.bind(args)
        with self.lock:
            first = self.report_queue[0][0] if self.report_queue else self.report_seq+1
            last = self.report_seq
            after = args['after'] if args.get('epoch') == self.report_epoch else 0
            result = [(seq, dict(event)) for seq, event in self.report_queue if seq > after][:args['count']]
        for _, event in result:
            if not event.get('gap') and not event.get('trading_day'):
                event['trading_day'] = trade_day(self.rows('account')[0])
                if not event['trading_day']:
                    event['gap'] = True
        return dict(epoch=self.report_epoch, first=first, last=last, items=result)

    def close(self):
        if self.kernel is not None:
            self.kernel.request_close()
        super().close()


def order_callback(ContextInfo, orderInfo):
    if not _closed:
        _native.on_trade_report('order', orderInfo)


def deal_callback(ContextInfo, dealInfo):
    if not _closed:
        _native.on_trade_report('fill', dealInfo)


def orderError_callback(ContextInfo, orderArgs, errMsg):
    if not _closed:
        _native.on_trade_report('rejection', orderArgs)
